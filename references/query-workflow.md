# Query Modes and Retrieval

Hybrid search combines compiled OKF knowledge (claims + metadata + page BM25F + structured
visual evidence + graph + complete DuckDB ledger) with lossless source evidence, then the current Agent synthesizes with
citations. No
configured model/API key is required by default. Visual records index summaries, entities,
axes/series, nodes/edges, lanes/handoffs, and Gantt tasks/dependencies. A visual match resolves
the exact persisted source image, includes its structured interpretation in synthesis context,
and exposes it through `visuals`, `images`, and `source_details[].images` in query results.

Use the [Agent query workflow](../SKILL.md#agent-query-workflow) for ordinary questions. The commands below cover optional modes, formats, and diagnostics. Run them in the target project and use absolute script paths for a separately installed skill.

```bash
python scripts/query.py "What is X?"
python scripts/query.py "What is X?" --debug-search
python scripts/query.py "A 如何通过 B 影响 C?" --max-hops 3
python scripts/query.py "What is X?" --single-hop  # 仅用于诊断/基准
python scripts/query.py "What is X?" --mode llm   # optional legacy path using configured model
python scripts/search.py --doctor
python scripts/search.py --eval .wiki/evals/retrieval.jsonl
python scripts/benchmark.py evals/rag_benchmark_smoke.jsonl --method both -k 5
# reports Hit/Recall/MRR/NDCG, complete recall, forbidden leakage, and P50/P95

# Search results without answer synthesis
python scripts/query.py "专家评审组" --no-synthesis

# Output formats
python scripts/query.py "compare" --format table
python scripts/query.py "history" --format timeline
python scripts/query.py "export" --format json

# File answer back as new wiki page
python scripts/query.py "Explain X" --file-back
```

| Mode | Flag | Time | Output |
|------|------|------|--------|
| Fast | `--no-synthesis` | Local search | Ranked list + snippets |
| Agent | default | local search + Agent | Synthesized answer + citations |
| LLM | `--mode llm` | model/API dependent | Configured-model synthesis |

The skill's `--require-wiki --mode agent` entry checks the Wiki path before retrieval
and stops the local query process after 20 seconds by default. Use `--timeout SECONDS`
to set a different local budget deliberately. Exit code 124 indicates a retrieval timeout.
The host runs synthesis after that local command returns. Its response time is independent.
On macOS and Linux, the standard Agent entry reuses a private local worker for the same
project and configuration. It retains indexes in memory, checks page and source revisions
on every request, and exits after two idle minutes. Hosts without local socket support
and diagnostic queries use the one-shot entry with the same retrieval pipeline and deadline.
Disk indexes keep the BM25 term data for unchanged pages when other pages are edited.
The Agent verifier accepts one corrected draft after a warning and reports `retry_allowed`
on each result. For diagnostics, `--debug-search` shows local retrieval time and the
subqueries attempted in each hop.

Retrieved Markdown sources use article titles as labels in all query modes and answer formats.
Chat links are relative to the active Wiki project. Links in filed answers and evidence images
are relative to the Markdown file that contains them. Structured results expose the same
project-relative citation destination as `source_details[].url`.

Chinese search via jieba segmentation. English via BM25 + Porter stemming.
Search index cached to disk (`.wiki/graph/.bm25_index.json`), auto-invalidated on page changes.

Default retrieval quality features:

- Compile materializes atomic `claims` from explicit model output, Key Facts,
  ordinary table rows, bold key/value fields, and bound footnotes. Claims preserve
  modality, conditions, exceptions, audience, jurisdiction, effective interval,
  source location, and source authority without replacing the canonical OKF page.
- Query planning produces structured intent, time, jurisdiction, audience, numeric
  constraints, requested relationship types, page/section locators, exact field types, output
  format, and required evidence slots.
- Raw evidence retrieval searches the complete source by page/slide/EPUB section and boosts
  requested locators plus email, URL, phone/fax, date, percentage, and money fields. Exact and
  structural lookups reserve a matching raw record before diversity pruning, so the system cannot
  abstain merely because compile-time concept selection omitted a fact.
- Claim-level retrieval runs before page expansion. It ranks scope matches and known
  authoritative sources while retaining mismatched and unknown evidence for comparison.
- Metadata search indexes OKF `title`, `description`, `tags`, `type`, and Concept ID.
- Page BM25F weights Concept ID, title, tags, description, key facts, headings, and body.
- Visual search indexes the multimodal `visuals` records independently of body prose and returns
  the matched chart/diagram plus its original persisted image for answer-time display.
- Candidate streams over-fetch before scope/status filters and use intent-aware weighted RRF.
- Ledger search runs in DuckDB across all declared fields and rows; graph/ledger/vector can run concurrently.
- Graph search anchors natural-language questions to compiled entities and relationships.
- Query planning prioritizes ledger/graph/page streams by intent.
- Current/as-of queries retrieve a wider candidate set, classify concepts as `active`, `scheduled`,
  `expired`, or `undated` at the requested instant, and rank rather than blindly filter them.
  The active rule answers the question; scheduled replacements remain available for an upcoming
  change notice, while explicit historical dates reconstruct the rule applicable on that date.
- Applicability uses only `effective_from` / `effective_until` and linked replacements. `timestamp`,
  `generated.at`, publication dates, lifecycle labels, and `stale_after` never substitute for an
  effective date; missing applicability is reported as unknown rather than guessed.
- Query rewriting adds only lightweight lexical variants by default.
- Cross-language rewriting is local and model-free: it mines bilingual OKF aliases/keywords and
  `.wiki/query_lexicon.yaml`, then applies a bounded operations/education fallback glossary.
- Multi-hop retrieval decomposes compound questions into answer subgoals, follows relevance-ranked
  and relation-typed concept links for up to three hops, checks structured scope evidence, normalizes
  scores across hops, runs up to three linked queries per additional hop, and stops when evidence
  is complete or no useful frontier remains. Agent tasks
  receive explicit missing-evidence warnings.
- Heading-bounded virtual sections contribute BM25 signals without splitting canonical OKF pages;
  coverage-aware top-k selection retains distinct comparison sides instead of redundant pages.
- Education graph search recognizes typed `tests`, `depends_on`, `has_example`,
  `confuses_with`, `derived_from`, and `similar_question` paths.
- `python scripts/search.py --doctor` reports page, metadata, visual, graph, and optional embedding health.
- `python scripts/search.py --eval <cases.jsonl>` measures Recall@K and MRR from jsonl eval cases.
- `python scripts/benchmark.py <cases.jsonl> --method retrieval` additionally reports complete
  subgoal coverage, topic drift, retrieval hop depth, forbidden leakage, and P50/P95 latency. Every
  result embeds a manifest containing the dataset hash, Git revision, safe query configuration,
  scenario counts, method, and top-k so incompatible runs are not silently compared.
- Embedded Zvec vector search and FlagEmbedding reranking are opt-in layers,
  not the default product path.
