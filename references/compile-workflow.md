# Source Compilation and OCR

Run these commands in the target Wiki project. When the skill lives elsewhere, use the absolute path to the skill script.

## Dependencies

### Confirm AI resources before starting

- **Default compilation** starts immediately in `--mode auto`. The current AI
  assistant processes ordinary sources through the Agent worklist. This workflow
  needs no standalone endpoint or key and skips the mode picker. Image-heavy
  sources need an Agent with image input and the configured OCR path.
- **Standalone LLM mode** uses the project's model service. When the user
  explicitly requests it, run with `--mode llm`. The command checks the model
  endpoint, model ID, and required credentials before ingesting any source.
  Configure credentials through an environment variable or secret store.
  An Ollama workflow needs a running service and the requested model installed.

### OCR extracts text; the Agent interprets visual semantics

Image-source compilation (`python scripts/compile_v2.py exam.png`) uses two complementary
tracks. OCR and multimodal inspection are not substitutes:

1. **Configured OCR (required text extractor)** — PaddleOCR-VL-1.6 is the default. Exam pages,
   worksheets, textbook screenshots, and image-backed Markdown
   pages use it for words, formulas, tables, captions, and crop references. Successful OCR
   remains authoritative text-extraction evidence, but it does not explain layout,
   direction, ownership, dependencies, axes, trends, or a time scale.

2. **Agent native multimodal inspection (required visual interpreter)** — inspect every
   information-bearing chart, flowchart, swimlane, Gantt chart, architecture/sequence
   diagram, timeline, map, matrix, and similar figure, even when OCR succeeds. Save both
   a prose explanation and a type-specific structured `visuals` record linked to the
   exact original image. See [Visual Evidence Compilation](visual-evidence.md).

3. **vision-skill (external fallback only)** — use it only for an individual image
   when OCR fails for text or native multimodal inspection remains insufficient. If
   `vision_skill.scripts_path` is set, the fallback command is:

   ```bash
   python <vision_skill.scripts_path>/vision_cli.py recognize \
     "<image>" --format markdown_note --wait
   ```

   Record the fallback reason. When `scripts_path` is empty, invoke the skill by name only.

The Python-side `image_analysis` vision API is **not** used in agent mode — it
is reserved for `--mode llm`, where no Agent is in the loop to invoke a skill.

## `/wiki-compile <source>` — Ingest Source

Use `--mode auto` in Agent hosts. It compiles structured Chinese statute
Markdown locally when it recognizes the title, heading hierarchy, and a
continuous article sequence starting at Article 1. This path generates
linked chapter pages from the source and verifies each article before publishing.
The command prints `published_revision` on completion and needs no model.
An unchanged statute with verified article evidence and published pages reuses its
current revision. Use `--mode agent` for AI-authored synthesis. Auto mode also
hands other inputs and changed statutes with existing model-authored pages to
the host Agent for synthesis.

```bash
python scripts/compile_v2.py source.md --mode auto
python scripts/compile_v2.py source.md --mode agent  # AI-authored knowledge pages
python scripts/compile_v2.py docs/                 # recursively compile supported files
python scripts/compile_v2.py docs/ --depth 1       # only direct files + one directory level
python scripts/compile_v2.py exam.png              # OCR text + Agent multimodal visual semantics
python scripts/compile_v2.py handbook.pdf          # native first; OCR or Agent review for gaps
python scripts/compile_v2.py handbook.doc           # legacy Word → PDF, or cached DOCX fast fallback
python scripts/compile_v2.py handbook.docx         # Word pages rendered through PDF, with page provenance
python scripts/compile_v2.py slides.pptx           # every slide rendered; never first-slide-only
python scripts/compile_v2.py textbook.epub          # spine-ordered Markdown + extracted image links
python scripts/compile_v2.py interview.m4a --mode auto
python scripts/compile_v2.py demonstration.mp4 --mode auto
python scripts/compile_v2.py source.md --force     # re-compile + detect contradictions
python scripts/compile_v2.py source.md --mode llm  # optional legacy path using configured model
```

### Code sources

Run `wiki compile path/to/repository` or `wiki compile path/to/module.py` from the
Wiki project. Agent and auto compilation group a project's source code in one
worklist and compile its documents as child worklists. Use `--type code` to
select code only or `--type doc` for ordinary document compilation. Code scans
honor the selected depth and skip hidden and common dependency or build directories.

