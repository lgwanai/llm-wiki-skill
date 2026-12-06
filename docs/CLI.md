# CLI Reference

For task-oriented Chinese examples covering initialization, multimodal compilation,
temporal queries, visual retrieval, maintenance, OKF, and ledgers, see
[使用指南](USAGE.md).

## Core Commands

| Command | Description |
|---------|-------------|
| `wiki init` | Initialize .wiki/ structure |
| `wiki init --agent-name <host> [--agent-profile <label>]` | Register the current host in the Wiki's media capability configuration |
| `wiki config` | Show current configuration |
| `wiki config --init` | Create default wiki_config.yaml |
| `wiki config --check` | Validate configuration |
| `wiki status` | Wiki statistics |
| `wiki export <zip> [--module <dir>] [--page <id>] [--force]` | Package the compiled wiki or selected pages and attachments |
| `wiki import <zip> [--force]` | Merge a shared ZIP into the current wiki |
| `wiki compile <file-or-dir> --mode auto` | Publish structured statutes locally and hand other sources to the Agent (default) |
| `wiki compile <file-or-dir> --mode agent` | Request Agent-authored knowledge pages |
| `wiki compile <file-or-dir> --mode llm` | Compile via configured LLM provider |
| `wiki compile <dir> --depth 1` | Limit directory recursion depth |
| `wiki compile --text "content" --name "title"` | Compile inline text |
| `wiki compile <dir> --mode llm -j 4` | Parallel LLM compilation (4 workers) |
| `wiki query <question>` | Search + synthesize answer |
| `wiki query <q> --no-synthesis` | Local search results without answer synthesis |
| `wiki query <q> --file-back` | File the answer only if evidence checks pass |
| `wiki query <q> --debug-search` | Per-hop coverage, missing subgoals, sections, scores, and stop reason |
| `wiki query <q> --max-hops 3` | Evidence-driven subgoal decomposition and linked retrieval |
| `wiki query <q> --single-hop` | Disable multi-hop for diagnostics/benchmarks |
| `wiki query <q> --format table` | Output as comparison table |
| `wiki lint` | Health check |
| `wiki lint --auto-heal` | Health check + auto-fix |
| `wiki embed` | Generate page embeddings |
| `wiki embed --chunks` | Generate chunk embeddings |
| `wiki embed --force` | Force re-generate |
| `wiki bulk` | Bulk operations (stats, clean) |
| `wiki search doctor` | Retrieval index health diagnostics |
| `wiki search eval <file>` | Evaluate retrieval (Recall@K, MRR) |

## Check AI resources before compiling

Agent mode uses the current AI assistant's model connection. Confirm the
assistant is available before assigning it an Agent worklist. For standalone
`--mode llm`, have the model endpoint, model ID, and any required API key ready
before running compile. Put the key in an environment variable and reference
it from `wiki_config.yaml`. With Ollama, start the server and install the model
before compiling. Use `wiki config --check` to validate local configuration.

## Answer evidence verification

Run the query in the target Wiki project. Use the installed `wiki` command or
pass the absolute path to the skill's `scripts/query.py` to Python. The skill
passes `--require-wiki` so the script reports a missing Wiki directory in the
query call. An existing Wiki with no matches returns an empty search result.

In Agent mode, query prints a local verification command for the current
assistant. Submit the final draft through standard input from the same project.
On POSIX shells, the printed command includes a here-document for submitting
and verifying the draft in one call. File redirection also works from `cmd.exe`
and POSIX shells. Keep any draft file outside the Wiki.

```bash
python scripts/query.py --verify-agent-answer TASK.json < draft.md
```

LLM mode verifies the model's answer directly. Both paths check citations,
explicit permission and prohibition, and exact numerical values and units.
An unsupported or conflicting claim blocks `--file-back` even when
`query.verify_answers` is disabled. The verifier uses local rules and returns
the conflicting clause or values for review.

## Source versions and publication

A source ID is derived from the input path. Moving or renaming the source
creates a separate identity. Files that share a name in different directories
can be compiled independently. Prior versions retain their raw evidence and
compiled page copies under `.wiki/source/evidence/`.

Agent runs write drafts to the worklist's `metadata.staged_pages`.
For each contributing item, include this structure in the draft's frontmatter:

```yaml
source_citations:
  - artifact: "<source_citation from the todo item>"
    quote: "<verbatim excerpt from the item's text artifact>"
```

Use `compile_todo.py complete --output <concept-id>` with one flag per
concept. Run `compile_todo.py verify <todolist>` to publish the source.
Directory worklists verify one child source at a time and record its
manifest with `complete --child <child-todolist>`. LLM mode publishes
automatically after its staged compile succeeds.

Queries keep using the previous version until publication succeeds. If the
publishing process is interrupted, the next query or publication recovers the
previous version before proceeding. Retry by verifying the same completed
worklist or correcting its unfinished tasks. If a different run already
published a newer revision, start a new worklist.

New UTF-8 input snapshots and extracted text redact recognized credentials.
Binary inspection copies and converted originals are held in private OS
temporary storage. Rendered images still show their original pixels. Existing
unversioned evidence remains readable, and files already written by earlier
versions are unchanged.

## Native and reviewed document evidence

- Editable `.pptx` files use native shape connections, tables, and chart values
  when available. Mixed slides add rendered/OCR evidence at the same slide
  number. Set `LLM_WIKI_PPTX_OCR=1` to request an optical-only pass.
