"""SWI-Prolog reasoner bridge executing queries with proof traces and limits."""

from __future__ import annotations

import json
import os
import shutil
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from ontology_spider.model import OntologyModel, normalize_attr_scalar
from ontology_spider.prolog.translator import model_to_prolog_facts, prolog_safe_string
from ontology_spider.prolog.worker import PersistentPrologWorker
from ontology_spider.reasoning.base import (
    Explanation,
    QueryExecutionError,
    QuerySpec,
    ReasonerAnswer,
    ReasonerResult,
)
from ontology_spider.reasoning.base import (
    QueryInferenceLimitError as BaseQueryInferenceLimitError,
)
from ontology_spider.reasoning.base import (
    QueryTimeoutError as BaseQueryTimeoutError,
)


class PrologError(QueryExecutionError):
    """Base error for Prolog reasoning."""


class PrologUnavailableError(PrologError):
    """Raised when swipl executable is not installed on the system."""


class PrologExecutionError(PrologError):
    """Raised when a query fails runtime caps or execution constraints."""


class QueryTimeoutError(PrologError, BaseQueryTimeoutError):
    """Raised when a query exceeds its allocated time limit."""


class QueryInferenceLimitError(PrologError, BaseQueryInferenceLimitError):
    """Raised when a query exceeds its allocated inference cap."""


def find_swipl_executable() -> str | None:
    """Locate the SWI-Prolog executable on PATH or standard directories."""
    found = shutil.which("swipl")
    if found:
        return found

    # Windows fallback locations
    windows_candidates = [
        r"C:\Program Files\swipl\bin\swipl.exe",
        r"C:\Program Files (x86)\swipl\bin\swipl.exe",
    ]
    for cand in windows_candidates:
        if os.path.isfile(cand):
            return cand

    # Linux / macOS fallback locations
    posix_candidates = [
        "/usr/bin/swipl",
        "/usr/local/bin/swipl",
        "/opt/homebrew/bin/swipl",
    ]
    for cand in posix_candidates:
        if os.path.isfile(cand):
            return cand

    return None


