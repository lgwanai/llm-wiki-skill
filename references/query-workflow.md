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
| Agent | default | indexed local lookup, plus host synthesis when needed | Verified excerpts or a synthesized answer with citations |
| Single pass | `wiki query-once` | Indexed retrieval and one Codex turn | Verified, cited source excerpts |
| LLM | `--mode llm` | model/API dependent | Configured-model synthesis |

Run `wiki query-once` from a Wiki project and submit questions one per line after
`Wiki ready.` appears. This keeps a local Codex session ready and reuses the Codex
CLI's existing login. A positional question includes starting that connection.
Use `--json` for measured retrieval, model, verification, and total times.

The default conversation entry and single-pass CLI first rank original source locators using the native index
prepared by `search.py --index-candidates`. It uses hybrid retrieval when the
index cannot establish query coverage. A unique table, workbook, or matrix
can supply a direct answer when the request names the record and fields and
the original heading, row, and column bind each field to one value. Ambiguous
fields, inferred values, and prose comparisons go through evidence selection.
The same rules apply to any source subject or document title.
Some source layouts carry the entire answer in their original structure. For a
workbook overview, the requested sheet family must match the declared number
of worksheets. In ordinary Agent chat a multi-sheet overview uses a bounded
sample of rows across each requested sheet. It preserves the sheet labels
and asks the host to summarize the rules and differences. Record IDs and names, along with single-cell
declarations omitted during synthesis, are checked against their original row
and added with a source link before the verified reply is issued. Extract-only
clients can display record descriptions and representative rows with the
sheet metadata. For a numbered-record comparison about deliverables and evidence,
each record must have the same documented evidence field in a common section.
These answers cite the verified original, and competing source values fall
through to evidence selection.
For compound comparisons without explicit route obligations, ordinary
Agent chat can draft a contrast using the same packet of selected passages.
For these drafts and multi-sheet summaries, every line must cite a numbered
source and retain a literal phrase from each source it cites. The verifier
also checks source revisions, claim support and coverage of the requested
parts. Literal overlap alone cannot establish semantic correctness.

The application checks each selected excerpt against its source and revision
before rendering the answer and links. It preserves the source language. In conversation,
quotations from the same source share a link in their parent item. The CLI marks the
finished Markdown with `-----BEGIN VERIFIED WIKI ANSWER-----` and `Verification: pass`.
The Agent copies the marked body as the final reply. Expand retrieval
with `--hybrid-retrieval` when the verifier reports insufficient indexed evidence.
The verifier accepts selected IDs via `--select E1 E2` or standard input.

Running `wiki query` without a question starts an interactive Wiki client in the
project. Each independent question goes straight to the local Agent retrieval
pipeline. A uniquely supported answer can be verified and delivered locally.
When the evidence needs interpretation, a text-only Codex session on the standard
service tier selects excerpts or drafts cited claims. The client submits the
selection or draft to the same verifier used in desktop chat. A correction
reuses the original evidence. The client checks the project, session signature,
status and complete Markdown before displaying the answer and source links.
Follow-ups that need previous context and failed handoffs use the ordinary
Agent workflow.
Desktop chat receives the full Markdown as an assistant message through its
usual Agent workflow. In `benchmark_wiki_dialogue.py`, the default measures that
message. The separate `--direct-client` run measures the Wiki client's output
and records reader calls and verification timing. Use `--cold` to omit the
connection check. Session startup is recorded separately from question latency.

Use `wiki query --agent-stream` to send each question to the normal Agent
while displaying its verified Markdown in an interactive terminal. The client
checks the command exit status, project, per-session signature, timestamp and
verification frame before flushing the full answer and links once. The host
then acknowledges delivery. If the receipt is missing, an ordinary final
message is used, with a fresh ordinary turn if only an acknowledgement arrived.
This mode leaves desktop chat unchanged. In `benchmark_wiki_dialogue.py`,
`--agent-stream` measures the flush separately from the end of the host turn.