The built-in Python analyzer indexes definitions and cross-module calls. It
follows ordinary `self` and `super()` dispatch, and tracks module-level named
instances with a source-visible constructor. Simple constructor keyword
bindings can use a class, `None`, or a local factory resolved through known
boolean branches and returns. It leaves runtime-dependent factories and other
unresolved calls open. Other supported languages get file-level documentation
and line evidence. The graph indexes resolved Python calls and relative
JavaScript/TypeScript imports. Directory verification links explicit file
references in Markdown documents to their compiled pages. Static analysis runs
locally without importing or executing the selected code. The host Agent writes
the pages in the compile worklist.

Run the same compile command after editing the source. The analyzer checks the
old and new dependency graph and plans only changed pages and affected callers.
The worklist publishes pages and source evidence together. A change that only
moves code can refresh the evidence while keeping knowledge pages intact.
`--dry-run` previews counts and `--force` includes all code pages.
Query code using the normal Agent workflow and cite the source links with
repository-relative paths and line ranges.

To recover relationships for an already published project, run this from the Wiki
workspace and pass the original source directory.

```bash
python /absolute/path/to/llm-wiki-skill/scripts/graph.py relink /path/to/original-project
```

### Audio and video sources

Register the actual host name during initialization. Save only input capabilities
already confirmed for that host and model/tool profile. The following example
assumes both inputs have been confirmed:

```bash
wiki init --agent-name WorkBuddy --agent-audio supported --agent-image supported
```

The Wiki stores the results in `.wiki/agent_capabilities.json`. Use the same
`--agent-name` on future calls. If the host changes model or tool configuration,
give it a new `--agent-profile` label and use that label consistently.
`LLM_WIKI_AGENT_NAME` and `LLM_WIKI_AGENT_PROFILE` can supply the same values
through the environment. Agent names are case-insensitive.

1. Run the normal compile command to get the media worklist, then reuse the
   recorded capabilities. The helper uses the existing FFmpeg tools to extract
   the video's audio track into the private inspection area.

   ```bash
   python scripts/media_compile.py prepare "<todo>" --agent-name WorkBuddy
   ```

   If the command reports an unknown capability, verify that the host can read
   the actual audio or image. Retry with the same identity and the relevant
   `--audio-agent` or `--visual-agent` flag to remember a positive result.
   The corresponding `--no-audio-agent` and `--no-visual-agent` flags remember
   confirmed unsupported inputs. Use the same flags to update a previous
   result if the host explicitly reports a capability change.

   If native audio input is unavailable, use a supplied timestamped transcript
   with `--transcript-provided`. Report any missing required capability when
   neither input is available. Video with no audio stream requires only image
   input. For long recordings, prefer
   `--chunk-seconds 120` when audio-capable subagents can recognize slices
   concurrently or the native reader needs shorter inputs.
2. Listen to every `audio_inputs` file in the prepare output. If the host supports
   delegation and each subagent can receive the actual audio, process independent
   slices concurrently. The main Agent merges their results and adds the
   slice's `start` offset to convert local timestamps into source-relative seconds.
   Keep segments chronological and short enough to locate specific speech.
   Note uncertainty in the transcript and record confirmed silent intervals
   separately.

   ```json
   {
     "duration_seconds": 12,
     "segments": [{"start": 1, "end": 10, "text": "Recognized speech."}],
     "silence": [{"start": 0, "end": 1}, {"start": 10, "end": 12}]
   }
   ```

   Use `"no_speech": true` with empty `segments` and the source duration when
   inspection confirms the recording contains no speech or the source has no
   audio track.

   ```bash
   python scripts/media_compile.py transcript "<todo>" transcript.json
   ```

3. For video, the transcript command selects and extracts up to 12 still images
   by default. Use `--max-frames N` to change the budget within the range 1–24.
   Selection focuses on spoken transitions and demonstrations in the middle,
   samples the opening and closing a little more densely, and suppresses
   near-duplicate timestamps. The output identifies each frame's ID, path,
   timestamp, selection reason and nearby transcript. Use the decoded
   `frame_timestamp` for frame citations when present. Inspect
   the actual image at every listed path. When the host supports parallel
   delegation, give image-capable subagents disjoint frame groups and separate
   output files, then combine their observations by frame ID.

   ```json
   {"frames": [{"id": "<listed frame ID>", "description": "What the image shows."}]}
   ```

   ```bash
   python scripts/media_compile.py review "<video-todo>" observations.json
   ```

4. The final media command stages a Concept page with the transcript and the
   reviewed keyframes where applicable. Use the returned `output` in the
   original worklist's `complete --output` command. The main Agent can add
   further cited Concept pages and runs `compile_todo.py verify` to publish.
   Keep merged outputs and publication in the main Agent.

