"""Evidence-state classification and deterministic answer-grounding verification."""

from __future__ import annotations

import re
from typing import Any

_COMPLETENESS_RE = re.compile(
    r"\b(?:all|every|complete list|exhaustive|none remaining|entire set|100%)\b",
    re.IGNORECASE,
)
_TRUNCATION_QUALIFIER_RE = re.compile(
    r"\b(?:truncated|partial|partially|first\s+\d+|limited to|capped at|out of\s+\d+|showing\s+\d+\s+of)\b",
    re.IGNORECASE,
)
_EXECUTED_ACTION_RE = re.compile(
    r"\b(?:executed|applied|committed|deployed|deleted|updated|written|completed the change)\b",
    re.IGNORECASE,
)
_EXPLICIT_COUNT_CLAIM_RE = re.compile(
    r"\b(?:found|returned|total(?:ing)?|there (?:are|is)|exact(?:ly)?|all)\s+(\d+)\b",
    re.IGNORECASE,
)
_POSITIVE_COUNT_RE = re.compile(
    r"\b(?:found|returned|matched)\s+([1-9]\d*)\b",
    re.IGNORECASE,
)


def classify_evidence_state(query_kind: str) -> str:
    """Map a query kind to its epistemic evidence state."""
    kind = (query_kind or "").strip().lower()
    if kind in ("lookup", "pattern", "filter"):
        return "observed"
    if kind in ("ancestors", "transitive", "path", "not"):
        return "inferred"
    if kind == "recommend":
        return "recommended"
    if kind == "count":
        return "aggregated"
    if kind == "explain":
        return "explained"
    return "inferred"


def has_provenance_truncation(answers: list[Any]) -> bool:
    """Return True if any answer's explanation slices provenance/path/fact_ids."""
    for ans in answers:
        exp = getattr(ans, "explanation", None)
        if exp is None:
            continue
        if (
            len(getattr(exp, "provenance_assertions", ())) > 10
            or len(getattr(exp, "path", ())) > 50
            or len(getattr(exp, "fact_ids", ())) > 50
        ):
            return True
    return False


def _extract_result_metadata(result: Any) -> dict[str, Any]:
    """Normalize metadata from a QueryResult, DialogTurnResult, or dict."""
    if isinstance(result, dict):
        answers = list(result.get("answers", []))
        truncated = bool(result.get("truncated", False))
        total_count = result.get("total_count")
        provenance_truncated = bool(result.get("provenance_truncated", False))
        evidence_state = str(result.get("evidence_state") or "inferred")
        summary = str(result.get("summary") or result.get("summary_text") or "")
    else:
        answers = list(getattr(result, "answers", []) or [])
        truncated = bool(getattr(result, "truncated", False))
        total_count = getattr(result, "total_count", None)
        provenance_truncated = bool(getattr(result, "provenance_truncated", False))
        evidence_state = str(getattr(result, "evidence_state", "inferred") or "inferred")
        summary = str(getattr(result, "summary", getattr(result, "summary_text", "")) or "")

    returned_count = len(answers)
    if total_count is None:
        total_count = returned_count

    formatted_vals: list[str] = []
    for ans in answers:
        if isinstance(ans, dict):
            formatted_vals.append(str(ans.get("value", ans)))
        elif hasattr(ans, "value"):
            formatted_vals.append(str(ans.value))
        else:
            formatted_vals.append(str(ans))

    return {
        "answers": answers,
        "values": formatted_vals,
        "returned_count": returned_count,
        "total_count": int(total_count),
        "truncated": truncated,
        "provenance_truncated": provenance_truncated,
        "evidence_state": evidence_state,
        "summary": summary,
    }


def _build_fallback_summary(meta: dict[str, Any]) -> str:
    """Build a deterministic, grounded summary directly from query metadata."""
    state = meta["evidence_state"]
    returned = meta["returned_count"]
    total = meta["total_count"]
    values: list[str] = meta["values"]

    if state == "aggregated" and values:
        return f"Grounded [{state}] result: count is {values[0]}."

    if not values:
        return f"Grounded [{state}] result: no matching answers returned."

    preview = ", ".join(values[:5])
    if len(values) > 5:
        preview += f", ... (+{len(values) - 5} more returned)"

    if meta["truncated"]:
        return (
            f"Grounded [{state}] result (truncated): showing {returned} of {total} "
            f"total matches: {preview}."
        )
    return f"Grounded [{state}] result ({returned} returned): {preview}."


def verify_grounded_response(
    result: Any,
    draft_text: str,
    *,
    question: str = "",
) -> dict[str, Any]:
    """Verify a natural-language draft against query facts, truncation, and epistemic state."""
    meta = _extract_result_metadata(result)
    text = (draft_text or "").strip()
    violations: list[str] = []

    returned_count: int = meta["returned_count"]
    total_count: int = meta["total_count"]
    truncated: bool = meta["truncated"]
    provenance_truncated: bool = meta["provenance_truncated"]
    evidence_state: str = meta["evidence_state"]
    values: list[str] = meta["values"]

    # 1. Numeric consistency
    if evidence_state == "aggregated" and values:
        expected_str = str(values[0]).strip()
        try:
            expected_num = int(expected_str)
        except ValueError:
            expected_num = None
        if expected_num is not None:
            mentioned_nums = [int(m) for m in re.findall(r"\b\d+\b", text)]
            if mentioned_nums and expected_num not in mentioned_nums:
                violations.append(
                    f"numeric_mismatch: draft mentions {mentioned_nums} instead of aggregated count {expected_num}"
                )
            else:
                for match in _EXPLICIT_COUNT_CLAIM_RE.finditer(text):
                    claimed = int(match.group(1))
                    if claimed != expected_num:
                        violations.append(
                            f"numeric_mismatch: draft claims count {claimed} but aggregated value is {expected_num}"
                        )
                        break
    else:
        for match in _EXPLICIT_COUNT_CLAIM_RE.finditer(text):
            claimed = int(match.group(1))
            valid_nums = {returned_count, total_count}
            if claimed not in valid_nums:
                violations.append(
                    f"numeric_mismatch: draft claims {claimed} items, expected returned={returned_count} (total={total_count})"
                )
                break

    # 2. Truncation completeness guard
    if truncated and _COMPLETENESS_RE.search(text) and not _TRUNCATION_QUALIFIER_RE.search(text):
        violations.append(
            f"truncation_completeness_overclaim: result is truncated ({returned_count}/{total_count}) "
            "but draft asserts completeness without qualification"
        )

    # 3. Epistemic-state separation
    if evidence_state == "recommended" and _EXECUTED_ACTION_RE.search(text):
        violations.append(
            "epistemic_overclaim_recommended_as_executed: recommendation results cannot be stated as executed/committed actions"
        )

    if evidence_state in ("observed", "inferred") and returned_count == 0 and _POSITIVE_COUNT_RE.search(text):
        violations.append(
            "empty_result_overclaim: draft claims positive matches when 0 answers were returned"
        )

    fallback_summary = _build_fallback_summary(meta)
    return {
        "verified": len(violations) == 0,
        "violations": violations,
        "evidence_state": evidence_state,
        "truncated": truncated,
        "provenance_truncated": provenance_truncated,
        "returned_count": returned_count,
        "total_count": total_count,
        "question": question,
        "fallback_summary": fallback_summary,
    }