For a question with several evidence requirements, the packet retains an original
excerpt for each supported requirement before filling its remaining slots. The
verifier can request only the missing excerpts and list the selected IDs to retain.
Both submissions use the original packet and verify the same source revisions.
When a focused search finds an original for a separate subquestion, that source
keeps a place in the bounded result. For the dialogue synthesis route, a
retrieved source for a separate subquestion also needs a cited factual line in
the draft. If coverage is missing, the verifier reports the part and the
original-source markers to check. A source list alone does not cover a part.
Focused retrieval can match nearby terms within one source block. Technical
manual excerpts keep the surrounding option or declared API name with their
continuation paragraphs. The answer can include a uniquely documented entry
point from the same original API reference. Explicit output-language
instructions stay separate from the lookup. For Chinese delivery, uniquely
supported limits and return symbols can be rendered with checked scope and an
original-source link. When the scope cannot be rendered reliably, the answer
keeps the qualifying original quotation.
For a dependent lookup the index can follow up to three explicit references
across four original pages. The reader sees the original sentences for each
step. When an answer depends on this path, the verifier checks each required
sentence and source revision. An endpoint alone leaves the other steps open
for correction. A field or option that independently resolves all goals still
uses the direct verification path.
For explicit requests for several fields of one subject, the local index can
look up each missing field separately. The strongest supporting sources are retained
before building the answer packet. An explicitly documented sequence and its exit
conditions can be quoted directly when the source provides a unique ordered result.
Use the standard query workflow for synthesized prose, applicability at a date,
calculated answers, or code dispatch evidence.

In Codex, a project `UserPromptSubmit` hook can run
`scripts/codex_query_context.py <wiki-project-root>` before the first model request.
Review the hook in Codex to enable it. It supplies only complete, verified answers
from the current source revision for requests that explicitly mention the Wiki
or knowledge base. Project changes, a missing index, and queries
that require synthesis use the normal Agent workflow. Both routes run to completion.

Keep evaluation questions, expected answers, and judge outputs in a separate
workspace outside the Wiki's source and page directories. Build and refresh
indexes from the published source documents. Evaluate the ordinary query entry
with the separately stored questions after indexing.

The skill's `--require-wiki --mode agent` entry checks the Wiki path and measures
retrieval. A caller can request a deadline with `--timeout SECONDS`. Exit code 124
reports that explicit deadline.
For uniquely named sources, the Agent command checks the named source before a
whole-Wiki lookup. A unique field value or a complete numbered level list can
be quoted directly with a verified source link. Ambiguous or incomplete matches
return to normal retrieval.
The optional local SQLite FTS5 cache, prepared with `search.py --index-candidates`,
shortlists English terms and Chinese bigrams and stores normalized raw evidence.
It also indexes addressable source blocks. A confirmed block match keeps its
original offsets and record digest, with table headers retained as context.
New Wikis initialize this index on setup. Running `search.py --index-candidates`
upgrades existing indexes in place after the replacement has been built.
Publishing updates an existing cache by changed page and source. Query-time
revision checks cover manual edits. If the cache is unavailable, the command uses
ripgrep or scans the Markdown directly. Claims, metadata, original source locators,
visual evidence, graph relationships and structured ledgers supplement the text matches.
The first pass estimates topic coverage. Follow-up searches can use source links
and identities introduced in relevant passages, including when a query depends on
several facts. The final ranking retains initial evidence alongside new candidates.
Agent context keeps matched passages and table rows with their headers and locators.
Explicitly exhaustive, aggregate, temporal, and legal-article requests retain their
structured context. Optional vector and model reranking remain available to
noninteractive retrieval.
The host runs synthesis after that local command returns. Its response time is independent.
On macOS and Linux, the standard Agent entry reuses a private local worker for the same
project and configuration. It retains indexes in memory, checks page and source revisions
on every request, and exits after two idle minutes. Hosts without local socket support
and diagnostic queries use the one-shot entry with the same retrieval pipeline.
The BM25, claim, and metadata indexes reuse records for unchanged pages across queries
and discard records for deleted or renamed pages. Interactive claim scoring reuses
parsed fields by page revision. Graph retrieval and reranking share an adjacency
index tied to the current edges file revision.
The Agent verifier accepts one corrected draft after a warning and reports `retry_allowed`
on each result. A draft can use the numbered `[[cite-N]]` markers printed next to the
sources. Verification resolves them against the original retrieval and returns the
article titles and full Markdown links. For diagnostics, `--debug-search` shows local retrieval time and the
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
  For compound lookups, a source with a current, exact predicate and a witnessed
  entity role can occupy one of the existing candidate slots. Conditional paths
  remain available as original evidence for review.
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
- A local event index stores original sentences, rows, and list items with source offsets, predicate
  terms and entity roles. Queries resolve recorded aliases and join related events before selecting
  evidence. Build it with `python scripts/search.py --index-events`, or include it when refreshing
  the other search indexes with `--index-candidates`. A source revision change invalidates the event
  projection until it is rebuilt.
