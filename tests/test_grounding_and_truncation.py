"""Tests for explicit truncation metadata, evidence states, and answer-grounding verification."""

from __future__ import annotations

import io
import json
import unittest

from ontology_spider.api import run_query, verify_grounded_response
from ontology_spider.dialog_runner import DialogSession
from ontology_spider.mcp.server import MCPServer
from ontology_spider.mcp.transport import StdioTransport
from ontology_spider.model import OntologyModel, Provenance, Relation
from ontology_spider.prolog.reasoner import PrologReasoner
from ontology_spider.reasoning.base import QueryExecutionError
from ontology_spider.reasoning.python_backend import PythonReasoner
from ontology_spider.traversal import TraversalDialogueManager


class _FakeTransport(StdioTransport):
    def __init__(self, in_text: str = "") -> None:
        self.in_stream = io.StringIO(in_text)
        self.out_stream = io.StringIO()

    def get_output_messages(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.out_stream.getvalue().splitlines()
            if line.strip() and not line.startswith("Content-Length:")
        ]


def _build_chain_model(length: int = 6) -> OntologyModel:
    model = OntologyModel(uri="urn:test:trunc")
    prov = Provenance(source="test")
    for i in range(length):
        model.add_assertion(Relation(f"n{i}", "subclass_of", f"n{i + 1}"), prov)
    for j in range(3):
        model.upsert_entity(f"drone_{j}", kind="drone", tier="gold")
        model.add_assertion(Relation(f"drone_{j}", "instance_of", "uav"), prov)
    return model


