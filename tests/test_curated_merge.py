"""Tests for curation-preserving ontology model merge."""

from __future__ import annotations

import unittest

from ontology_spider.api import DEFAULT_CURATED_ATTRS, merge_curated_model
from ontology_spider.model import OntologyModel, Provenance, Relation


class TestCuratedMerge(unittest.TestCase):
    def test_merge_preserves_curated_fields_and_refreshes_structure(self) -> None:
        existing = OntologyModel(uri="urn:test:v1")
        existing.upsert_entity(
            "orders",
            name="Customer Orders",
            description="Canonical order table",
            owner="revops",
            certified=True,
            intent="revenue_reporting",
            business_term="SalesOrder",
            row_count=10,
        )
        existing.upsert_entity("legacy_tmp", name="Old Temp Table")
        existing.add_assertion(
            Relation("orders", "semantic_fk_to", "customers"),
            Provenance(source="human_review"),
            attributes={"description": "Verified billing link", "containment": 0.99},
        )
        existing.add_assertion(
            Relation("legacy_tmp", "subclass_of", "tabular_table"),
            Provenance(source="scan"),
        )

        refreshed = OntologyModel(uri="urn:test:v2")
        refreshed.upsert_entity(
            "orders",
            name="",
            description="",
            owner="  ",
            certified=None,
            row_count=42,
        )
        refreshed.upsert_entity("payments", name="Payments")
        refreshed.add_assertion(
            Relation("orders", "semantic_fk_to", "customers"),
            Provenance(source="auto_scan"),
            attributes={"containment": 1.0},
        )
        refreshed.add_assertion(
            Relation("payments", "references_table", "orders"),
            Provenance(source="auto_scan"),
        )

        merged, report = existing.merge_curated(refreshed)
        self.assertEqual(DEFAULT_CURATED_ATTRS[0], "description")
        self.assertEqual(report["entities_added"], 1)
        self.assertEqual(report["entities_updated"], 2)
        self.assertEqual(report["entities_removed"], 2)
        self.assertGreaterEqual(report["curated_fields_preserved"], 6)
        self.assertEqual(report["assertions_refreshed"], 2)

        orders = merged.get_entity("orders")
        assert orders is not None
        self.assertEqual(orders.name, "Customer Orders")
        self.assertEqual(orders.attributes["description"], "Canonical order table")
        self.assertEqual(orders.attributes["owner"], "revops")
        self.assertTrue(orders.attributes["certified"])
        self.assertEqual(orders.attributes["intent"], "revenue_reporting")
        self.assertEqual(orders.attributes["business_term"], "SalesOrder")
        self.assertEqual(orders.attributes["row_count"], 42)
        self.assertIsNone(merged.get_entity("legacy_tmp"))

        fk_asrt = merged.query(subject="orders", predicate="semantic_fk_to", object="customers")[0]
        self.assertEqual(fk_asrt.attributes["description"], "Verified billing link")
        self.assertEqual(fk_asrt.attributes["containment"], 1.0)

        # With preserve_existing_assertions=True, legacy entity & assertion remain
        union_merged, union_report = merge_curated_model(
            existing, refreshed, preserve_existing_assertions=True
        )
        self.assertIsNotNone(union_merged.get_entity("legacy_tmp"))
        self.assertEqual(union_report["assertions_preserved"], 1)
        self.assertEqual(union_report["entities_removed"], 0)


if __name__ == "__main__":
    unittest.main()