- Rebuilding the event index also records unambiguous references to other
  titles, their original spellings and offsets, local predicate phrases and
  conditions. Direction describes the observed wording. A mention without
  an explicit subject only helps discovery. Negated references do not start
  positive chains. A missing or older projection retains ordinary retrieval.
  The ranking pass reserves part of the existing join budget for uncovered
  relations and keeps source groups together within the requested limit.
  It compares complete routes and can keep complementary branches from a single
  source. A second pass uses only the events already read by the query. It
  can meet in the middle when both arms refer to the same original event.
  The joint score rewards coverage of different terms, with lower weight for
  terms common to many candidates. This pass keeps the requested result limit
  and protects existing cited routes. A `joint_chain` records the original
  sentences, offsets, event identifiers and shared entities for ranking.
  Traversing a link backwards does not establish the reverse predicate.
  Only the independently verified source excerpts can support an answer.
- Event rebuilds also materialize sparse links between original events in
  `path_arc` and two consecutive links in `path_pair`. Each pair meets at a
  single source sentence. Query-time lookup starts and ends at existing seed
  events. It may recover up to two intermediate events while respecting the
  current bundle filter and explicit year restrictions. Every path proposal
  and newly read event consumes part of the first join's existing row budget.
  Original directions and conditions remain on the source records. Traversal
  in either order serves retrieval only. Older indexes without these tables
  keep the previous retrieval behavior until the next local event rebuild.
- Enable local relation parsing with `python scripts/search.py --index-relations`.
  With an existing current parse, `python scripts/search.py --index-events`
  refreshes the derived tables. Each `bound_fact` preserves the attested
  subject, predicate, object, direction, conditions and offsets. A
  `fact_posting` lets either argument bind the other. The solver carries a
  witnessed name into the next lookup and tracks remaining query terms.
  Independent branches may converge on a shared name if their date scopes
  agree. Literal mentions can seed discovery or locate a terminal excerpt,
  without asserting a predicate. At most eight rows per step across four
  steps are debited from the existing second join. Final selection keeps
  the original limit and protects previously selected routes and unique
  terms. A missing fact projection leaves the baseline ranking available.
- The same rebuild also compiles a passage graph from locally parsed name
  mentions. It retains the exact offsets at both ends of each reference.
  A declared abbreviation can lead back to its defining passage. An adjacent
  sentence beginning with a pronoun may point to an earlier sentence with
  a single named topic in the same section. These are retrieval cues only.
  An answer still needs the original excerpts. The query tracks unmet terms
  across at most three links, with up to eight destinations per step.
  Two already retrieved seeds can form the beginning of a longer path.
  Each returned traversal edge and each fetched source event consumes one
  row from the second join, capped at 48 rows in total. The ranker checks
  connectivity within the existing results and preserves unique query
  phrases. A selected `witness_path` includes the intermediate pages.
  The scope filter applies before choosing destinations. Existing indexes
  without `witness_arc` keep the earlier search behavior.
- Run `python3 scripts/search.py --index-relations` in the target project
  with the skill's scripts path and local spaCy models installed to enable
  relation compilation. Existing installations can use `--index-events`
  once to refresh enabled parsers and rebuild the event graph. The first
  refresh after the syntax cache upgrade reparses the sources. Subsequent
  refreshes reuse unchanged parses when model and compiler versions match.
  The query process needs neither spaCy inference nor a vector service.
- The relation database stores sentence digests and dependency tokens in
  `syntax_unit`. The event index projects these into `semantic_frame` rows.
  Each row preserves direction, original argument and predicate offsets,
  any recognized scope clause, and the antecedent for a cross-sentence
  inference. Check the exact source text for both events before citing it.
  Roles and descriptive noun phrases can connect passages. A `heading`
  in a path binding identifies document context only. Never substitute it
  for the subject of a clause. Forecast terms can order the existing beam
  in unrestricted search and cannot satisfy an outstanding query term.
  Bundle-restricted searches ignore forecasts.
- When those frames are available, event rebuilds also create
  `relation_slot` and `participant`. The former groups equivalent predicates
  and records whether their two arguments were swapped for a known inverse.
  The latter keeps the event ID, character offsets, source spelling and role
  for sparse participant mentions. An untyped mention is a retrieval clue.
  Never equate the people in two passages solely on a shared name or word.
- Branch retrieval uses the original second join's ordered IDs. A document
  already represented by the seeds, first join or another proof route is
  ineligible for exchange. At most one third of the remaining distinct
  destinations, capped at 16, can be exchanged before reading source rows.
  The two sides must be in scope. Conflicting dates and negative evidence
  do not trigger replacement reads. The ranker tests complementary branches
  together and retains their roots. Each branch carries separate origin and
  target offsets. Treat the link as a hypothesis until the original sources
  support the answer. Older indexes continue through the ordinary joins.