class TestTruncationAndGrounding(unittest.TestCase):
    def test_python_reasoner_and_api_truncation_opt_in(self) -> None:
        model = _build_chain_model(5)

        # Default truncate_results=False must still raise
        with self.assertRaises(QueryExecutionError):
            run_query(model, "query ancestors of n0", max_results=2)

        # Opt-in truncate_results=True slices deterministically with metadata
        res = run_query(model, "query ancestors of n0", max_results=2, truncate_results=True)
        self.assertTrue(res.truncated)
        self.assertEqual(res.total_count, 5)
        self.assertEqual(len(res.answers), 2)
        self.assertEqual(res.evidence_state, "inferred")
        d = res.to_dict()
        self.assertTrue(d["truncated"])
        self.assertEqual(d["total_count"], 5)

        # Direct PythonReasoner truncation check
        py = PythonReasoner(max_results=2)
        py_res = py.query(model, "ancestors", subject="n0", truncate_results=True)
        self.assertTrue(py_res.truncated)
        self.assertEqual(py_res.total_count, 5)
        self.assertEqual(len(py_res.answers), 2)

    @unittest.skipUnless(PrologReasoner().is_available, "swipl not installed")
    def test_prolog_reasoner_truncation_opt_in(self) -> None:
        model = _build_chain_model(5)
        prolog = PrologReasoner(max_results=2)
        res = prolog.query(model, "ancestors", subject="n0", truncate_results=True)
        self.assertTrue(res.truncated)
        self.assertEqual(res.total_count, 5)
        self.assertEqual(len(res.answers), 2)

    def test_dialog_session_traversal_and_mcp_truncation(self) -> None:
        model = _build_chain_model(5)
        ds = DialogSession(model=model, reasoner=PythonReasoner())
        turn_anc = ds.run_text("query ancestors of n0")
        self.assertEqual(turn_anc[-1].evidence_state, "inferred")

        from ontology_spider.dialog import parse_dialog
        doc = parse_dialog("dialog urn:t\nquery ancestors of n0\nquery recommend uav [tier=gold]\nquery count ancestors of n0\nquery what is n0?")
        r_anc = ds.execute_statement(doc.statements[0], max_results=2, truncate_results=True)
        r_rec = ds.execute_statement(doc.statements[1])
        r_cnt = ds.execute_statement(doc.statements[2])
        r_obs = ds.execute_statement(doc.statements[3], max_results=1, truncate_results=True)

        self.assertTrue(r_anc.truncated)
        self.assertEqual(r_anc.total_count, 5)
        self.assertEqual(r_rec.evidence_state, "recommended")
        self.assertEqual(r_cnt.evidence_state, "aggregated")
        self.assertEqual(r_obs.evidence_state, "observed")
        self.assertFalse(r_obs.truncated)  # n0 has 1 direct fact (n0 subclass_of n1)

        mgr = TraversalDialogueManager(model=model, reasoner=PythonReasoner())
        t_res = mgr.query("query ancestors of n0", max_results=2, truncate_results=True)
        self.assertTrue(t_res.truncated)
        self.assertEqual(t_res.total_count, 5)

        # MCP server query truncation payload
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "session_open", "arguments": {"session_id": "s_tr"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_dialog", "arguments": {"session_id": "s_tr", "dialog_text": "assert a subclass_of b\nassert b subclass_of c\nassert c subclass_of d"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "query", "arguments": {"session_id": "s_tr", "query": "query ancestors of a", "max_results": 2, "truncate_results": True}}},
        ]
        raw_in = "\n".join(json.dumps(m) for m in msgs) + "\n"
        transport = _FakeTransport(raw_in)
        server = MCPServer(transport=transport, backend="python")
        server.run()
        q_resp = transport.get_output_messages()[2]["result"]
        self.assertTrue(q_resp["truncated"])
        self.assertEqual(q_resp["returned_count"], 2)
        self.assertEqual(q_resp["total_count"], 3)
        self.assertEqual(q_resp["evidence_state"], "inferred")

    def test_verify_grounded_response_checks(self) -> None:
        model = _build_chain_model(5)

        # 1. Truncated completeness overclaim rejected, qualified accepted
        trunc_res = run_query(model, "query ancestors of n0", max_results=2, truncate_results=True)
        bad_trunc = verify_grounded_response(
            trunc_res,
            "All ancestors of n0 are n1 and n2.",
            question="ancestors of n0",
        )
        self.assertFalse(bad_trunc["verified"])
        self.assertIn("truncation_completeness_overclaim", bad_trunc["violations"][0])
        self.assertIn("truncated", bad_trunc["fallback_summary"])

        ok_trunc = verify_grounded_response(
            trunc_res,
            "Partial results (showing 2 of 5): n1 and n2.",
            question="ancestors of n0",
        )
        self.assertTrue(ok_trunc["verified"])

        # 2. Recommended vs executed epistemic separation
        rec_res = run_query(model, "query recommend uav [tier=gold]")
        bad_rec = verify_grounded_response(rec_res, "Executed drone_0 and committed deployment.")
        self.assertFalse(bad_rec["verified"])
        self.assertIn("epistemic_overclaim_recommended_as_executed", bad_rec["violations"][0])

        ok_rec = verify_grounded_response(rec_res, "Recommended candidates: drone_0, drone_1, drone_2 (found 3).")
        self.assertTrue(ok_rec["verified"])

        # 3. Numeric consistency for aggregated count
        cnt_res = run_query(model, "query count ancestors of n0")
        bad_cnt = verify_grounded_response(cnt_res, "There are 99 ancestors.")
        self.assertFalse(bad_cnt["verified"])
        self.assertIn("numeric_mismatch", bad_cnt["violations"][0])

        ok_cnt = verify_grounded_response(cnt_res, "The ancestor count is 5.")
        self.assertTrue(ok_cnt["verified"])

        # 4. Empty result overclaim
        empty_res = run_query(model, "query ancestors of unknown_node")
        bad_empty = verify_grounded_response(empty_res, "Found 2 matching ancestors.")
        self.assertFalse(bad_empty["verified"])
        self.assertTrue(any("empty_result_overclaim" in v for v in bad_empty["violations"]))


if __name__ == "__main__":
    unittest.main()
