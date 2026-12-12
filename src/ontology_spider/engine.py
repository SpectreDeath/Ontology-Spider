"""Unified QueryResult, Session, and SessionManager for CLI, Machine API, and MCP."""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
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
from ontology_spider.grounding import classify_evidence_state
from ontology_spider.model import (
    Assertion,
    OntologyModel,
    Provenance,
    Relation,
)
from ontology_spider.prolog.reasoner import PrologReasoner
from ontology_spider.reasoning.base import (
    Explanation,
    QuerySpec,
    QueryTimeoutError,
    Reasoner,
    ReasonerAnswer,
)
from ontology_spider.reasoning.python_backend import PythonReasoner
from ontology_spider.seam import load_imported_model
from ontology_spider.traversal import TraversalDialogueManager


@dataclass
class QueryResult:
    """Unified, JSON-serializable query result supporting attribute and dict access."""
    query_text: str
    statement_type: str  # "query", "explain", "assertion", "entity", "import"
    summary: str
    answers: list[dict[str, Any]] = field(default_factory=list)
    raw_answers: list[ReasonerAnswer] = field(default_factory=list)
    explanation: Explanation | None = None
    truncated: bool = False
    total_count: int | None = None
    provenance_truncated: bool = False
    evidence_state: str = "inferred"

    def __getitem__(self, key: str) -> Any:
        if key == "query":
            return self.query_text
        elif key == "statement_type":
            return self.statement_type
        elif key == "summary":
            return self.summary
        elif key == "answers":
            return self.answers
        elif key == "explanation":
            return self.explanation
        elif key == "truncated":
            return self.truncated
        elif key == "total_count":
            return self.total_count if self.total_count is not None else len(self.answers)
        elif key == "provenance_truncated":
            return self.provenance_truncated
        elif key == "evidence_state":
            return self.evidence_state
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query_text,
            "statement_type": self.statement_type,
            "summary": self.summary,
            "answers": self.answers,
            "explanation": self.explanation.to_dict() if self.explanation else None,
            "truncated": self.truncated,
            "total_count": self.total_count if self.total_count is not None else len(self.answers),
            "provenance_truncated": self.provenance_truncated,
            "evidence_state": self.evidence_state,
        }


