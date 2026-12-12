# CLI Reference

`Ontology-Spider` includes a zero-dependency command line interface built using Python's standard library `argparse`.

Execute commands via:
```bash
python -m ontology_spider <subcommand> [flags]
# Or using the console script entrypoint:
dialog <subcommand> [flags]
```

---

## 1. `run` — Batch Dialog Execution

Executes a `.dialog` script from start to finish and prints query results, asserted facts, and turn summaries to stdout.

```bash
python -m ontology_spider run <file>
```

### Arguments
- `file` (positional, required): Path to the `.dialog` script to execute.

### Example
```bash
python -m ontology_spider run examples/tutorial.dialog
```

---

## 2. `repl` — Interactive Exploration

Starts an interactive terminal REPL with multi-turn conversational traversal frames, focal tracking, and constraint push/pop operations.

```bash
python -m ontology_spider repl [--file <path>]
```

### Options
- `--file`, `-f`: Optional path to an initial `.dialog` or `.json` model to preload into the REPL session.

### Commands inside REPL
- `where am I` (or `where am i?`): Display the current traversal frame, focal entity, and active constraints.
- `focus <Entity>`: Move traversal focus to the designated entity.
- `constrain <key>=<val>`: Push or update an attribute constraint onto the current frame.
- `explain`: Print the full provenance and proof trace for the previous query.
- `validate`: Validate the active model and report any integrity violations.
- `export <fmt>`: Export the current model to `json`, `dialog`, `dot`, or `html`.
- `quit` / `exit` / `:q`: Exit the REPL session.
- Any valid `.dialog` statement: `assert ...`, `query ...`, etc.

---

## 3. `validate` — Integrity & Constraint Checker

Runs structural and semantic validation over an ontology model and exits with code `0` on clean models or `1` if violations are found.

```bash
python -m ontology_spider validate <file>
```

### Arguments
- `file` (positional, required): Path to the `.dialog` or `.json` model to validate.

### Checks Performed
- **Cycle Detection**: Verifies that acyclic relations (e.g. `subclass_of`, `part_of`) contain no directed cycles.
- **Disjointness**: Ensures entities do not inherit from mutually disjoint classes.
- **Domain & Range**: Checks that relation subjects and objects satisfy declared class constraints.
- **Orphan Instances**: Reports instances that have no declared `instance_of` classification.

---

## 4. `export` — Model Serialization

Converts an ontology model from `.dialog` or `.json` into target formats.

```bash
python -m ontology_spider export <file> [--format <fmt>] [--output <path>]
```

### Options
- `file` (positional, required): Path to the source model.
- `--format`: Target output format. Choices: `json`, `dialog`, `dot`, `html`. (Default: `json`).
- `--output`, `-o`: Optional destination file path. If omitted, output is printed to stdout.

### Example
```bash
python -m ontology_spider export examples/tutorial.dialog --format html --output tutorial_graph.html
```

---

## 5. `elicit` — Schema Elicitation Wizard

Launches an interactive, mixed-initiative dialogue wizard guiding users through schema definition (classes, hierarchies, relations, entity attributes) with validation and export.

```bash
python -m ontology_spider elicit [--output <path>]
```

### Options
- `--output`, `-o`: Optional path where the finalized `.dialog` model will be saved upon completion.

---

## 6. `mcp` — Model Context Protocol Stdio Server

Runs a Model Context Protocol (MCP) server over standard I/O (JSON-RPC 2.0 with NDJSON transport) allowing AI assistants to query, traverse, and author ontology models.

```bash
python -m ontology_spider mcp [flags]
```

### Options
- `--model <path>`: Optional path to an ontology model to preload into the `default` session on startup.
- `--backend {auto,prolog,python}`: Reasoner backend selection. (Default: `auto`, which selects Prolog if `swipl` is available, falling back to pure-Python BFS).
- `--read-only`: Disallows all 10 mutating tools (`model_load`, `assert_triple`, `declare_entity`, `retract`, `retract_turn`, `run_dialog`, `focus`, `constrain`, `session_save`, `session_restore`). Default is `False` (in-memory session mutation allowed).
- `--curated-readonly`: Exposes only the compact curated read-only semantic tool surface (`check_readiness`, `check_answerable`, `query`, `explain`, `validate`, `where_am_i`, `engine_info`, `session_list`), rejecting all other tools with `-32001` (implies `--read-only`).
- `--root <path>`: Root filesystem sandbox directory. Confines all file loads and exports within this path. (Default: current working directory).
- `--timeout <seconds>`: Per-query execution timeout in seconds. (Default: `10.0`).
- `--max-inferences <count>`: Maximum inference steps permitted per query before raising an error. (Default: `1000000`).
- `--max-sessions <count>`: Maximum concurrent active in-memory sessions allowed. (Default: `32`).
- `--max-assertions <count>`: Maximum assertions allowed per session. (Default: `50000`).

### Example
```bash
python -m ontology_spider mcp --root . --model examples/tutorial.dialog --timeout 5.0 --max-inferences 50000
```

---

## 7. `bootstrap` — Tabular Ontology Bootstrap

Profiles CSV, JSONL/NDJSON, or JSON tabular datasets, discovers value-confirmed `semantic_fk_to` foreign-key relationships (with dense-integer coincidence guards and `fanout_risk` detection), and exports the resulting `OntologyModel`.

```bash
python -m ontology_spider bootstrap <path> [--format <fmt>] [--output <path>] [--uri <uri>] [--include-rows] [--min-containment <float>]
```

### Options
- `path` (positional, required): Path to a `.csv`, `.jsonl`/`.ndjson`, `.json` file, or a directory containing tabular files.
- `--format`: Output export format. Choices: `dialog`, `json`, `dot`, `html`. (Default: `dialog`).
- `--output`, `-o`: Optional destination file path. If omitted, serialized output is printed to stdout.
- `--uri`: Target ontology URI. (Default: `urn:ontology:tabular`).
- `--include-rows`: Also emit individual row instances (`row_<table>_<idx>`) alongside table and column schema entities.
- `--min-containment`: Minimum value-containment threshold (`0.0`–`1.0`) for semantic FK discovery. (Default: `0.85`).

### Example
```bash
python -m ontology_spider bootstrap data/ --format dialog --output schema.dialog
```