class PrologReasoner:
    """Thread-safe interface to the SWI-Prolog reasoner with process isolation."""

    _lock = threading.Lock()
    _workers: dict[str, PersistentPrologWorker] = {}

    def __init__(
        self, swipl_path: str | None = None, max_results: int = 1000
    ) -> None:
        if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results <= 0:
            raise ValueError("max_results must be a positive integer")
        self.swipl_path = swipl_path or find_swipl_executable()
        self.rules_path = Path(__file__).parent / "rules.pl"
        self.max_results = int(max_results)
        self._facts_cache: OrderedDict[tuple[str, int], str] = OrderedDict()
        self._cache_capacity: int = 8

    @property
    def is_available(self) -> bool:
        return bool(self.swipl_path and os.path.isfile(self.swipl_path))

    @property
    def name(self) -> str:
        return "prolog"

    def query(
        self,
        model: OntologyModel,
        spec: QuerySpec | str = "",
        subject: str | None = None,
        predicate: str | None = None,
        object: str | None = None,
        req_key: str | None = None,
        req_val: Any | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1000000,
        **kwargs: Any,
    ) -> ReasonerResult:
        """Run a query goal against model facts using SWI-Prolog."""
        if not self.is_available:
            raise PrologUnavailableError(
                "SWI-Prolog (swipl) was not found. Please install SWI-Prolog to enable logic reasoning."
            )

        if "goal_type" in kwargs:
            spec = kwargs.pop("goal_type")

        # Support QuerySpec instance passed as spec
        if isinstance(spec, QuerySpec):
            g_type = spec.kind
            s = spec.subject or (spec.object if spec.kind == "recommend" else None)
            p = spec.predicate
            o = spec.object
            rk = spec.filter_key
            rv = spec.filter_val
            filter_attrs = dict(spec.filter_attributes)
            to = spec.timeout_seconds
            mi = spec.max_inferences
            spec_cap = spec.max_results
            eff_truncate = spec.truncate_results
        else:
            g_type = str(spec)
            s = subject
            p = predicate
            o = object
            rk = req_key
            rv = req_val
            filter_attrs = dict(kwargs.get("filter_attributes", {}))
            to = timeout_seconds
            mi = max_inferences
            spec_cap = kwargs.get("max_results")
            eff_truncate = bool(kwargs.get("truncate_results", False))

        with self._lock:
            return self._execute_under_lock(
                model=model,
                goal_type=g_type,
                subject=s,
                predicate=p,
                object=o,
                req_key=rk,
                req_val=rv,
                filter_attributes=filter_attrs,
                timeout_seconds=to,
                max_inferences=mi,
                max_results=spec_cap,
                truncate_results=eff_truncate,
            )

    def _execute_under_lock(
        self,
        model: OntologyModel,
        goal_type: str,
        subject: str | None,
        predicate: str | None,
        object: str | None,
        req_key: str | None,
        req_val: Any | None,
        timeout_seconds: float,
        max_inferences: int,
        filter_attributes: dict[str, Any] | None = None,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> ReasonerResult:
        model_uuid = getattr(model, "uuid", str(id(model)))
        cache_key = (model_uuid, getattr(model, "version", 0))
        if cache_key in self._facts_cache:
            facts_text = self._facts_cache[cache_key]
            self._facts_cache.move_to_end(cache_key)
        else:
            facts_text = model_to_prolog_facts(model)
            self._facts_cache[cache_key] = facts_text
            self._facts_cache.move_to_end(cache_key)
            if len(self._facts_cache) > self._cache_capacity:
                self._facts_cache.popitem(last=False)

        # Formulate the goal
        s = prolog_safe_string(subject) if subject else "Subj"
        p = prolog_safe_string(predicate) if predicate else "Pred"
        o = prolog_safe_string(object) if object else "Obj"

        if goal_type == "transitive":
            if not subject or not predicate:
                raise ValueError("Transitive query requires subject and predicate")
            goal_str = (
                f"transitive_path({s}, {p}, Target, Path, Rules, FactIds), "
                f"Result = json([value=Target, path=Path, rules=Rules, facts=FactIds])"
            )
        elif goal_type == "ancestors":
            if not subject:
                raise ValueError("Ancestors query requires subject")
            goal_str = (
                f"ancestor_of({s}, Ancestor, Path, Rules, FactIds), "
                f"Result = json([value=Ancestor, path=Path, rules=Rules, facts=FactIds])"
            )
        elif goal_type == "recommend":
            if not subject:
                raise ValueError("Recommend query requires subject")
            all_attrs = dict(filter_attributes or {})
            if req_key and req_val is not None and req_key not in all_attrs:
                all_attrs[req_key] = req_val

            if all_attrs:
                attr_terms = []
                for k, v in all_attrs.items():
                    safe_k = prolog_safe_string(k)
                    norm_v = normalize_attr_scalar(v) if isinstance(v, bool) or str(v).lower() in ("true", "false") else v
                    safe_v = prolog_safe_string(norm_v)
                    attr_terms.append(f"{safe_k}={safe_v}")
                attr_list_str = "[" + ", ".join(attr_terms) + "]"
                goal_str = (
                    f"recommend_multi({s}, {attr_list_str}, Rec, Rules, FactIds), "
                    f"Result = json([value=Rec, rules=Rules, facts=FactIds, path=[{s}, Rec]])"
                )
            else:
                goal_str = (
                    f"recommend({s}, Rec, Rules, FactIds), "
                    f"Result = json([value=Rec, rules=Rules, facts=FactIds, path=[{s}, Rec]])"
                )
        elif goal_type == "lookup":
            if not subject:
                raise ValueError("Lookup query requires subject")
            goal_str = (
                f"( triple({s}, Pred, Obj, AsrtId), OutS = {s}, OutO = Obj, Path = [{s}, Obj] "
                f"; triple(Subj, Pred, {s}, AsrtId), OutS = Subj, OutO = {s}, Path = [Subj, {s}] ), "
                f"format(string(Val), '(~w ~w ~w)', [OutS, Pred, OutO]), "
                f"Result = json([value=Val, rules=['direct_fact'], facts=[AsrtId], path=Path])"
            )
        elif goal_type == "pattern":
            goal_str = (
                f"triple({s}, {p}, {o}, AsrtId), "
                f"Result = json([value=json([subject={s}, predicate={p}, object={o}]), "
                f"rules=['base_fact'], facts=[AsrtId], path=[{s}, {o}]])"
            )
        elif goal_type == "filter":
            if not predicate or not req_key or req_val is None:
                raise ValueError("Filter query requires predicate, filter_key, and filter_val")
            fk = prolog_safe_string(req_key)
            norm_fv = normalize_attr_scalar(req_val) if isinstance(req_val, bool) or str(req_val).lower() in ("true", "false") else req_val
            fv = prolog_safe_string(norm_fv)
            goal_str = (
                f"filter_match({p}, {fk}, {fv}, Subj, Obj, AsrtId), "
                f"format(string(Val), '(~w ~w ~w)', [Subj, {p}, Obj]), "
                f"Result = json([value=Val, rules=['attribute_filter'], facts=[AsrtId], path=[Subj, Obj]])"
            )
        elif goal_type == "path":
            if not subject or not object:
                raise ValueError("Path query requires subject and object")
            if predicate:
                goal_str = (
                    f"shortest_path_pred({s}, {p}, {o}, Path, FactIds), "
                    f"atomic_list_concat(Path, ' -> ', Val), "
                    f"Result = json([value=Val, rules=['shortest_path'], facts=FactIds, path=Path])"
                )
            else:
                goal_str = (
                    f"shortest_path_anc({s}, {o}, Path, FactIds), "
                    f"atomic_list_concat(Path, ' -> ', Val), "
                    f"Result = json([value=Val, rules=['shortest_path'], facts=FactIds, path=Path])"
                )
        elif goal_type == "not":
            goal_str = (
                f"check_not_triple({s}, {p}, {o}, Val, Rules, FactIds, Path), "
                f"Result = json([value=Val, rules=Rules, facts=FactIds, path=Path])"
            )
        elif goal_type == "infinite_loop_test":
            goal_str = "infinite_loop"
        else:
            raise ValueError(f"Unknown goal type: {goal_type}")

        if not self.swipl_path:
            raise PrologUnavailableError("SWI-Prolog not found")

        worker = self._workers.get(self.swipl_path)
        if worker is None:
            worker = PersistentPrologWorker(self.swipl_path, self.rules_path)
            self._workers[self.swipl_path] = worker

        try:
            worker.sync_facts(cache_key, facts_text)
            data = worker.execute_goal(goal_str, max_inferences, timeout_seconds)
        except TimeoutError as exc:
            raise QueryTimeoutError(f"Prolog query timed out after {timeout_seconds}s") from exc
        except Exception as exc:
            raise PrologError(f"Prolog worker error: {exc}") from exc

        status = data.get("status")

        if status == "timeout":
            limit = data.get("limit", timeout_seconds)
            raise QueryTimeoutError(f"Prolog query timed out after {limit}s")

        if status == "inference_limit_exceeded":
            limit = data.get("limit", max_inferences)
            raise QueryInferenceLimitError(
                f"Prolog query exceeded inference cap of {limit} steps"
            )

        if status == "error":
            raise PrologExecutionError(f"Prolog error: {data.get('error')}")

        raw_answers = data.get("answers", [])
        eff_cap = max_results if max_results is not None else self.max_results
        if isinstance(eff_cap, bool) or not isinstance(eff_cap, int) or eff_cap <= 0:
            raise ValueError("max_results must be a positive integer")
        if not truncate_results and len(raw_answers) > eff_cap:
            raise PrologExecutionError(
                f"Query result count ({len(raw_answers)}) exceeds max_results cap ({eff_cap})."
            )

        answers: list[ReasonerAnswer] = []
        seen_answer_values = set()

        for item in raw_answers:
            val = item.get("value")
            # Deduplicate answers
            val_key = json.dumps(val, sort_keys=True) if isinstance(val, dict) else str(val)
            if val_key in seen_answer_values:
                continue
            seen_answer_values.add(val_key)

            rules = item.get("rules", [])
            facts = item.get("facts", [])
            path = item.get("path", [])

            # Map fact IDs back to Track 1 Assertion objects
            provenance_assertions = [
                model.assertions[fid]
                for fid in facts
                if fid in model.assertions
            ]

            explanation = Explanation(
                rules_fired=rules,
                fact_ids=facts,
                path=path,
                provenance_assertions=provenance_assertions,
            )
            answers.append(ReasonerAnswer(value=val, explanation=explanation))

        total_count = len(answers)
        was_truncated = False
        if total_count > eff_cap:
            answers = answers[:eff_cap]
            was_truncated = True

        return ReasonerResult(
            query_goal=goal_str,
            answers=answers,
            raw_response=data,
            truncated=was_truncated,
            total_count=total_count,
        )