#### Mandatory completeness protocol

Treat every supplied source as an all-or-incomplete job. Never report successful
ingestion after sampling, previewing, partially OCRing, or compiling only the first
model-context window.

Agent mode creates a run directory containing `task.md`,
`todolist.json`, and, for large readable sources, ordered `chunks/part-NNNN.md`
artifacts. Creating these files is only planning; it is **not completion**. The
current Agent must continue immediately:

1. Open `task.md` and `todolist.json`. Use the todo manifest as the authoritative
   inventory; previews and displayed source lists may be abbreviated.
2. Process tasks strictly in ascending `order`, one at a time. Mark each task
   `in_progress` before reading it.
3. Read the complete task artifact. Cover every heading, paragraph, list item,
   table row/cell, footnote, formula, caption, image, page, and appendix. Compile
   complete semantic knowledge blocks rather than arbitrary chunk summaries.
   Image-backed Markdown captures are split by their `Page N` / `第 N 页`
   headings. Each todo item carries concrete absolute `image_paths`; open every
   listed image and treat the pixels as the source. For information-bearing figures,
   record type-specific structure in frontmatter `visuals` and embed the exact original
   image under `## 图表与视觉证据` / `## Visual Evidence`. Missing pre-extracted OCR
   text is never a valid reason to fail, skip, deduplicate, or substitute another PDF.
4. Write the Concept Markdown files under the run's `metadata.staged_pages`
   directory. Keep the published `pages/` tree available as a read-only reference.
   Add a `source_citations` frontmatter list to each stage page, with one entry
   per contributing task. Set `artifact` to the todo item's `source_citation` and
   `quote` to a verbatim excerpt from its text artifact. Binary inspection tasks
   require the artifact ID. Record every affected Concept ID with `complete`.
   Use a distinct Concept ID if a published page belongs to another source.
   For image-bearing
   study materials, `complete` requires exact page/EPUB-section citations and
   deterministically attaches the cited and adjacent source images to those pages;
   missing citations, missing image files, or missing structured visual records fail
   the task instead of degrading to OCR-only text.
5. For a directory worklist, use the supplied `child_manifest` for a `code_worklist`
   item or run Agent compile on the listed document snapshot. Finish each child's
   todo and record it on the parent with `complete --child <child-todolist>`.
   A code item marked completed already has a verified published revision. If a
   text task is too large for one read, process it in slices within the same task.
6. After all tasks have been attempted, reconcile the source inventory
   (headings/pages/tables and checksums) against compiled pages. Add remediation
   tasks for uncovered content.
7. Run the final gate:

   ```bash
   python scripts/compile_todo.py verify "<run-dir>/todolist.json"
   ```

   The single-source gate publishes the staged concepts, source evidence,
   index, and graph together. The directory gate checks that its recorded source
   outputs are still published and indexes the expected relationships. Report the
   parent manifest's `relationships.code_edges` and `relationships.document_edges`.
   A zero count is valid when the selected sources contain no resolvable references.
   Success requires `coverage_complete: true` and, for a single source, a
   `published_revision`. Preserve the manifest on
   failure so work can resume from the staged outputs.

Useful task-state commands:

```bash
python scripts/compile_todo.py show "<run-dir>/todolist.json"
python scripts/compile_todo.py start "<run-dir>/todolist.json" chunk-0001
python scripts/compile_todo.py complete "<run-dir>/todolist.json" chunk-0001 \
  --output concepts/example
python scripts/compile_todo.py fail "<run-dir>/todolist.json" chunk-0001 \
  --error "reason"
```

**Operational constraints (verified by field use, fail-closed):**

- One Agent owns ordered worklist transitions. `start` requires each earlier
  item to be `completed`, `failed`, or `blocked`. Subagents can inspect
  independent evidence and return observations to that Agent for integration.
- Repeat `--output` for each emitted Concept ID. Pass one ID per flag.
- A page's frontmatter `id` must equal its OKF Concept ID, i.e. the `pages`-relative path
  including the type directory (`concepts/foo`, `entities/bar`). A bare stem makes
  `search.py --doctor` report `orphan_graph_entities` because graph ids and path-derived
  Concept IDs no longer match.
- PDFs use native extraction first and assess coverage page by page. Use the
  generated Agent task to inspect pages flagged for visual review and attach
  observations by physical page number before completing the todo.

Pages compiled before deterministic Agent media finalization can be repaired
without regenerating their text. Preview first, then apply the citation-driven
migration (it only uses page/EPUB locators already present in each page):

