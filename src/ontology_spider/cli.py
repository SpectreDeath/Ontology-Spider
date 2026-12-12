"""CLI interface for running, validating, exporting, eliciting, and REPL traversal."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ontology_spider.api import export_model, load_model
from ontology_spider.dialog import DialogQuery, ParseError, parse_dialog
from ontology_spider.dialog_runner import DialogSession
from ontology_spider.elicitation import ElicitationManager, ElicitationState
from ontology_spider.model import OntologyModel
from ontology_spider.tabular import TabularModelSource
from ontology_spider.traversal import TraversalDialogueManager
from ontology_spider.validation import OntologyValidator, validate_model_hook


def run_batch(file_path: str) -> int:
    """Execute a dialog script in batch mode."""
    path = Path(file_path)
    if not path.is_file():
        print(f"Error: Dialog file not found: {path}", file=sys.stderr)
        return 1

    session = DialogSession(base_dir=path.parent)
    try:
        results = session.run_file(path)
        for res in results:
            print(res.summary_text)
            if res.statement_type == "query":
                for ans in res.answers:
                    print(f"  -> {ans.value}")
        return 0
    except ParseError as err:
        print(f"Parse error in {path}: {err}", file=sys.stderr)
        return 2
    except Exception as err:
        print(f"Runtime error: {err}", file=sys.stderr)
        return 3


def run_validate(file_path: str) -> int:
    """Validate ontology constraints and assumptions."""
    path = Path(file_path)
    if not path.is_file():
        print(f"Error: Ontology file not found: {path}", file=sys.stderr)
        return 1

    try:
        model = load_model(path)
        validator = OntologyValidator()
        violations = validator.validate(model)
        if not violations:
            print(f"Validation passed: 0 violations found in {path.name}.")
            return 0
        print(f"Validation failed with {len(violations)} violation(s):")
        for v in violations:
            print(f"  {v.summary()}")
        return 1
    except Exception as err:
        print(f"Error during validation: {err}", file=sys.stderr)
        return 3


def run_export(
    file_path: str, format: str = "json", output_path: str | None = None
) -> int:
    """Export an ontology to JSON, .dialog, DOT, or HTML."""
    path = Path(file_path)
    if not path.is_file():
        print(f"Error: Ontology file not found: {path}", file=sys.stderr)
        return 1

    try:
        model = load_model(path)
        content = export_model(model, format=format)
        if output_path:
            out = Path(output_path)
            out.write_text(content, encoding="utf-8")
            print(f"Exported {model.uri} to {out} ({format}).")
        else:
            print(content)
        return 0
    except Exception as err:
        print(f"Error during export: {err}", file=sys.stderr)
        return 3


def run_elicit(output_path: str | None = None) -> int:
    """Launch a 4-stage guided elicitation session."""
    print("Ontology-Spider Guided Elicitation Session")
    print("Follow prompts to author an ontology. Type 'exit' to quit.")
    print("-" * 50)
    manager = ElicitationManager(validation_hook=validate_model_hook)
    prompt = manager.start()
    print(prompt)

    while manager.stage != ElicitationState.COMPLETED:
        try:
            line = input("elicit> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nElicitation session interrupted.")
            break

        if not line:
            continue
        if line.lower() in ("exit", "quit", ":q"):
            print("Elicitation aborted.")
            return 0

        response = manager.handle_input(line)
        print(response)

    if output_path:
        out = Path(output_path)
        dialog_text = export_model(manager.model, format="dialog")
        out.write_text(dialog_text, encoding="utf-8")
        print(f"Saved elicited ontology to {out}.")

    return 0


def run_repl(file_path: str | None = None) -> int:
    """Launch interactive Dialog REPL with conversational frame stack."""
    print("Ontology-Spider Conversational Traversal REPL")
    print(
        "Commands: 'where am I', 'focus <entity>', 'constrain <key>=<val>', "
        "'validate', 'export <fmt>', 'exit'."
    )
    print("-" * 50)

    model = None
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            print(f"Error: Ontology file not found: {p}", file=sys.stderr)
            return 1
        model = load_model(p)
        print(f"Loaded ontology from {p.name} ({len(model.assertions)} assertions).")

    traversal = TraversalDialogueManager(
        model=model or OntologyModel(uri="urn:dialog:repl")
    )

    while True:
        try:
            line = input("dialog> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting REPL.")
            break

        if not line:
            continue
        if line.lower() in ("exit", "quit", ":q"):
            print("Goodbye.")
            break

        if line.lower() in ("where am i", "where am i?"):
            print(traversal.where_am_i())
            continue

        if line.lower().startswith("focus "):
            ent_id = line[6:].strip()
            print(traversal.set_focus(ent_id))
            continue

        if line.lower().startswith("constrain "):
            c_part = line[10:].strip()
            if "=" in c_part:
                k, v = c_part.split("=", 1)
                print(traversal.change_constraint(k.strip(), v.strip()))
            else:
                print("Usage: constrain <key>=<value>")
            continue

        if line.lower() == "validate":
            validator = OntologyValidator()
            violations = validator.validate(traversal.model)
            if not violations:
                print("Validation passed: 0 violations.")
            else:
                for viol in violations:
                    print(f"  {viol.summary()}")
            continue

        if line.lower().startswith("export "):
            fmt = line[7:].strip()
            try:
                print(export_model(traversal.model, format=fmt))
            except Exception as err:
                print(f"Export error: {err}", file=sys.stderr)
            continue

        if line.lower() == "explain":
            print(traversal.explain())
            continue

        try:
            doc = parse_dialog(f"dialog {traversal.model.uri}\n{line}")
            for stmt in doc.statements:
                if isinstance(stmt, DialogQuery):
                    res = traversal.query(line)
                else:
                    res = traversal.session.execute_statement(stmt)
                print(res.summary_text)
                if res.statement_type == "query":
                    for ans in res.answers:
                        print(f"  -> {ans.value}")
        except ParseError as err:
            print(f"Parse error: {err}", file=sys.stderr)
        except Exception as err:
            print(f"Error: {err}", file=sys.stderr)

    return 0


def run_bootstrap(
    input_path: str,
    *,
    format: str = "dialog",
    output_path: str | None = None,
    uri: str = "urn:ontology:tabular",
    include_rows: bool = False,
    min_containment: float = 0.85,
) -> int:
    """Bootstrap an ontology model from CSV/JSONL/JSON tabular sources."""
    path = Path(input_path)
    if not path.exists():
        print(f"Error: Tabular source not found: {path}", file=sys.stderr)
        return 1

    try:
        source = TabularModelSource(
            path,
            uri=uri,
            include_rows=include_rows,
            min_containment=min_containment,
        )
        model = source.load()
        content = export_model(model, format=format)
        if output_path:
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(content, encoding="utf-8")
            fk_count = len(source.last_report.get("confirmed_fks", []))
            print(
                f"Bootstrapped {model.uri} to {out} ({format}; "
                f"{len(model.entities)} entities, {len(model.assertions)} assertions, {fk_count} semantic FKs)."
            )
        else:
            print(content)
        return 0
    except Exception as err:
        print(f"Error during bootstrap: {err}", file=sys.stderr)
        return 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dialog",
        description="Ontology-Spider conversational ontological engine CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run command
    run_parser = subparsers.add_parser("run", help="Run a .dialog script in batch mode")
    run_parser.add_argument("file", help="Path to .dialog file")

    # repl command
    repl_parser = subparsers.add_parser(
        "repl", help="Start interactive dialog REPL session"
    )
    repl_parser.add_argument(
        "-f", "--file", help="Optional path to preload an ontology into REPL"
    )

    # validate command
    val_parser = subparsers.add_parser(
        "validate", help="Validate an ontology against integrity rules"
    )
    val_parser.add_argument("file", help="Path to ontology file (.dialog or .json)")

    # export command
    exp_parser = subparsers.add_parser(
        "export", help="Export an ontology to json, dialog, dot, or html"
    )
    exp_parser.add_argument("file", help="Path to ontology file (.dialog or .json)")
    exp_parser.add_argument(
        "--format",
        default="json",
        choices=["json", "dialog", "dot", "html"],
        help="Export format",
    )
    exp_parser.add_argument("-o", "--output", help="Optional output file path")

    # elicit command
    elicit_parser = subparsers.add_parser(
        "elicit", help="Start 4-stage guided elicitation session"
    )
    elicit_parser.add_argument(
        "-o", "--output", help="Optional path to save elicited .dialog file"
    )

    # mcp command
    mcp_parser = subparsers.add_parser(
        "mcp", help="Run stdio JSON-RPC 2.0 MCP server"
    )
    mcp_parser.add_argument("--model", help="Optional path to preload an ontology into default session")
    mcp_parser.add_argument(
        "--backend",
        choices=["prolog", "python", "auto"],
        default="auto",
        help="Reasoner backend selection",
    )
    mcp_parser.add_argument("--read-only", action="store_true", help="Disallow mutating sessions or models")
    mcp_parser.add_argument(
        "--curated-readonly",
        action="store_true",
        help="Expose only the curated read-only semantic tool surface (implies --read-only)",
    )
    mcp_parser.add_argument("--root", default=str(Path.cwd()), help="Root filesystem sandbox path")
    mcp_parser.add_argument("--max-sessions", type=int, default=32, help="Maximum concurrent active sessions (default: 32)")
    mcp_parser.add_argument("--max-assertions", type=int, default=50_000, help="Maximum assertions allowed per session (default: 50000)")
    mcp_parser.add_argument("--timeout", type=float, default=10.0, help="Per-query timeout limit in seconds (default: 10)")
    mcp_parser.add_argument("--max-inferences", type=int, default=1_000_000, help="Maximum inferences allowed per query (default: 1000000)")

    # bootstrap command
    boot_parser = subparsers.add_parser(
        "bootstrap",
        help="Bootstrap an ontology model from CSV, JSONL, or JSON tabular datasets",
    )
    boot_parser.add_argument("path", help="Path to CSV/JSONL/JSON file or directory of tabular files")
    boot_parser.add_argument(
        "--format",
        default="dialog",
        choices=["dialog", "json", "dot", "html"],
        help="Output export format (default: dialog)",
    )
    boot_parser.add_argument("-o", "--output", help="Optional output file path")
    boot_parser.add_argument("--uri", default="urn:ontology:tabular", help="Target ontology URI")
    boot_parser.add_argument("--include-rows", action="store_true", help="Include row instances alongside table/column schema")
    boot_parser.add_argument(
        "--min-containment",
        type=float,
        default=0.85,
        help="Minimum value containment threshold for semantic FK discovery (default: 0.85)",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        return run_batch(args.file)
    elif args.command == "validate":
        return run_validate(args.file)
    elif args.command == "export":
        return run_export(args.file, format=args.format, output_path=args.output)
    elif args.command == "elicit":
        return run_elicit(output_path=args.output)
    elif args.command == "repl":
        return run_repl(file_path=args.file)
    elif args.command == "mcp":
        from ontology_spider.mcp.server import MCPServer
        from ontology_spider.mcp.transport import StdioTransport
        server = MCPServer(
            transport=StdioTransport(),
            read_only=args.read_only,
            curated_readonly=args.curated_readonly,
            root_dir=Path(args.root),
            max_sessions=args.max_sessions,
            max_assertions_per_session=args.max_assertions,
            timeout_seconds=args.timeout,
            max_inferences=args.max_inferences,
            backend=None if args.backend == "auto" else args.backend,
            preload_model_path=Path(args.model) if args.model else None,
        )
        server.run()
        return 0
    elif args.command == "bootstrap":
        return run_bootstrap(
            args.path,
            format=args.format,
            output_path=args.output,
            uri=args.uri,
            include_rows=args.include_rows,
            min_containment=args.min_containment,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
