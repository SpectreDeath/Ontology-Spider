"""Turn-by-turn execution of .dialog scripts and interactive sessions."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ontology_spider.dialog import (
    DialogAssertion,
    DialogEntityDecl,
    DialogImport,
    DialogQuery,
    parse_dialog,
)
from ontology_spider.grounding import classify_evidence_state, has_provenance_truncation
from ontology_spider.model import (
    Assertion,
    OntologyModel,
    Provenance,
    Relation,
    attr_values_equal,
)
from ontology_spider.prolog.reasoner import (
    Explanation,
    PrologReasoner,
    PrologUnavailableError,
    ReasonerAnswer,
    ReasonerResult,
)
from ontology_spider.reasoning.base import QueryExecutionError, QuerySpec
from ontology_spider.reasoning.python_backend import PythonReasoner
from ontology_spider.seam import load_imported_model


@dataclass
class DialogTurnResult:
    """Outcome of running a single statement or turn."""
    statement_type: str  # "import", "assertion", "query", "explain"
    summary_text: str
    answers: list[ReasonerAnswer] = field(default_factory=list)
    raw_query: DialogQuery | None = None
    truncated: bool = False
    total_count: int | None = None
    provenance_truncated: bool = False
    evidence_state: str = "inferred"


class DialogSession:
    """Manages an active dialog session with state, history, and reasoner integration."""

    def __init__(
        self,
        model: OntologyModel | None = None,
        reasoner: Any | None = None,
        base_dir: Path | None = None,
        allow_degraded_fallback: bool = True,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
    ) -> None:
        self.model = model or OntologyModel(uri="urn:dialog:session")
        self.reasoner = reasoner or PrologReasoner()
        self.base_dir = base_dir or Path.cwd()
        self.allow_degraded_fallback = allow_degraded_fallback
        self.timeout_seconds = timeout_seconds
        self.max_inferences = max_inferences
        self.turn_counter: int = 0
        self.last_query_result: ReasonerResult | None = None
        self.history: list[DialogTurnResult] = []

    def execute_statement(
        self,
        stmt: DialogImport | DialogEntityDecl | DialogAssertion | DialogQuery,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> DialogTurnResult:
        self.turn_counter += 1
        turn_id = f"turn_{self.turn_counter}"

        if isinstance(stmt, DialogImport):
            sub_model = load_imported_model(stmt.path, base_dir=self.base_dir)

            for ent in sub_model.entities.values():
                self.model.add_entity(ent)
            for asrt in sub_model.assertions.values():
                self.model.add_assertion(
                    relation=asrt.relation,
                    provenance=asrt.provenance,
                    assertion_id=asrt.assertion_id,
                    attributes=asrt.attributes,
                )

            res = DialogTurnResult(
                statement_type="import",
                summary_text=f"Imported model from {Path(stmt.path).name} ({len(sub_model.assertions)} assertions)",
            )
            self.history.append(res)
            return res

        if isinstance(stmt, DialogEntityDecl):
            ent_attrs = dict(stmt.attributes)
            name = ent_attrs.pop("name", None)
            self.model.upsert_entity(stmt.entity_id, name=name, attributes=ent_attrs)
            res = DialogTurnResult(
                statement_type="entity",
                summary_text=f"Declared entity: {stmt.entity_id} with {len(stmt.attributes)} attributes",
            )
            self.history.append(res)
            return res

        if isinstance(stmt, DialogAssertion):
            attrs = dict(stmt.attributes)
            aid = attrs.pop("_id", None)
            src = attrs.pop("_source", "dialog_session")
            tid = attrs.pop("_turn", turn_id)
            ts = attrs.pop("_timestamp", None)
            parents_str = attrs.pop("_parents", None)
            parents = [p.strip() for p in str(parents_str).split(",") if p.strip()] if parents_str else []
            kwargs: dict[str, Any] = {"source": src, "turn_id": tid}
            if ts:
                kwargs["timestamp"] = str(ts)
            if parents:
                kwargs["parent_turn_ids"] = parents
            prov = Provenance(**kwargs)
            asrt = self.model.add_assertion(
                relation=Relation(stmt.subject, stmt.predicate, stmt.object),
                provenance=prov,
                assertion_id=aid,
                attributes=attrs,
            )
            res = DialogTurnResult(
                statement_type="assertion",
                summary_text=f"Asserted: ({stmt.subject} {stmt.predicate} {stmt.object}) [{asrt.assertion_id}]",
            )
            self.history.append(res)
            return res

        if isinstance(stmt, DialogQuery):
            res = self._execute_query(
                stmt,
                turn_id,
                max_results=max_results,
                truncate_results=truncate_results,
            )
            self.history.append(res)
            return res

        raise ValueError(f"Unknown statement type: {type(stmt)}")

    def _coerce_val(self, val: Any) -> Any:
        if val is None:
            return None
        s = str(val).strip().strip('"').strip("'")
        try:
            if "." in s:
                return float(s)
            return int(s)
        except ValueError:
            return s

    def _effective_max_results(self, max_results: int | None = None) -> int:
        cap = max_results if max_results is not None else getattr(self.reasoner, "max_results", 1000)
        if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
            raise ValueError("max_results must be a positive integer")
        return int(cap)

    def _execute_degraded_query(
        self,
        query: DialogQuery,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> ReasonerResult:
        cls_name = query.object or query.subject or ""
        f_val = self._coerce_val(query.filter_val) if query.filter_val is not None else None
        eff_cap = self._effective_max_results(max_results)
        spec = QuerySpec(
            kind=query.kind,
            subject=cls_name if query.kind == "recommend" else query.subject,
            predicate=query.predicate,
            object=cls_name if query.kind == "recommend" else query.object,
            filter_key=query.filter_key,
            filter_val=f_val,
            filter_attributes=dict(query.filter_attributes) if query.filter_attributes else {},
            timeout_seconds=float(self.timeout_seconds),
            max_inferences=int(self.max_inferences),
            max_results=eff_cap,
            truncate_results=truncate_results,
        )
        return PythonReasoner(max_results=eff_cap).query(self.model, spec)

    def _execute_query(
        self,
        query: DialogQuery,
        turn_id: str,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> DialogTurnResult:
        eff_cap = self._effective_max_results(max_results)
        ev_state = classify_evidence_state(query.kind)
        if query.kind == "explain":
            if query.subquery is not None:
                self._execute_query(
                    query.subquery,
                    turn_id,
                    max_results=eff_cap,
                    truncate_results=truncate_results,
                )

            if not self.last_query_result or not self.last_query_result.answers:
                return DialogTurnResult(
                    statement_type="explain",
                    summary_text="No preceding query answer to explain.",
                    raw_query=query,
                    evidence_state=ev_state,
                )
            lines = ["Explanation for previous answers:"]
            for idx, ans in enumerate(self.last_query_result.answers, start=1):
                lines.append(f"Answer #{idx} [{ans.value}]:")
                exp_summary = ans.explanation.summary()
                for exp_line in exp_summary.splitlines():
                    lines.append(f"  {exp_line}")

            return DialogTurnResult(
                statement_type="explain",
                summary_text="\n".join(lines),
                answers=self.last_query_result.answers,
                raw_query=query,
                truncated=self.last_query_result.truncated,
                total_count=self.last_query_result.total_count,
                provenance_truncated=has_provenance_truncation(self.last_query_result.answers),
                evidence_state=ev_state,
            )

        # Query kinds: lookup, ancestors, transitive, filter, pattern, recommend
        if query.kind == "lookup":
            # Direct entity lookup: find all relations where entity is subject or object
            subject = query.subject
            outgoing = self.model.query(subject=subject)
            incoming = self.model.query(object=subject)

            answers: list[ReasonerAnswer] = []
            for a in outgoing:
                ans = ReasonerAnswer(
                    value=f"({a.relation.subject} {a.relation.predicate} {a.relation.object})",
                    explanation=Explanation(
                        rules_fired=["direct_fact"],
                        fact_ids=[a.assertion_id],
                        path=[a.relation.subject, a.relation.object],
                        provenance_assertions=[a],
                    ),
                )
                answers.append(ans)
            for a in incoming:
                ans = ReasonerAnswer(
                    value=f"({a.relation.subject} {a.relation.predicate} {a.relation.object})",
                    explanation=Explanation(
                        rules_fired=["direct_fact"],
                        fact_ids=[a.assertion_id],
                        path=[a.relation.subject, a.relation.object],
                        provenance_assertions=[a],
                    ),
                )
                answers.append(ans)

            total_count = len(answers)
            was_truncated = False
            if total_count > eff_cap:
                if truncate_results:
                    answers = answers[:eff_cap]
                    was_truncated = True
                else:
                    raise QueryExecutionError(
                        f"Query result count ({total_count}) exceeds max_results cap ({eff_cap})."
                    )
            reasoner_res = ReasonerResult(
                query_goal=f"lookup({subject})",
                answers=answers,
                truncated=was_truncated,
                total_count=total_count,
            )
            self.last_query_result = reasoner_res
            summary = f"Found {len(answers)} facts for '{subject}'."
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=answers,
                raw_query=query,
                truncated=was_truncated,
                total_count=total_count,
                provenance_truncated=has_provenance_truncation(answers),
                evidence_state=ev_state,
            )

        if query.kind == "ancestors":
            spec = QuerySpec(
                kind="ancestors",
                subject=query.subject,
                timeout_seconds=float(self.timeout_seconds),
                max_inferences=int(self.max_inferences),
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            if not getattr(self.reasoner, "is_available", False):
                if not self.allow_degraded_fallback:
                    raise PrologUnavailableError("SWI-Prolog (swipl) was not found.")
                reasoner_res = self._execute_degraded_query(
                    query, max_results=eff_cap, truncate_results=truncate_results
                )
                prefix = "[Degraded Mode: swipl unavailable] "
            else:
                reasoner_res = self.reasoner.query(self.model, spec)
                prefix = ""
            self.last_query_result = reasoner_res
            vals = [str(a.value) for a in reasoner_res.answers]
            summary = f"{prefix}Ancestors of {query.subject}: {', '.join(vals) if vals else 'none'}"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=reasoner_res.answers,
                raw_query=query,
                truncated=reasoner_res.truncated,
                total_count=reasoner_res.total_count if reasoner_res.total_count is not None else len(reasoner_res.answers),
                provenance_truncated=has_provenance_truncation(reasoner_res.answers),
                evidence_state=ev_state,
            )

        if query.kind == "transitive":
            spec = QuerySpec(
                kind="transitive",
                subject=query.subject,
                predicate=query.predicate,
                timeout_seconds=float(self.timeout_seconds),
                max_inferences=int(self.max_inferences),
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            if not getattr(self.reasoner, "is_available", False):
                if not self.allow_degraded_fallback:
                    raise PrologUnavailableError("SWI-Prolog (swipl) was not found.")
                reasoner_res = self._execute_degraded_query(
                    query, max_results=eff_cap, truncate_results=truncate_results
                )
                prefix = "[Degraded Mode: swipl unavailable] "
            else:
                reasoner_res = self.reasoner.query(self.model, spec)
                prefix = ""
            self.last_query_result = reasoner_res
            vals = [str(a.value) for a in reasoner_res.answers]
            summary = f"{prefix}Transitive {query.predicate} from {query.subject}: {', '.join(vals) if vals else 'none'}"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=reasoner_res.answers,
                raw_query=query,
                truncated=reasoner_res.truncated,
                total_count=reasoner_res.total_count if reasoner_res.total_count is not None else len(reasoner_res.answers),
                provenance_truncated=has_provenance_truncation(reasoner_res.answers),
                evidence_state=ev_state,
            )

        if query.kind == "recommend":
            cls_name = query.object or query.subject or ""
            f_val = self._coerce_val(query.filter_val) if query.filter_val is not None else None
            spec = QuerySpec(
                kind="recommend",
                subject=cls_name,
                object=cls_name,
                filter_key=query.filter_key,
                filter_val=f_val,
                filter_attributes=dict(query.filter_attributes) if query.filter_attributes else {},
                timeout_seconds=float(self.timeout_seconds),
                max_inferences=int(self.max_inferences),
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            if not getattr(self.reasoner, "is_available", False):
                if not self.allow_degraded_fallback:
                    raise PrologUnavailableError("SWI-Prolog (swipl) was not found.")
                reasoner_res = self._execute_degraded_query(
                    query, max_results=eff_cap, truncate_results=truncate_results
                )
                prefix = "[Degraded Mode: swipl unavailable] "
            else:
                reasoner_res = self.reasoner.query(self.model, spec)
                prefix = ""
            self.last_query_result = reasoner_res
            vals = [str(a.value) for a in reasoner_res.answers]
            filter_info = (
                f" where {query.filter_key}={query.filter_val}"
                if query.filter_key
                else ""
            )
            summary = f"{prefix}Recommended {cls_name}{filter_info}: {', '.join(vals) if vals else 'none'}"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=reasoner_res.answers,
                raw_query=query,
                truncated=reasoner_res.truncated,
                total_count=reasoner_res.total_count if reasoner_res.total_count is not None else len(reasoner_res.answers),
                provenance_truncated=has_provenance_truncation(reasoner_res.answers),
                evidence_state=ev_state,
            )

        if query.kind == "filter":
            # Match assertions by predicate and attribute
            matching: list[Assertion] = []
            fkey = query.filter_key or ""
            fval = query.filter_val
            for asrt in self.model.query(predicate=query.predicate):
                val = asrt.attributes.get(fkey)
                if attr_values_equal(val, fval):
                    matching.append(asrt)
                    continue
                # Check entity attributes as well
                sub_ent = self.model.get_entity(asrt.relation.subject)
                if sub_ent:
                    ent_val = sub_ent.attributes.get(fkey)
                    if attr_values_equal(ent_val, fval):
                        matching.append(asrt)

            answers = [
                ReasonerAnswer(
                    value=f"({a.relation.subject} {a.relation.predicate} {a.relation.object})",
                    explanation=Explanation(
                        rules_fired=["attribute_filter"],
                        fact_ids=[a.assertion_id],
                        path=[a.relation.subject, a.relation.object],
                        provenance_assertions=[a],
                    ),
                )
                for a in matching
            ]
            total_count = len(answers)
            was_truncated = False
            if total_count > eff_cap:
                if truncate_results:
                    answers = answers[:eff_cap]
                    was_truncated = True
                else:
                    raise QueryExecutionError(
                        f"Query result count ({total_count}) exceeds max_results cap ({eff_cap})."
                    )
            reasoner_res = ReasonerResult(
                query_goal=f"filter({query.predicate}, {query.filter_key}={query.filter_val})",
                answers=answers,
                truncated=was_truncated,
                total_count=total_count,
            )
            self.last_query_result = reasoner_res
            summary = f"Filtered {query.predicate} ({query.filter_key}={query.filter_val}): {len(answers)} matches"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=answers,
                raw_query=query,
                truncated=was_truncated,
                total_count=total_count,
                provenance_truncated=has_provenance_truncation(answers),
                evidence_state=ev_state,
            )


        if query.kind == "pattern":
            spec = QuerySpec(
                kind="pattern",
                subject=query.subject,
                predicate=query.predicate,
                object=query.object,
                timeout_seconds=float(self.timeout_seconds),
                max_inferences=int(self.max_inferences),
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            if not getattr(self.reasoner, "is_available", False):
                if not self.allow_degraded_fallback:
                    raise PrologUnavailableError("SWI-Prolog (swipl) was not found.")
                reasoner_res = self._execute_degraded_query(
                    query, max_results=eff_cap, truncate_results=truncate_results
                )
                prefix = "[Degraded Mode: swipl unavailable] "
            else:
                reasoner_res = self.reasoner.query(self.model, spec)
                prefix = ""
            self.last_query_result = reasoner_res
            matched_triples = [
                f"({ans.value.get('subject')} {ans.value.get('predicate')} {ans.value.get('object')})"
                for ans in reasoner_res.answers
            ]
            summary = f"{prefix}Matches: {', '.join(matched_triples) if matched_triples else 'none'}"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=reasoner_res.answers,
                raw_query=query,
                truncated=reasoner_res.truncated,
                total_count=reasoner_res.total_count if reasoner_res.total_count is not None else len(reasoner_res.answers),
                provenance_truncated=has_provenance_truncation(reasoner_res.answers),
                evidence_state=ev_state,
            )


        if query.kind == "count" and query.subquery is not None:
            inner = self._execute_query(
                query.subquery,
                turn_id,
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            count_val = len(inner.answers)
            count_ans = ReasonerAnswer(
                value=count_val,
                explanation=Explanation(
                    rules_fired=["count_aggregation"],
                    fact_ids=[],
                    path=[],
                    provenance_assertions=[],
                ),
            )
            reasoner_res = ReasonerResult(
                query_goal="count",
                answers=[count_ans],
                truncated=False,
                total_count=1,
            )
            self.last_query_result = reasoner_res
            return DialogTurnResult(
                statement_type="query",
                summary_text=f"Count: {count_val}",
                answers=[count_ans],
                raw_query=query,
                truncated=False,
                total_count=1,
                provenance_truncated=False,
                evidence_state=ev_state,
            )

        if query.kind in ("path", "not"):
            spec = QuerySpec(
                kind=query.kind,
                subject=query.subject,
                predicate=query.predicate,
                object=query.object,
                timeout_seconds=float(self.timeout_seconds),
                max_inferences=int(self.max_inferences),
                max_results=eff_cap,
                truncate_results=truncate_results,
            )
            if not getattr(self.reasoner, "is_available", False):
                if not self.allow_degraded_fallback:
                    raise PrologUnavailableError("SWI-Prolog (swipl) was not found.")
                reasoner_res = self._execute_degraded_query(
                    query, max_results=eff_cap, truncate_results=truncate_results
                )
                prefix = "[Degraded Mode: swipl unavailable] "
            else:
                reasoner_res = self.reasoner.query(self.model, spec)
                prefix = ""
            self.last_query_result = reasoner_res
            vals = [str(a.value) for a in reasoner_res.answers]
            label = "Path" if query.kind == "path" else "Not"
            summary = f"{prefix}{label}: {', '.join(vals) if vals else 'none'}"
            return DialogTurnResult(
                statement_type="query",
                summary_text=summary,
                answers=reasoner_res.answers,
                raw_query=query,
                truncated=reasoner_res.truncated,
                total_count=reasoner_res.total_count if reasoner_res.total_count is not None else len(reasoner_res.answers),
                provenance_truncated=has_provenance_truncation(reasoner_res.answers),
                evidence_state=ev_state,
            )

        raise ValueError(f"Unsupported query kind: {query.kind}")

    def run_text(self, text: str) -> list[DialogTurnResult]:
        """Execute a full dialog script text."""
        doc = parse_dialog(text)
        results = []
        for stmt in doc.statements:
            results.append(self.execute_statement(stmt))
        return results

    def run_file(self, path: str | Path) -> list[DialogTurnResult]:
        """Execute a dialog script from file."""
        file_path = Path(path)
        text = file_path.read_text(encoding="utf-8")
        self.base_dir = file_path.parent
        return self.run_text(text)
