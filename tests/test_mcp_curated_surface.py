"""Tests for curated read-only MCP surface, check_readiness, check_answerable, and model_load curation."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ontology_spider.cli import build_parser
from ontology_spider.mcp.__main__ import main as mcp_main
from ontology_spider.mcp.handlers import CURATED_READONLY_TOOLS, MUTATING_TOOLS
from ontology_spider.mcp.server import MCPServer
from ontology_spider.mcp.transport import StdioTransport


class _FakeTransport(StdioTransport):
    def __init__(self, in_text: str = "") -> None:
        self.in_stream = io.StringIO(in_text)
        self.out_stream = io.StringIO()

    def get_output_messages(self) -> list[dict]:
        output = self.out_stream.getvalue().strip()
        if not output:
            return []
        return [
            json.loads(line)
            for line in output.splitlines()
            if line.strip() and not line.startswith("Content-Length:")
        ]


def _run_mcp(messages: list[dict], **kwargs) -> list[dict]:
    raw_in = "\n".join(json.dumps(m) for m in messages) + "\n"
    transport = _FakeTransport(raw_in)
    root = kwargs.pop("root_dir", Path(__file__).resolve().parent.parent)
    server = MCPServer(transport=transport, root_dir=root, **kwargs)
    server.run()
    return transport.get_output_messages()


class TestCuratedMCPSurface(unittest.TestCase):
    def test_cli_curated_readonly_flags(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["mcp", "--curated-readonly", "--backend", "python"])
        self.assertTrue(args.curated_readonly)

        with patch("sys.stdin", io.StringIO("")), patch("sys.stdout", io.StringIO()):
            rc = mcp_main(["--curated-readonly"])
            self.assertEqual(rc, 0)

    def test_tools_list_filtered_by_mode(self) -> None:
        msg = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}]
        full_tools = {t["name"] for t in _run_mcp(msg)[0]["result"]["tools"]}
        self.assertEqual(len(full_tools), 21)
        self.assertIn("check_readiness", full_tools)
        self.assertIn("check_answerable", full_tools)
        self.assertIn("model_load", MUTATING_TOOLS)

        ro_tools = {t["name"] for t in _run_mcp(msg, read_only=True)[0]["result"]["tools"]}
        self.assertTrue(ro_tools.isdisjoint(MUTATING_TOOLS))
        self.assertIn("query", ro_tools)
        self.assertNotIn("model_load", ro_tools)

        curated_tools = {t["name"] for t in _run_mcp(msg, curated_readonly=True)[0]["result"]["tools"]}
        self.assertEqual(curated_tools, set(CURATED_READONLY_TOOLS))

    def test_curated_readonly_blocks_mutations_and_unlisted_tools(self) -> None:
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "engine_info", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "session_open", "arguments": {"session_id": "new_s"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "export", "arguments": {"session_id": "default", "format": "json"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "model_load", "arguments": {"session_id": "default", "path": "examples/drones.dialog"}}},
        ]
        resps = _run_mcp(
            msgs,
            curated_readonly=True,
            preload_model_path=Path("examples/tutorial.dialog"),
            backend="python",
        )
        info = json.loads(resps[0]["result"]["content"][0]["text"])
        self.assertTrue(info["curated_readonly"])
        self.assertTrue(info["read_only"])
        for idx in (1, 2, 3):
            self.assertEqual(resps[idx]["error"]["code"], -32001)
            self.assertIn("curated read-only", resps[idx]["error"]["message"])

        ro_msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "session_open", "arguments": {"session_id": "ro_s"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "model_load", "arguments": {"session_id": "ro_s", "path": "examples/drones.dialog"}}},
        ]
        ro_resps = _run_mcp(ro_msgs, read_only=True)
        self.assertNotIn("error", ro_resps[0])
        self.assertEqual(ro_resps[1]["error"]["code"], -32001)

    def test_check_readiness_gates(self) -> None:
        # 1. Missing session and empty session
        msgs_empty = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "check_readiness", "arguments": {"session_id": "missing"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "session_open", "arguments": {"session_id": "empty_s"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "check_readiness", "arguments": {"session_id": "empty_s"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "assert_triple", "arguments": {"session_id": "empty_s", "subject": "a", "predicate": "disjoint_with", "object": "b"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "assert_triple", "arguments": {"session_id": "empty_s", "subject": "x", "predicate": "instance_of", "object": "a"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "assert_triple", "arguments": {"session_id": "empty_s", "subject": "x", "predicate": "instance_of", "object": "b"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "check_readiness", "arguments": {"session_id": "empty_s"}}},
        ]
        resps = _run_mcp(msgs_empty, backend="python")
        self.assertFalse(resps[0]["result"]["ready"])
        self.assertIn("not open", resps[0]["result"]["reasons"][0])
        self.assertFalse(resps[2]["result"]["ready"])
        self.assertIn("0 assertions", resps[2]["result"]["reasons"][0])
        self.assertFalse(resps[6]["result"]["ready"])
        self.assertGreater(resps[6]["result"]["violation_count"], 0)

        # 2. Preloaded valid model in curated read-only mode
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            clean_model = root / "clean.dialog"
            clean_model.write_text(
                "dialog urn:test:clean\n"
                "assert drone subclass_of vehicle\n"
                "assert sky_scout instance_of drone\n",
                encoding="utf-8",
            )
            msgs_ok = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "check_readiness", "arguments": {}}},
            ]
            ok_resps = _run_mcp(
                msgs_ok,
                root_dir=root,
                curated_readonly=True,
                preload_model_path=Path("clean.dialog"),
                backend="python",
            )
            self.assertTrue(ok_resps[0]["result"]["ready"])
            self.assertEqual(ok_resps[0]["result"]["violation_count"], 0)
            self.assertEqual(ok_resps[0]["result"]["assertion_count"], 2)

    def test_check_answerable_hit_and_refuse(self) -> None:
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "check_answerable", "arguments": {"query": "query ancestors of delivery_drone"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_answerable", "arguments": {"terms": ["delivry_drone"], "predicates": ["subclass_of"]}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "check_answerable", "arguments": {"query": "submarine_fleet", "predicates": ["torpedo_range"]}}},
        ]
        resps = _run_mcp(
            msgs,
            curated_readonly=True,
            preload_model_path=Path("examples/tutorial.dialog"),
            backend="python",
        )
        self.assertEqual(resps[0]["result"]["status"], "ANSWERABLE")
        self.assertIn("delivery_drone", resps[0]["result"]["matched_entities"])

        self.assertEqual(resps[1]["result"]["status"], "UNANSWERABLE_REFUSE")
        self.assertIn("delivry_drone", resps[1]["result"]["missing_terms"])
        self.assertIn("delivery_drone", resps[1]["result"]["suggestions"]["delivry_drone"])

        self.assertEqual(resps[2]["result"]["status"], "UNANSWERABLE_REFUSE")
        self.assertIn("torpedo_range", resps[2]["result"]["missing_terms"])

    def test_mcp_model_load_preserves_curated_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v1 = root / "v1.dialog"
            v1.write_text(
                "dialog urn:test:curation\n"
                "entity svc_api [owner=\"platform\", certified=true, count=1]\n"
                "assert svc_api instance_of service\n",
                encoding="utf-8",
            )
            v2 = root / "v2.dialog"
            v2.write_text(
                "dialog urn:test:curation\n"
                "entity svc_api [owner=\"\", count=2]\n"
                "assert svc_api instance_of service\n"
                "assert svc_worker instance_of service\n",
                encoding="utf-8",
            )
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "session_open", "arguments": {"session_id": "s_cur", "model_path": "v1.dialog"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "model_load", "arguments": {"session_id": "s_cur", "path": "v2.dialog"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "export", "arguments": {"session_id": "s_cur", "format": "json"}}},
            ]
            resps = _run_mcp(msgs, root_dir=root, backend="python")
            self.assertGreaterEqual(resps[1]["result"]["merge_report"]["curated_fields_preserved"], 2)
            exported = json.loads(resps[2]["result"]["content"][0]["text"])
            svc = next(e for e in exported["entities"] if e["id"] == "svc_api")
            self.assertEqual(svc["attributes"]["owner"], "platform")
            self.assertEqual(str(svc["attributes"]["certified"]).lower(), "true")
            self.assertEqual(svc["attributes"]["count"], 2)


if __name__ == "__main__":
    unittest.main()