```bash
python scripts/backfill_source_media.py --wiki-dir <root>/.wiki \
  --source <ocr-markdown> --material-id <material-id>
python scripts/backfill_source_media.py --wiki-dir <root>/.wiki \
  --source <ocr-markdown> --material-id <material-id> --apply
```

LLM mode follows the same fail-closed contract automatically: large sources are
split into ordered persistent tasks, each task is retried up to three times, and
pages are published only after every task passes the todo verification. The
directory coordinator maintains source order for task transitions and publication.

**What happens:**
- Text snapshots, extracted evidence, and compiled text redact recognized
  credentials before persistence. Binary inspection copies and converted Word
  originals live in a private system temporary directory. Images and rendered
  pages retain their original visual content. Public contact fields remain in
  local evidence for exact lookup, and model compile input also redacts email addresses.
- A source ID follows the input path, including its directory. Two files with the
  same name can coexist. Each successfully published version keeps its evidence
  and a copy of its compiled concepts. Normal queries use the active version
  while a replacement is being prepared.
- Every readable source gets an exact post-secret-redaction copy plus page/slide/section records,
  a heading outline, tables, footnotes, extracted exact fields, SHA-256 checks, and a fail-closed
  `coverage_complete` manifest under `.wiki/source/evidence/`.
- Chinese statutes and policies with line-leading `第…条` labels get a verified
  source locator per article. Explicit article-number queries retrieve the full
  article text, including when the generated concepts summarize entire chapters.
  Upgrade an older, active evidence bundle from its stored source text with
  `python -m scripts.raw_evidence reindex <manifest.json> --wiki-dir <root>/.wiki`.
- Directories are expanded recursively by default; `.wiki` and `.git` are skipped
- Every source/chunk is entered into a persistent ordered todo manifest; no displayed
  preview or file-list limit can remove an item from the authoritative inventory
- Large readable sources are split below the model-context budget and processed in
  order; failed chunks are retried and remain visibly incomplete instead of being skipped
- Compilation has a final coverage gate: all todo items must record concrete output
  Concept IDs and retain matching source checksums before the run can report success
- PDF compilation starts with native text and layout evidence. Sparse or garbled
  text and substantial graphics trigger selective rendering and an installed,
  ready local OCR backend. Without ready OCR, or if OCR leaves visual gaps, the
  current Agent inspects those pages directly and attaches reviewed evidence.
- DOC/DOCX/PPT/PPTX retain paginated evidence:
  - Legacy binary `.doc` uses LibreOffice for page-faithful PDF rendering. If that
    path fails, convert a read-only copy to `.docx` with LibreOffice or macOS
    `textutil`, cache it by source hash with the private binary inspection copies,
    then extract compile-ready Markdown. When rendering succeeds, retain every page
    image for visual verification but prefer native DOCX structure over slower/noisier
    OCR. Never send raw `.doc` to MarkItDown.
  - If OCR is installed/configured, OCR each page image in order
  - Independently inspect information-bearing figures with Agent multimodal capability;
    OCR success never removes this requirement
  - If OCR is unavailable, use configured vision/image analysis on each page image
  - If neither is available, preserve all page images under `.wiki/source/document_images/`
    and require the Agent to inspect them or ask the user
  - Never trust first-page-only extraction; every rendered page/slide must appear in the task output
  - Copy referenced/rendered images into `.wiki/pages/assets/` so the OKF bundle remains portable
  - For MinerU Markdown, retain the sibling `*_content_list.json` or
    `*_content_list_v2.json`; compile restores page boundaries and source captions
    before creating knowledge pages
- EPUB follows its OPF spine order, extracts cover/chapter images into persistent assets,
  writes an auditable Markdown intermediate under `.wiki/source/epub_markdown/`, and
  keeps each image reference in the converted Markdown. Use `EPUB Section` and
  `EPUB locator` for provenance because reflowable EPUB has no reliable fixed page numbers;
  page unavailability must not block knowledge extraction.
- Other Office/document files use MarkItDown when available, otherwise Agent must inspect or ask for readable content
- Agent reads the content and dynamically routes it to one or more domain-expert lenses;
  source type (`doc`, `article`, `code`, `conversation`) is only a storage hint
- Legal/regulatory sources preserve article numbering and operative language, and organize
  applicability, exceptions, procedure, consequences, effective dates, and cross-references
