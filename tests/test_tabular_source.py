"""Tests for zero-dependency TabularModelSource, semantic FK discovery, and bootstrap CLI."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ontology_spider.api import TabularModelSource, bootstrap_from_tables, export_model, load_model
from ontology_spider.cli import main as cli_main
from ontology_spider.seam import TabularModelSource as SeamTabularModelSource
from ontology_spider.tabular import discover_semantic_fks, profile_table_columns


class TestTabularSource(unittest.TestCase):
    def test_profile_columns_null_uniqueness_and_dates(self) -> None:
        rows = [
            {"id": "1", "email": "a@x.com", "empty_col": None, "created": "2026-01-01", "flag": "true", "score": "1.5"},
            {"id": "2", "email": "b@x.com", "empty_col": "", "created": "2026-01-02", "flag": "false", "score": "2.5"},
            {"id": "3", "email": "c@x.com", "empty_col": "  ", "created": "2026-01-03", "flag": "true", "score": "3.0"},
        ]
        prof = profile_table_columns(rows)
        self.assertTrue(prof["empty_col"]["all_null"])
        self.assertEqual(prof["empty_col"]["distinct_ratio"], 0.0)
        self.assertFalse(prof["empty_col"]["is_unique_key_candidate"])

        self.assertTrue(prof["id"]["is_unique_key_candidate"])
        self.assertEqual(prof["id"]["distinct_ratio"], 1.0)
        self.assertEqual(prof["id"]["inferred_type"], "integer")

        self.assertEqual(prof["created"]["detected_date_format"], "YYYY-MM-DD")
        self.assertEqual(prof["created"]["inferred_type"], "date")
        self.assertEqual(prof["flag"]["inferred_type"], "boolean")
        self.assertEqual(prof["score"]["inferred_type"], "float")

    def test_semantic_fk_discovery_guards_and_fanout(self) -> None:
        tables = {
            "customers": [
                {"customer_id": "CUST-101", "tier_rank": "1", "non_unique_group": "G1"},
                {"customer_id": "CUST-102", "tier_rank": "2", "non_unique_group": "G1"},
                {"customer_id": "CUST-103", "tier_rank": "3", "non_unique_group": "G2"},
            ],
            "orders": [
                {"order_id": "ORD-1", "customer_id": "CUST-101", "priority_level": "1", "group_tag": "G1"},
                {"order_id": "ORD-2", "customer_id": "CUST-102", "priority_level": "2", "group_tag": "G1"},
                {"order_id": "ORD-3", "customer_id": "CUST-103", "priority_level": "1", "group_tag": "G2"},
            ],
            "bins": [
                {"bin_seq": "1"},
                {"bin_seq": "2"},
                {"bin_seq": "3"},
            ],
            "tickets": [
                {"severity_num": "1", "day_index": "1"},
                {"severity_num": "2", "day_index": "2"},
                {"severity_num": "3", "day_index": "3"},
            ],
        }
        report = discover_semantic_fks(tables)
        confirmed = report["confirmed_fks"]
        rejected = report["rejected_candidates"]

        # True FK confirmed: orders.customer_id -> customers.customer_id
        cust_fk = next(
            (fk for fk in confirmed if fk["source_table"] == "orders" and fk["source_column"] == "customer_id" and fk["target_table"] == "customers"),
            None,
        )
        self.assertIsNotNone(cust_fk)
        assert cust_fk is not None
        self.assertEqual(cust_fk["containment"], 1.0)
        self.assertFalse(cust_fk["fanout_risk"])

        # Non-unique target triggers fanout_risk=True
        grp_fk = next(
            (fk for fk in confirmed if fk["source_table"] == "orders" and fk["source_column"] == "group_tag" and fk["target_table"] == "customers"),
            None,
        )
        self.assertIsNotNone(grp_fk)
        assert grp_fk is not None
        self.assertTrue(grp_fk["fanout_risk"])

        # Dense small integer coincidence without name match is rejected
        coincidence = [
            r for r in rejected
            if r["source_table"] == "orders" and r["source_column"] == "priority_level"
            and r["target_table"] == "bins" and r["target_column"] == "bin_seq"
        ]
        self.assertTrue(coincidence)
        self.assertIn("dense_", coincidence[0]["rejection_reason"])

        # Contiguous large integer sequence >= 17 without shared name tokens is rejected too
        wide_tables = {
            "items": [{"item_seq": str(i)} for i in range(100, 120)],
            "widgets": [{"slot_number": str(i)} for i in range(100, 108)],
        }
        wide_report = discover_semantic_fks(wide_tables)
        self.assertFalse(wide_report["confirmed_fks"])
        self.assertEqual(
            wide_report["rejected_candidates"][0]["rejection_reason"],
            "dense_contiguous_integer_sequence_without_name_match",
        )

    def test_tabular_model_source_files_dialog_roundtrip_and_cli(self) -> None:
        self.assertIs(SeamTabularModelSource, TabularModelSource)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with open(root / "users.csv", "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=["user_id", "joined_on"])
                writer.writeheader()
                writer.writerow({"user_id": "u1", "joined_on": "2026-02-01"})
                writer.writerow({"user_id": "u2", "joined_on": "2026-02-02"})

            with open(root / "events.jsonl", "w", encoding="utf-8") as f:
                f.write(json.dumps({"event_id": "e1", "user_id": "u1"}) + "\n")
                f.write(json.dumps({"event_id": "e2", "user_id": "u2"}) + "\n")

            src = TabularModelSource(root, include_rows=True)
            model = load_model(src)
            self.assertIn("table_users", model.entities)
            self.assertIn("col_users_user_id", model.entities)
            self.assertIn("row_users_1", model.entities)
            self.assertTrue(
                model.query(subject="col_events_user_id", predicate="semantic_fk_to", object="col_users_user_id")
            )

            # Dialog export + reload roundtrip
            dialog_text = export_model(model, "dialog")
            reloaded = load_model(dialog_text)
            self.assertEqual(len(reloaded.assertions), len(model.assertions))

            # CLI bootstrap to dialog and json
            out_dialog = root / "out" / "boot.dialog"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["bootstrap", str(root), "--format", "dialog", "-o", str(out_dialog)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_dialog.is_file())
            self.assertIn("semantic_fk_to", out_dialog.read_text(encoding="utf-8"))

            # JSON file mapping mode via CLI
            json_bundle = root / "bundle.json"
            json_bundle.write_text(
                json.dumps({
                    "depts": [{"dept_id": "D1", "name": "Ops"}],
                    "staff": [{"staff_id": "S1", "dept_id": "D1"}],
                }),
                encoding="utf-8",
            )
            out_json = root / "boot.json"
            with redirect_stdout(io.StringIO()):
                rc_json = cli_main(["bootstrap", str(json_bundle), "--format", "json", "-o", str(out_json)])
            self.assertEqual(rc_json, 0)
            self.assertIn("semantic_fk_to", out_json.read_text(encoding="utf-8"))

    def test_bootstrap_from_tables_in_memory(self) -> None:
        model, report = bootstrap_from_tables({
            "parents": [{"parent_id": "P1"}],
            "children": [{"child_id": "C1", "parent_id": "P1"}],
        })
        self.assertTrue(report["confirmed_fks"])
        self.assertTrue(model.query(predicate="references_table"))


if __name__ == "__main__":
    unittest.main()