class Session:
    """An interactive or programmatic ontology engine session."""

    def __init__(
        self,
        session_id: str | None = None,
        model: OntologyModel | None = None,
        reasoner: Reasoner | None = None,
        base_dir: Path | None = None,
        allowed_root: Path | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
    ) -> None:
        self.session_id: str = session_id or uuid.uuid4().hex[:8]
        self.model: OntologyModel = model or OntologyModel(uri=f"urn:dialog:session:{self.session_id}")
        self.base_dir: Path = base_dir or Path.cwd()
        self.allowed_root: Path | None = allowed_root
        self.timeout_seconds: float = timeout_seconds
        self.max_inferences: int = max_inferences

        if reasoner is not None:
            self.reasoner = reasoner
        else:
            prolog = PrologReasoner()
            self.reasoner = prolog if prolog.is_available else PythonReasoner()

        self.traversal = TraversalDialogueManager(
            model=self.model,
            reasoner=self.reasoner,
            timeout_seconds=self.timeout_seconds,
            max_inferences=self.max_inferences,
        )
        self.turn_counter: int = 0
        self.history: list[QueryResult] = []
        self.last_query_result: QueryResult | None = None

    def execute(
        self,
        text: str,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> list[QueryResult]:
        """Execute one or more .dialog statements."""
        clean = text.strip()
        if not clean:
            return []

        doc = parse_dialog(f"dialog {self.model.uri}\n{clean}")
        results: list[QueryResult] = []
        for stmt in doc.statements:
            res = self.execute_statement(
                stmt,
                max_results=max_results,
                truncate_results=truncate_results,
            )
            results.append(res)
            self.history.append(res)
        return results

    def execute_statement(
        self,
        stmt: DialogImport | DialogEntityDecl | DialogAssertion | DialogQuery,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> QueryResult:
        self.turn_counter += 1
        turn_id = f"turn_{self.turn_counter}"

        if isinstance(stmt, DialogImport):
            sub_model = load_imported_model(
                stmt.path,
                base_dir=self.base_dir,
                allowed_root=self.allowed_root,
            )
            for ent in sub_model.entities.values():
                self.model.add_entity(ent)
            for asrt in sub_model.assertions.values():
                self.model.add_assertion(
                    relation=asrt.relation,
                    provenance=asrt.provenance,
                    assertion_id=asrt.assertion_id,
                    attributes=asrt.attributes,
                )
            summary = f"Imported model from {Path(stmt.path).name} ({len(sub_model.assertions)} assertions)"
            return QueryResult(
                query_text=f"import {stmt.path}",
                statement_type="import",
                summary=summary,
            )

        if isinstance(stmt, DialogEntityDecl):
            ent_attrs = dict(stmt.attributes)
            name = ent_attrs.pop("name", None)
            self.model.upsert_entity(stmt.entity_id, name=name, attributes=ent_attrs)
            summary = f"Declared entity: {stmt.entity_id} with {len(stmt.attributes)} attributes"
            return QueryResult(
                query_text=f"entity {stmt.entity_id}",
                statement_type="entity",
                summary=summary,
            )

        if isinstance(stmt, DialogAssertion):
            attrs = dict(stmt.attributes)
            aid = attrs.pop("_id", None)
            src = attrs.pop("_source", f"session:{self.session_id}")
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
            summary = f"Asserted: ({stmt.subject} {stmt.predicate} {stmt.object}) [{asrt.assertion_id}]"
            return QueryResult(
                query_text=f"assert {stmt.subject} {stmt.predicate} {stmt.object}",
                statement_type="assertion",
                summary=summary,
            )

        if isinstance(stmt, DialogQuery):
            return self._execute_query(
                stmt,
                max_results=max_results,
                truncate_results=truncate_results,
            )

        raise ValueError(f"Unknown statement: {stmt}")

    def assert_triple(
        self,
        subject: str,
        predicate: str,
        object: str,
        source: str = "engine",
        attributes: Mapping[str, Any] | None = None,
        turn_id: str | None = None,
        **extra_attrs: Any,
    ) -> Assertion:
        self.turn_counter += 1
        resolved_turn_id = turn_id or f"turn_{self.turn_counter}"
        prov = Provenance(source=source, turn_id=resolved_turn_id)
        merged: dict[str, Any] = dict(attributes or {})
        if extra_attrs:
            merged.update(extra_attrs)
        return self.model.add_assertion(
            Relation(subject, predicate, object),
            prov,
            attributes=merged,
        )

    def declare_entity(self, entity_id: str, **attributes: Any) -> Any:
        return self.model.upsert_entity(entity_id, **attributes)

    def retract_assertion(self, assertion_id: str) -> bool:
        return self.model.retract_assertion(assertion_id) is not None

    def retract_by_turn(self, turn_id: str) -> list[Assertion]:
        """Retract all assertions produced during a given turn_id."""
        return self.model.retract_by_turn_id(turn_id)

    def to_dict(self) -> dict[str, Any]:
        """Serialize session model and runtime state."""
        return {
            "session_id": self.session_id,
            "turn_counter": self.turn_counter,
            "model": self.model.to_dict(),
            "traversal": self.traversal.to_dict(),
            "last_query_result": (
                self.last_query_result.to_dict() if self.last_query_result else None
            ),
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        session_id: str | None = None,
        reasoner: Reasoner | None = None,
        base_dir: Path | None = None,
        allowed_root: Path | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
    ) -> Session:
        """Restore a Session from serialized dictionary state."""
        model = OntologyModel.from_dict(data["model"])
        sid = session_id or str(data.get("session_id") or uuid.uuid4().hex[:8])
        session = cls(
            session_id=sid,
            model=model,
            reasoner=reasoner,
            base_dir=base_dir,
            allowed_root=allowed_root,
            timeout_seconds=timeout_seconds,
            max_inferences=max_inferences,
        )
        session.turn_counter = int(data.get("turn_counter", 0))
        if "traversal" in data and isinstance(data["traversal"], dict):
            session.traversal.restore_state(data["traversal"])
        return session

    def run_dialog(self, dialog_text: str) -> QueryResult:
        results = self.execute(dialog_text)
        if results:
            return results[-1]
        return QueryResult(query_text=dialog_text, statement_type="batch", summary="Empty dialog executed.")

    def _execute_query(
        self,
        query: DialogQuery,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> QueryResult:
        ev_state = classify_evidence_state(query.kind)
        if query.kind == "explain":
            if query.subquery is not None:
                self._execute_query(
                    query.subquery,
                    max_results=max_results,
                    truncate_results=truncate_results,
                )

            if not self.last_query_result or not self.last_query_result.raw_answers:
                return QueryResult(
                    query_text=query.raw_text or "explain",
                    statement_type="explain",
                    summary="No preceding query answer to explain.",
                    evidence_state=ev_state,
                )

            lines = ["Explanation for previous answers:"]
            for idx, ans in enumerate(self.last_query_result.raw_answers, start=1):
                lines.append(f"Answer #{idx} [{ans.value}]:")
                exp_summary = ans.explanation.summary()
                for exp_line in exp_summary.splitlines():
                    lines.append(f"  {exp_line}")

            first_explanation = self.last_query_result.raw_answers[0].explanation
            return QueryResult(
                query_text=query.raw_text or "explain",
                statement_type="explain",
                summary="\n".join(lines),
                answers=self.last_query_result.answers,
                raw_answers=self.last_query_result.raw_answers,
                explanation=first_explanation,
                truncated=self.last_query_result.truncated,
                total_count=self.last_query_result.total_count,
                provenance_truncated=self.last_query_result.provenance_truncated,
                evidence_state=ev_state,
            )

        if query.kind == "count" and query.subquery is not None:
            inner = self._execute_query(
                query.subquery,
                max_results=max_results,
                truncate_results=truncate_results,
            )
            count_val = len(inner.raw_answers)
            count_exp = Explanation(
                rules_fired=["count_aggregation"],
                fact_ids=[],
                path=[],
                provenance_assertions=[],
            )
            count_ans = ReasonerAnswer(value=count_val, explanation=count_exp)
            q_res = QueryResult(
                query_text=query.raw_text or "query count",
                statement_type="query",
                summary=f"Count: {count_val}",
                answers=[
                    {
                        "value": count_val,
                        "rules_fired": count_exp.rules_fired,
                        "path": [],
                        "fact_ids": [],
                        "provenance": [],
                    }
                ],
                raw_answers=[count_ans],
                explanation=count_exp,
                truncated=False,
                total_count=1,
                provenance_truncated=False,
                evidence_state=ev_state,
            )
            self.last_query_result = q_res
            return q_res

        # Standard queries
        spec = QuerySpec(
            kind=query.kind,
            subject=query.subject,
            predicate=query.predicate,
            object=query.object,
            filter_key=query.filter_key,
            filter_val=query.filter_val,
            filter_attributes=query.filter_attributes,
            timeout_seconds=float(self.timeout_seconds),
            max_inferences=int(self.max_inferences),
            max_results=max_results,
            truncate_results=truncate_results,
        )

        res = self.reasoner.query(self.model, spec)
        deadline = (
            time.monotonic() + float(self.timeout_seconds)
            if (self.timeout_seconds and self.timeout_seconds > 0)
            else float("inf")
        )
        formatted_answers = []
        prov_truncated = False
        for a in res.answers:
            if time.monotonic() > deadline:
                raise QueryTimeoutError("Query exceeded timeout limit during answer formatting")
            if (
                len(a.explanation.provenance_assertions) > 10
                or len(a.explanation.path) > 50
                or len(a.explanation.fact_ids) > 50
            ):
                prov_truncated = True
            prov_slice = a.explanation.provenance_assertions[:10]
            formatted_answers.append(
                {
                    "value": a.value,
                    "rules_fired": a.explanation.rules_fired,
                    "path": a.explanation.path[:50],
                    "fact_ids": a.explanation.fact_ids[:50],
                    "provenance": [asrt.to_dict() for asrt in prov_slice],
                }
            )

        summary_vals = [str(a.value) for a in res.answers]
        summary = f"Query {query.kind}: {', '.join(summary_vals) if summary_vals else 'none'}"

        q_res = QueryResult(
            query_text=query.raw_text or f"query {query.kind}",
            statement_type="query",
            summary=summary,
            answers=formatted_answers,
            raw_answers=res.answers,
            explanation=res.answers[0].explanation if res.answers else None,
            truncated=res.truncated,
            total_count=res.total_count if res.total_count is not None else len(res.answers),
            provenance_truncated=prov_truncated,
            evidence_state=ev_state,
        )
        self.last_query_result = q_res
        return q_res


class SessionManager:
    """Manages active ontology sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def create_session(
        self,
        session_id: str | None = None,
        model: OntologyModel | None = None,
        reasoner: Reasoner | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
        **kwargs: Any,
    ) -> Session:
        sid = session_id or uuid.uuid4().hex[:8]
        session = Session(
            session_id=sid,
            model=model,
            reasoner=reasoner,
            timeout_seconds=timeout_seconds,
            max_inferences=max_inferences,
            **kwargs,
        )
        self._sessions[sid] = session
        return session

    def open_session(
        self,
        session_id: str | None = None,
        model: OntologyModel | None = None,
        reasoner: Reasoner | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
        **kwargs: Any,
    ) -> Session:
        return self.create_session(
            session_id=session_id,
            model=model,
            reasoner=reasoner,
            timeout_seconds=timeout_seconds,
            max_inferences=max_inferences,
            **kwargs,
        )

    def get_session(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def register_session(self, session: Session) -> Session:
        self._sessions[session.session_id] = session
        return session

    def close_session(self, session_id: str) -> bool:
        return self._sessions.pop(session_id, None) is not None

    def list_sessions(self) -> list[str]:
        return list(self._sessions.keys())


class Engine:
    """High-level facade orchestrating sessions, querying, and validation."""

    def __init__(self) -> None:
        self.session_manager = SessionManager()
        self._prolog_available: bool | None = None

    @property
    def active_backend_name(self) -> str:
        if self._prolog_available is None:
            self._prolog_available = PrologReasoner().is_available
        return "prolog" if self._prolog_available else "python"

    @property
    def available_backends(self) -> list[str]:
        if self._prolog_available is None:
            self._prolog_available = PrologReasoner().is_available
        backends = ["python"]
        if self._prolog_available:
            backends.append("prolog")
        return backends

    def query(
        self,
        model: OntologyModel,
        query_str: str,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> QueryResult:
        reasoner: Reasoner | None = None
        if max_results is not None:
            prolog = PrologReasoner(max_results=max_results)
            reasoner = prolog if prolog.is_available else PythonReasoner(max_results=max_results)
        session = Session(model=model, reasoner=reasoner)
        results = session.execute(
            query_str,
            max_results=max_results,
            truncate_results=truncate_results,
        )
        if results:
            return results[-1]
        return QueryResult(
            query_text=query_str,
            statement_type="query",
            summary="No results.",
        )
