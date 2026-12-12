"""Zero-dependency tabular profiler, semantic FK discoverer, and ModelSource adapter."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ontology_spider.model import (
    INSTANCE_OF,
    SUBCLASS_OF,
    OntologyModel,
    Provenance,
    Relation,
)
from ontology_spider.seam import ModelSource

_DATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ISO-8601", re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$")),
    ("YYYY-MM-DD", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("YYYY/MM/DD", re.compile(r"^\d{4}/\d{2}/\d{2}$")),
    ("MM/DD/YYYY", re.compile(r"^\d{2}/\d{2}/\d{4}$")),
)

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d+|\d+\.|\.\d+)$")
_BOOL_VALS = frozenset({"true", "false"})
_TOKEN_STOPWORDS = frozenset({"id", "code", "num", "no", "key", "fk", "pk"})


def _safe_id(raw: str) -> str:
    """Convert an arbitrary identifier into a .dialog- and Prolog-safe slug."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", raw.strip()).strip("_").lower()
    if not cleaned:
        return "unnamed"
    if cleaned[0].isdigit():
        return f"n_{cleaned}"
    return cleaned


def _is_null(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip() == ""
    return False


def _detect_date_format(values: list[str]) -> str | None:
    if not values:
        return None
    threshold = max(1, int(len(values) * 0.9))
    for fmt_name, pattern in _DATE_PATTERNS:
        matches = sum(1 for v in values if pattern.match(v))
        if matches >= threshold and matches == len(values):
            return fmt_name
    for fmt_name, pattern in _DATE_PATTERNS:
        matches = sum(1 for v in values if pattern.match(v))
        if len(values) >= 10 and matches >= threshold:
            return fmt_name
    return None


def _infer_column_type(values: list[str], detected_date: str | None) -> str:
    if not values:
        return "null"
    if detected_date is not None:
        return "date"
    lows = [v.lower() for v in values]
    if all(v in _BOOL_VALS for v in lows):
        return "boolean"
    if all(_INT_RE.match(v) for v in values):
        return "integer"
    if all(_INT_RE.match(v) or _FLOAT_RE.match(v) for v in values):
        return "float"
    return "string"


def profile_table_columns(
    rows: Sequence[Mapping[str, Any]],
    *,
    unique_threshold: float = 0.95,
) -> dict[str, dict[str, Any]]:
    """Profile columns of a row list using purely stdlib statistics."""
    col_names: list[str] = []
    seen_cols: set[str] = set()
    for row in rows:
        for k in row:
            ks = str(k)
            if ks not in seen_cols:
                seen_cols.add(ks)
                col_names.append(ks)

    row_count = len(rows)
    profiles: dict[str, dict[str, Any]] = {}
    for col in col_names:
        non_null_strs: list[str] = []
        for row in rows:
            val = row.get(col)
            if not _is_null(val):
                non_null_strs.append(str(val).strip())

        non_null_count = len(non_null_strs)
        all_null = non_null_count == 0
        distinct_vals = set(non_null_strs)
        distinct_count = len(distinct_vals)
        distinct_ratio = round(distinct_count / non_null_count, 4) if non_null_count > 0 else 0.0
        is_unique_key_candidate = non_null_count > 0 and distinct_ratio >= unique_threshold
        detected_date = _detect_date_format(non_null_strs)
        inferred_type = _infer_column_type(non_null_strs, detected_date)

        profiles[col] = {
            "row_count": row_count,
            "non_null_count": non_null_count,
            "all_null": all_null,
            "distinct_count": distinct_count,
            "distinct_ratio": distinct_ratio,
            "is_unique_key_candidate": is_unique_key_candidate,
            "inferred_type": inferred_type,
            "detected_date_format": detected_date,
        }
    return profiles


def _name_tokens(table_name: str, col_name: str) -> set[str]:
    """Split table and column names into normalized semantic tokens."""
    combined = f"{table_name}_{col_name}"
    parts = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", combined).lower()
    raw_tokens = re.split(r"[^a-z0-9]+", parts)
    tokens: set[str] = set()
    for tok in raw_tokens:
        if not tok or tok in _TOKEN_STOPWORDS:
            continue
        if len(tok) > 3 and tok.endswith("s"):
            tokens.add(tok[:-1])
        tokens.add(tok)
    return tokens


def _check_dense_integer_coincidence(
    src_distinct: set[str],
    dst_distinct: set[str],
    src_tokens: set[str],
    dst_tokens: set[str],
) -> str | None:
    """Reject coincidental numeric subset matches lacking shared semantic name tokens."""
    if src_tokens & dst_tokens:
        return None
    if not src_distinct or not dst_distinct:
        return None
    if not (
        all(_INT_RE.match(v) for v in src_distinct)
        and all(_INT_RE.match(v) for v in dst_distinct)
    ):
        return None

    dst_ints = [int(v) for v in dst_distinct]
    src_ints = [int(v) for v in src_distinct]
    if all(0 <= v <= 16 for v in dst_ints) and all(0 <= v <= 16 for v in src_ints):
        return "dense_small_integer_domain_1_to_16"

    if len(dst_ints) >= 3 and len(src_ints) >= 2:
        min_v = min(dst_ints)
        max_v = max(dst_ints)
        span = max_v - min_v + 1
        if span > 0 and (len(set(dst_ints)) / span) >= 0.90:
            return "dense_contiguous_integer_sequence_without_name_match"

    return None


def discover_semantic_fks(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    min_containment: float = 0.85,
    unique_threshold: float = 0.95,
) -> dict[str, Any]:
    """Discover value-confirmed foreign key relationships across tabular datasets."""
    profiles: dict[str, dict[str, dict[str, Any]]] = {}
    col_non_null: dict[tuple[str, str], list[str]] = {}
    col_distinct: dict[tuple[str, str], set[str]] = {}

    for tname, rows in tables.items():
        profiles[tname] = profile_table_columns(rows, unique_threshold=unique_threshold)
        for col in profiles[tname]:
            vals = [str(r[col]).strip() for r in rows if not _is_null(r.get(col))]
            col_non_null[(tname, col)] = vals
            col_distinct[(tname, col)] = set(vals)

    confirmed_fks: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []

    table_names = sorted(tables.keys())
    for src_t in table_names:
        for src_c, src_prof in profiles[src_t].items():
            if src_prof["all_null"] or src_prof["inferred_type"] in ("boolean", "float", "date"):
                continue
            src_vals = col_non_null[(src_t, src_c)]
            src_dist = col_distinct[(src_t, src_c)]
            if not src_vals:
                continue

            for dst_t in table_names:
                if dst_t == src_t:
                    continue
                for dst_c, dst_prof in profiles[dst_t].items():
                    if dst_prof["all_null"] or dst_prof["inferred_type"] in ("boolean", "float", "date"):
                        continue
                    dst_dist = col_distinct[(dst_t, dst_c)]
                    if not dst_dist:
                        continue

                    matches = sum(1 for v in src_vals if v in dst_dist)
                    containment = matches / len(src_vals)
                    if containment < min_containment:
                        continue

                    src_tokens = _name_tokens(src_t, src_c)
                    dst_tokens = _name_tokens(dst_t, dst_c)
                    rejection_reason = _check_dense_integer_coincidence(
                        src_dist, dst_dist, src_tokens, dst_tokens
                    )
                    if rejection_reason is not None:
                        rejected_candidates.append({
                            "source_table": src_t,
                            "source_column": src_c,
                            "target_table": dst_t,
                            "target_column": dst_c,
                            "containment": round(containment, 4),
                            "rejection_reason": rejection_reason,
                        })
                        continue

                    fanout_risk = bool(dst_prof["distinct_ratio"] < unique_threshold)
                    confirmed_fks.append({
                        "source_table": src_t,
                        "source_column": src_c,
                        "target_table": dst_t,
                        "target_column": dst_c,
                        "containment": round(containment, 4),
                        "target_distinct_ratio": dst_prof["distinct_ratio"],
                        "fanout_risk": fanout_risk,
                        "shared_tokens": sorted(src_tokens & dst_tokens),
                    })

    return {
        "profiles": profiles,
        "confirmed_fks": confirmed_fks,
        "rejected_candidates": rejected_candidates,
    }


def _load_table_file(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Load tabular data from a .csv, .jsonl, .ndjson, or .json file."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with open(path, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            return {path.stem: [dict(row) for row in reader]}
    if suffix in (".jsonl", ".ndjson"):
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if clean:
                item = json.loads(clean)
                if isinstance(item, dict):
                    rows.append(item)
        return {path.stem: rows}
    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            return {path.stem: [dict(item) for item in payload if isinstance(item, dict)]}
        if isinstance(payload, dict):
            tables: dict[str, list[dict[str, Any]]] = {}
            for k, v in payload.items():
                if isinstance(v, list):
                    tables[str(k)] = [dict(item) for item in v if isinstance(item, dict)]
            if tables:
                return tables
        raise ValueError(f"Unsupported JSON tabular shape in {path}")
    raise ValueError(f"Unsupported tabular file format: {path}")


def load_tables_from_path(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load one or more named tables from a file path or directory."""
    p = Path(path)
    if p.is_file():
        return _load_table_file(p)
    if p.is_dir():
        tables: dict[str, list[dict[str, Any]]] = {}
        supported = {".csv", ".jsonl", ".ndjson", ".json"}
        for child in sorted(p.iterdir()):
            if child.is_file() and child.suffix.lower() in supported:
                tables.update(_load_table_file(child))
        if not tables:
            raise ValueError(f"No tabular files (.csv, .jsonl, .json) found in {p}")
        return tables
    raise FileNotFoundError(f"Tabular source path not found: {p}")


def bootstrap_from_tables(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    uri: str = "urn:ontology:tabular",
    include_rows: bool = False,
    min_containment: float = 0.85,
    unique_threshold: float = 0.95,
) -> tuple[OntologyModel, dict[str, Any]]:
    """Bootstrap an OntologyModel and diagnostic report from tabular datasets."""
    discovery = discover_semantic_fks(
        tables,
        min_containment=min_containment,
        unique_threshold=unique_threshold,
    )
    model = OntologyModel(uri=uri)
    prov = Provenance(source="tabular_bootstrap")

    model.upsert_entity("tabular_table", name="Tabular Table", kind="schema_class")
    model.upsert_entity("tabular_column", name="Tabular Column", kind="schema_class")

    profiles: dict[str, dict[str, dict[str, Any]]] = discovery["profiles"]
    for tname in sorted(tables.keys()):
        rows = tables[tname]
        t_id = f"table_{_safe_id(tname)}"
        t_cols = profiles.get(tname, {})
        model.upsert_entity(
            t_id,
            name=tname,
            kind="table",
            table_name=tname,
            row_count=len(rows),
            column_count=len(t_cols),
        )
        model.add_assertion(Relation(t_id, SUBCLASS_OF, "tabular_table"), prov)

        for col_name, prof in t_cols.items():
            c_id = f"col_{_safe_id(tname)}_{_safe_id(col_name)}"
            c_attrs: dict[str, Any] = {
                "kind": "column",
                "table": tname,
                "column": col_name,
                "row_count": prof["row_count"],
                "non_null_count": prof["non_null_count"],
                "all_null": prof["all_null"],
                "distinct_count": prof["distinct_count"],
                "distinct_ratio": prof["distinct_ratio"],
                "is_unique_key_candidate": prof["is_unique_key_candidate"],
                "inferred_type": prof["inferred_type"],
            }
            if prof["detected_date_format"] is not None:
                c_attrs["detected_date_format"] = prof["detected_date_format"]
            model.upsert_entity(c_id, name=f"{tname}.{col_name}", attributes=c_attrs)
            model.add_assertion(Relation(c_id, INSTANCE_OF, "tabular_column"), prov)
            model.add_assertion(Relation(t_id, "has_column", c_id), prov)

        if include_rows:
            for idx, row in enumerate(rows, start=1):
                r_id = f"row_{_safe_id(tname)}_{idx}"
                r_attrs = {str(k): v for k, v in row.items() if not _is_null(v)}
                r_attrs["row_index"] = idx
                model.upsert_entity(r_id, attributes=r_attrs)
                model.add_assertion(Relation(r_id, INSTANCE_OF, t_id), prov)

    for fk in discovery["confirmed_fks"]:
        src_t = fk["source_table"]
        src_c = fk["source_column"]
        dst_t = fk["target_table"]
        dst_c = fk["target_column"]
        src_col_id = f"col_{_safe_id(src_t)}_{_safe_id(src_c)}"
        dst_col_id = f"col_{_safe_id(dst_t)}_{_safe_id(dst_c)}"
        src_tbl_id = f"table_{_safe_id(src_t)}"
        dst_tbl_id = f"table_{_safe_id(dst_t)}"

        model.add_assertion(
            Relation(src_col_id, "semantic_fk_to", dst_col_id),
            prov,
            attributes={
                "containment": fk["containment"],
                "target_distinct_ratio": fk["target_distinct_ratio"],
                "fanout_risk": fk["fanout_risk"],
            },
        )
        model.add_assertion(
            Relation(src_tbl_id, "references_table", dst_tbl_id),
            prov,
            attributes={
                "via_column": src_c,
                "target_column": dst_c,
                "fanout_risk": fk["fanout_risk"],
            },
        )

    return model, discovery


class TabularModelSource(ModelSource):
    """Loads and bootstraps an OntologyModel from CSV/JSONL/JSON tables or mappings."""

    def __init__(
        self,
        source: str | Path | Mapping[str, Sequence[Mapping[str, Any]]],
        *,
        uri: str = "urn:ontology:tabular",
        include_rows: bool = False,
        min_containment: float = 0.85,
        unique_threshold: float = 0.95,
    ) -> None:
        self.source = source
        self.uri = uri
        self.include_rows = include_rows
        self.min_containment = min_containment
        self.unique_threshold = unique_threshold
        self.last_report: dict[str, Any] = {}

    def load(self) -> OntologyModel:
        if isinstance(self.source, Mapping):
            tables: Mapping[str, Sequence[Mapping[str, Any]]] = self.source
        else:
            tables = load_tables_from_path(self.source)
        model, report = bootstrap_from_tables(
            tables,
            uri=self.uri,
            include_rows=self.include_rows,
            min_containment=self.min_containment,
            unique_threshold=self.unique_threshold,
        )
        self.last_report = report
        return model