- PDF compilation reads native text and layout first. It renders pages with
  likely gaps and uses the configured OCR backend when its local runtime and
  weights can be verified. If local OCR is unavailable, returns insufficient
  text, or leaves visual relationships unresolved, the original pages go to
  an Agent worklist. This also applies when the caller requests `--mode llm`.
  Attach reviewed observations for those pages before completing the worklist.
  The legacy `--pdf-text-layer` flag remains accepted and follows the same checks.
- For an image or slide whose relationships need visual inspection, write
  reviewed observations under `## Page N` or `## Slide N` headings and attach
  them to the source's generated evidence manifest:

  ```bash
  python -m scripts.raw_evidence attach-visual MANIFEST NOTES.md --wiki-dir .wiki
  ```

  Observations are indexed separately from the unchanged extracted original.
  Reattach observations after reingesting the source. Only include relationships
  and values verified against the original image. See the
  [multimodal benchmark](../evals/media_workflows/README.md) for examples.

## Dream (Self-Looping Maintenance)

| Command | Description |
|---------|-------------|
| `wiki dream` | Run 4-phase auto-maintenance (background) |
| `wiki dream --foreground` | Run inline and print any pending Research task |

When Phase 4 selects research targets, the current Agent uses DeepResearch
(`deep-research-agent`) if installed. Without it, the Agent finds sources with
built-in Web Search and reads the original pages with Web Fetch. Either route
uses the host's existing connection and tools.

The worker records the task path and preferred Skill under `research_task`
in `.wiki/dream/status.json`. Resume a pending task from its Markdown report.
The Agent uses inspected sources to create separate draft pages. If retrieval
or page reading is unavailable on the selected route, the task stays pending.

## Doctor (Issue Diagnosis & Repair)

| Command | Description |
|---------|-------------|
| `wiki doctor "<feedback>"` | Report issue in natural language |
| `wiki doctor --check <page>` | Diagnostic check on page |
| `wiki doctor --recompile <source>` | Recompile source document |
| `wiki doctor --re-ocr <file>` | Re-OCR + recompile |
| `wiki doctor --list` | List outstanding issues |
| `wiki doctor --resolve <id>` | Mark issue resolved |

## OKF v0.1

| Command | Description |
|---------|-------------|
| `wiki okf validate <bundle>` | Validate an OKF directory or ZIP |
| `wiki okf import <bundle>` | Merge an OKF directory or ZIP |
| `wiki okf export <path>` | Export an OKF directory or a shareable `.zip` |
| `wiki okf migrate` | Migrate legacy metadata to OKF v0.1 |

## Benchmark

```bash
wiki benchmark <eval_file.jsonl>              # Run RAG evaluation
wiki benchmark <eval_file.jsonl> --method retrieval  # BEIR/MTEB retrieval metrics
wiki benchmark <eval_file.jsonl> --method ragas-lite  # RAGAS-style evaluation
wiki benchmark <eval_file.jsonl> --method both -k 5    # Both methods
```

Retrieval benchmarks report Hit/Recall/MRR/NDCG plus complete subgoal coverage,
topic drift (for cases with `strict_relevant_pages`), hop depth, forbidden leakage,
and P50/P95 latency. Set `"multi_hop": true`, `expected_groups`, and optionally
`strict_relevant_pages` on a JSONL case to exercise the evidence-driven path.

## Ledger

| Command | Description |
|---------|-------------|
| `wiki ledger list` | List all ledgers |
| `wiki ledger create <name>` | Create ledger table |
| `wiki ledger import <file>` | Import CSV/Excel |
| `wiki ledger show <id>` | Show schema + rows |
| `wiki ledger ask <table> <question>` | Natural language → SQL |
| `wiki ledger sql <query>` | Raw SQL (read-only) |
| `wiki ledger search <query>` | Full-text search across all tables |
| `wiki ledger export <id>` | Export to CSV |
| `wiki ledger insert <id> --data` | Insert rows |
| `wiki ledger delete <id>` | Delete ledger |

## OCR

```bash
ocr list                                      # List supported models
ocr list --check                              # Also probe local readiness
ocr use paddlevl                              # Persist global default
ocr config show                               # Show ~/.config/ocr/config.yaml
ocr config set ovis.options.model_path /models/ovis
ocr <file.pdf>                                # Use the default model
ocr <file.pdf> --backend mineru               # One-run override
ocr --batch ./pdfs/                           # Batch entire directory
```

`python -m ocr`, `python -m ocr.cli`, `llm-wiki-ocr`, and `wiki ocr` expose the same parser.

## Output Formats

```bash
wiki query "..." --format markdown   # Default: structured answer + citations
wiki query "..." --format table      # Comparison table
wiki query "..." --format timeline   # Event timeline
wiki query "..." --format slides     # Marp slide deck
wiki query "..." --format json       # Structured JSON export
```

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `LLM_WIKI_DIR` | Override wiki directory path |
| `LLM_WIKI_SEARCH_STREAMS` | Override retrieval streams |
| `EMBEDDING_MODE` | `local` or `api` |
| `DEEPSEEK_API_KEY` | DeepSeek API key |
| `OPENAI_API_KEY` | OpenAI API key |
| `OCR_CONFIG` | Override standalone OCR config path |