- Time-sensitive rules store `effective_from` (inclusive) and `effective_until` (exclusive)
  separately from publication/compile timestamps. Replacements remain separate concepts linked
  by `supersedes` / `superseded_by`; a future replacement never invalidates the current rule early
- Sales/marketing policies preserve region, audience, product/channel, time window, thresholds,
  stacking/exclusions, approval, settlement, and expiry conditions as applicability matrices
- Academic sources preserve definitions, formulas, symbols, assumptions, derivations, evidence,
  limitations, citations, and concept/logic relationships
- Course outlines become reusable course knowledge maps linking audience, prerequisites,
  learning objectives, modules, knowledge points, activities, exercises, timing, and assessment
- Textbooks and exam papers become study-ready knowledge networks: textbook concepts retain
  definitions, formulas, prerequisites, examples, misconceptions, and related knowledge; exam
  questions retain stems, options, scores, answers, solutions, tested knowledge points, difficulty
  evidence, and error patterns, with bidirectional question—knowledge-point links. Every page
  must include `## 来源追溯` with original filename, one or more pages/page range, verbatim
  evidence, and corresponding images from cited/adjacent pages. Knowledge boundaries may cross
  pages and chunks; uncertain locations are marked `候选页范围/待核验` and never block extraction
- Mixed or unfamiliar documents may combine lenses or infer a more suitable expert; compilation
  uses content-driven granularity rather than fixed page counts, fact quotas, or entity ratios
- The built-in expert catalog also covers finance/accounting, operations, product management,
  software architecture, project management, HR, procurement/supply chain, manufacturing/quality,
  risk/audit, healthcare, education, textbook/exam learning, customer service, corporate strategy,
  and data/metric governance
- Agent generates structured Wiki pages (YAML frontmatter + Key Facts/Overview/Questions/Details/Relationships/Source Context)
- If the Agent cannot read the source, it must stop and ask the user for readable content
- **Cross-document entity protection**: same-named entities from different sources auto-prefixed (e.g., `coursepl-专家评审组`), concept aggregation pages auto-created
- Entity types dynamically loaded from `schema.md` (single source of truth)
- index.md + log.md updated
- Knowledge graph published to `graph/entities.json` and `graph/edges.json` using
  page links and applicable source evidence
- audit.json records the operation

## OCR Pipeline

Pluggable backends, with a system-wide default selected by the standalone OCR module.
Its config is `~/.config/ocr/config.yaml`, independent from `wiki_config.yaml`.

Use the unified command below. Do not inspect model runtimes ad hoc, write a temporary OCR
harness, or guess which Python environment is active. The preflight and manifest are
the stable contracts for Agent use.

```bash
# 1. Inspect support and select the default once
ocr list --check
ocr use paddlevl
ocr --doctor --json

# 2. For a new or previously failing document, verify exactly three pages
ocr document.pdf --smoke-pages 3 --json

# 3. Run the full document
ocr document.pdf -o .wiki/source/document/ --json

# Explicit backend
ocr document.pdf --backend paddle
ocr document.pdf --backend deepseek

# PDF → Wiki full pipeline
ocr paper.pdf -o .wiki/source/paper/
python scripts/compile_v2.py .wiki/source/paper/paper.md
```

For PaddleOCR-VL-1.6, `--doctor` must report `ready: true` before parsing. It verifies
the dedicated Python interpreter, Paddle/MLX dependencies, layout model, and local VLM.
If it fails, use the exact paths and `repair_command` returned by the report.

For PDF, Word, and PowerPoint runs, read the automatically generated
`<source>_ocr_manifest.json` rather than inferring success from process output. Treat
`coverage_complete: false` as an incomplete parse. A null coverage value is not a
reason to discard extracted knowledge; retain the content and mark page provenance as
pending verification. The manifest's Markdown, content-list, page, and image fields
are the inputs to compile and source registration.

| Backend | Engine | Strengths | GPU |
|---------|--------|-----------|-----|
| `paddlevl` ★ | PaddleOCR-VL-1.6 + PP-DocLayoutV3 | Structured Markdown, formulas, tables, charts, seals | Apple Silicon MLX |
| `ovis` | OvisOCR2 MLX 4-bit | Markdown, LaTeX math, validated model-grounded figure crops | Apple Silicon MLX |
| `mineru` | MinerU 3.4.4 | Formula→LaTeX, table→HTML, multi-column, all formats | No (4GB RAM) |
| `paddle` | PaddleOCR 3.5 | 109 languages, doc unwarping, orientation fix | No |
| `deepseek` | DeepSeek-OCR | Grounding + image crop | GPU or API |