- With a rebuilt semantic index, reached first-join sources can compete
  for the same branch slots. A SQL count over the original roots bounds
  the number of distinct destination IDs before loading source sentences.
  The final chain ranker reads only profiles of already eligible sources.
  It compares complementary linked sets of up to four sources, debiting
  the evidence lost when a tail result is displaced. Exact normalized
  arguments distinguish forward, backward and shared roles. Conflicting
  years or places cannot corroborate an occurrence. Different episodes
  can still involve the same actor. The optional `chain_selection` trace
  lists participating source, event and frame IDs for verification.
  A link is a search hypothesis. Cite the original passage for each claim.
- Semantic rebuilds record literal title references missing an argument
  binding in `relation_gap`. Offsets and spelling refer to the original
  sentence. The `episode_map` distinguishes these routes from aligned
  claims. An alignment requires the same directed triple, a matching year
  or place and no conflicting recorded context. It is a retrieval clue,
  not a guarantee of identity. Negative and conditional sentences do not
  establish these links.
- For these indexes, independent roots explore short paths within the
  existing pool. A missing phrase may start a separate arm. Two arms can
  be selected together without manufacturing a connection between them.
  Known phrase coverage and existing proofs are checked before eviction.
  The trace records each arm separately. Older indexes retain the original
  connected traversal until the next rebuild.
- With a current relation parse, rebuilding the event index also writes
  `fact_unit` and `fact_port`. Each unit retains its frame ID, ordered
  arguments, normalized predicate, scope, source event and any antecedent.
  `fact_units.original(db, unit_id)` resolves these to the original text,
  offsets and source digest. Entity aliases must resolve unambiguously.
  Conditional clauses remain available for inspection but cannot supply
  unconditional bindings. A bare mention can route a lookup only when
  there is a bound fact on the other side.
- The second join allocates a unique destination for a reverse fact lookup
  by removing an eligible tail destination before loading the new event.
  Inspect `fact_debits`, `fact_candidates`, `fact_join_budget` and
  `fact_join_reads` in the query trace. The final solver checks predicates
  already bound to each entity. Two endpoints can also bind opposite sides
  of the same intermediate fact. `fact_selected` records the displaced page,
  participating events, units and matched cues. Existing indexes without
  this projection continue to work.
- The optional `LLM_WIKI_FACT_REVIEW=1` setting uses one extra standard-tier
  Codex turn per eligible event lookup with more candidates than display
  slots. It sends the question, candidate titles, provisional ordered facts
  and excerpts to the authenticated Codex host for reordering. Enable this
  only for sources suitable for that host. The host can select IDs within
  the current candidate pool. Invalid proposals retain the local order.
  The ordinary answer and citation checks still run. This setting is off
  by default and can add latency and consume model quota.
- The optional `LLM_WIKI_EXPERIMENTAL_REFERENCE_EXCHANGE=1` experiment
  tries exchanges within the same result budget using a literal source
  reference and complementary query cues. The `completion` trace records
  the displaced and added sources. This experiment is off by default because
  the first-answer evaluation showed no net benefit.
- Education graph search recognizes typed `tests`, `depends_on`, `has_example`,
  `confuses_with`, `derived_from`, and `similar_question` paths.
- `python scripts/search.py --doctor` reports page, metadata, visual, graph, and optional embedding health.
- `python scripts/search.py --eval <cases.jsonl>` measures Recall@K and MRR from jsonl eval cases.
- `python scripts/benchmark.py <cases.jsonl> --method retrieval` additionally reports complete
  subgoal coverage, topic drift, retrieval hop depth, forbidden leakage, and P50/P95 latency. Every
  result embeds a manifest containing the dataset hash, Git revision, safe query configuration,
  scenario counts, method, and top-k so incompatible runs are not silently compared.
- Query streams use original evidence, event joins, compiled pages, visual evidence, concept links,
  and ledgers. Optional FlagEmbedding reranking applies only to non-interactive lookup mode.
- Add `--laya-review /path/to/local/checkpoint` to `--verify-agent-answer TASK` to inspect Laya's
  support, contradiction, and insufficient-evidence scores for cited claims. This requires the
  local `laya-mlx` runtime in the same Python environment. The scores are diagnostic, with the
  citation verifier retaining control of the result. [Pilot results](../.planning/LAYA-EVIDENCE-PILOT.md)
