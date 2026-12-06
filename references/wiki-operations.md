# Wiki Operations and Storage

Run Wiki commands in the target project. Use the absolute path to the skill script when the skill lives elsewhere. Run `update.py` from the skill repository to update the skill.

## Core Idea

```
RAG:    Source → [检索] → LLM 即时合成 → 回答 → 丢弃
Wiki:   Source → [编译] → Wiki 持久化 → 查询时直接使用已有知识
```

## Architecture

```
Raw Sources (.wiki/source/) — immutable, Agent reads never modifies
    ↓
Lossless Evidence (.wiki/source/evidence/) — source/page locators, exact fields, tables, footnotes
    ↓
Wiki (.wiki/pages/) — LLM maintains: entity pages, concept pages, index, log
    ↓
Schema (schema.md + wiki_config.yaml) — single source of truth for types & rules
```

## Commands

### `/wiki-lint` — Health Check

```bash
python scripts/lint.py              # Check only
python scripts/lint.py --auto-heal  # Check + fix
```

Checks: contradictions, stale claims, orphan pages, broken links, missing concepts.

### Share or Import a Wiki ZIP

```bash
python scripts/wiki.py export team-wiki.zip
python scripts/wiki.py export onboarding.zip --module modules/onboarding --page concepts/access
python scripts/wiki.py okf validate onboarding.zip
python scripts/wiki.py import onboarding.zip
```

Use a directory under the configured wiki's `pages/` as a reusable knowledge
module. Put its OKF Markdown pages there, then use `--module` with the
bundle-relative directory. Repeat `--page` to include selected Concept IDs and
`--module` to combine directories. Module ZIPs include local attachments within
the selected directories or linked from the included pages. Include linked
concepts explicitly when the recipient needs those pages.

ZIPs contain compiled pages and their attachments, preserving paths and
metadata. A full export includes session pages. Import merges into the
recipient's wiki and the pages can be queried immediately. Identical files
are skipped. If there are conflicting files, report their paths and use
`--force` only if the user requests overwriting them.

### `/wiki-okf` — Native Open Knowledge Format v0.1 Storage

Validate, import, and export [Google Knowledge Catalog OKF v0.1](https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md)
knowledge bundles:

```bash
python scripts/wiki.py okf validate path/to/bundle
python scripts/wiki.py okf import path/to/bundle
python scripts/wiki.py okf import path/to/bundle --force
python scripts/wiki.py okf export path/to/output-bundle
python scripts/wiki.py okf migrate
```

`.wiki/pages/` is the canonical OKF bundle, not a compatibility namespace. Compile writes
OKF fields directly; search/query derive Concept IDs from relative paths. Import merges
another bundle without metadata translation, export validates and copies the native bundle,
and `migrate` rewrites legacy page metadata in place.

### `/wiki-status` — Wiki Overview

```bash
python scripts/wiki.py status
```

### `/wiki-init` — Initialize

```bash
python scripts/wiki.py init
```

Creates `.wiki/` directory structure.

### `/wiki-update` — Update Skill

```bash
python scripts/update.py
```

Pulls latest code from GitHub, backs up old files to `backup/` (compressed with date stamp).

**What happens:**
- Current files compressed to `backup/llm-wiki-YYYYMMDD-HHMMSS.tar.gz`
- `git pull` from origin
- Reports files changed

### Other Commands

```bash
python scripts/bulk.py stats                  # Wiki analytics
python scripts/bulk.py clean --dry-run        # Preview orphan cleanup
python scripts/consolidate.py                 # Memory tier promotion + decay
```

### `/wiki-ledger` — 台账管理 (Ledger, DuckDB 后端)

结构化表格管理，基于 DuckDB 引擎，支持字段验证、唯一约束、自增序列、向量嵌入。

**创建表格（多轮对话）：**

Claude 会在创建前逐一确认：
1. 表格名称和用途
2. 字段定义（名称、类型、是否必填、备注）
3. 唯一键字段（哪个字段不能重复？）
4. 是否需要自动编号

```bash
# 创建表格
python scripts/ledger.py create "项目台账" \
  --fields '[{"name":"项目名称","type":"string","required":true},{"name":"负责人","type":"string","required":true},{"name":"预算","type":"number"}]' \
  --unique "项目名称" \
  --auto-increment \
  --description "项目管理台账"
```

**用户命名 vs 实际表名：**
- 用户给的是显示名称（如"项目台账"），可以中文
- 系统自动生成安全的实际表名（如 `table_a1b2c3d4` 或 `project_ledger`）
- 映射关系维护在 `.wiki/ledger/ledger.duckdb` 的 `_registry` 表中
- 所有命令都支持用显示名称或实际名称引用表

**插入数据（自然语言）：**

用户用自然语言描述数据，Claude 自动提取字段信息、校验类型、检查唯一约束：

```bash
# 单行插入
python scripts/ledger.py insert "项目台账" \
  --data '{"项目名称":"智能系统","负责人":"张三","预算":50}'

# 批量插入
python scripts/ledger.py insert "项目台账" \
  --data '[{"项目名称":"项目A","负责人":"李四"},{"项目名称":"项目B","负责人":"王五"}]'

# 容错模式（跳过错误行，继续处理）
python scripts/ledger.py insert "项目台账" --data '[...]' --batch
```

**查询和管理：**

```bash
python scripts/ledger.py list                # 列出所有表
python scripts/ledger.py show "项目台账"      # 查看表结构 + 前20行数据
python scripts/ledger.py stats               # 所有表统计
python scripts/ledger.py stats "项目台账"     # 单表统计
```

**修改表结构：**

```bash
# 添加字段
python scripts/ledger.py update-schema "项目台账" \
  --add '[{"name":"备注","type":"text"}]'

# 删除字段
python scripts/ledger.py update-schema "项目台账" --remove "旧字段"

# 重命名字段
python scripts/ledger.py update-schema "项目台账" --rename "旧名:新名"

# 修改字段类型（自动迁移数据）
python scripts/ledger.py update-schema "项目台账" \
  --modify '[{"name":"预算","type":"integer"}]'

# 删除表格
python scripts/ledger.py delete "项目台账"
```

**支持的数据类型：**

| 类型 | 说明 | 示例 |
|------|------|------|
| `string` | 单行文本 | "张三" |
| `text` | 多行文本 | "备注内容..." |
| `integer` | 整数 | 100 |
| `number` | 数字（含小数） | 50.5 |
| `boolean` | 布尔值 | true |
| `date` | 日期 | "2026-01-15" |
| `datetime` | 日期时间 | "2026-01-15T10:30:00" |

**存储结构（DuckDB）：**

```
.wiki/ledger/
├── ledger.duckdb              # DuckDB 数据库文件
│   ├── _registry             # 元数据表（显示名 → 实际名映射 + schema）
│   ├── _embeddings           # 向量嵌入表（支持语义检索）
│   ├── <actual_name>         # 用户表（SQL 类型列）
│   └── seq_<actual_name>     # 自增序列
└── registry.json / index.json  # 旧 JSON 格式（自动迁移后保留）
```

**表格数据参与 Wiki 检索：**
创建表格并插入数据后，`python scripts/query.py` 会自动搜索表格中的结构化数据，与 Wiki 页面结果合并返回。支持 BM25 关键词检索和向量语义检索两种模式。

```bash
# 表格检索 / 自然语言问答
python scripts/ledger.py search "项目"
python scripts/wiki.py ledger ask "项目台账" "预算最高的是哪个项目？"
```

**典型工作流：**

```
用户: 帮我创建一个项目台账
Claude: [询问字段、唯一键、是否需要编号]
用户: 需要项目名称、负责人、开始日期、预算。项目名称唯一，要自动编号。
Claude: [调用 python scripts/ledger.py create]
用户: 帮我加一条，智能系统开发项目，张三负责，1月15开始，50万预算
Claude: [解析自然语言 → 结构化JSON → 调用 python scripts/ledger.py insert]
用户: 再加一个备注字段
Claude: [调用 python scripts/ledger.py update-schema --add]
```

## Configuration

Single config file: `wiki_config.yaml` (copy from `.example`). Config is gitignored.

```yaml
compile:
  mode: agent                  # default; no configured LLM required

# Optional only for `python scripts/compile_v2.py --mode llm` or query synthesis
# model:
#   provider: deepseek
#   model: "deepseek-v4-flash"
#   api_key: "sk-xxx"

image_analysis:                    # --mode llm only; agent mode uses OCR first
  enabled: false                  # true to analyze image sources before OCR
  api_provider: openai            # siliconflow | openai | deepseek | paddleocr-vl
  api_url: ""                     # optional OpenAI-compatible API URL
  api_key: "${OPENAI_API_KEY}"
  api_model: gpt-4o
  ocr_fallback: true              # append OCR text for dense screenshots/docs

vision_skill:                     # fallback only after configured OCR fails/is insufficient
  enabled: true
  scripts_path: ""                # dir containing vision_cli.py; empty = invoke skill by name only
  recognize_format: markdown_note              # vision_cli --format preset

query:
  llm_synthesis: true
  synthesis_mode: agent        # agent=默认由当前 Agent 合成, llm=使用配置模型

retention:
  architecture: {half_life_days: 180}
  bug: {half_life_days: 20}

quality:
  auto_heal: true
  min_score: 0.4
```

## Directory Structure

```
.wiki/
├── pages/
│   ├── concepts/          # Abstract ideas (cross-document)
│   ├── entities/          # Concrete things (source-prefixed)
│   └── index.md           # Human-readable catalog by type
├── graph/
│   ├── entities.json      # Entity registry
│   ├── edges.json         # Typed relationships (12 types)
│   ├── .bm25_index.json   # Disk-cached search index
│   └── embeddings.json    # Vector embeddings
├── source/                # Raw source documents (immutable)
├── agent_tasks/           # Agent task.md + persistent todolist + chunk artifacts
├── compile_runs/          # LLM/directory ordered task manifests and chunk artifacts
├── memory/                # Consolidation tiers
├── audit.json             # Full operation log
├── log.md                 # Chronological log
└── schema.md              # Entity types, relationship types, quality rules
```

## Scripts

| Script | Purpose |
|--------|---------|
| `wiki.py` | Unified script entry for init/status and grouped commands |
| `compile_v2.py` | Source → wiki pages + graph |
| `compile_todo.py` | Ordered compile task state + final completeness gate |
| `query.py` | Search + synthesize + file-back (6 formats) |
| `query_multihop.py` | Deterministic query decomposition, link traversal, and stopping rules |
| `search.py` | Hybrid search: BM25 + graph + RRF |
| `graph.py` | Knowledge graph: entities, edges, traversal |
| `lint.py` | Health check + auto-heal |
| `consolidate.py` | Memory tier promotion + decay |
| `crystallize.py` | Session → digest |
| `bulk.py` | Bulk operations |
| `ocr/cli.py` | Stable OCR interface, preflight, smoke test, and manifest |
| `_ovis_ocr.py` | OvisOCR2 standalone-project adapter |
| `_mineru_ocr.py` | MinerU wrapper |
| `_paddle_ocr.py` | PaddleOCR wrapper |
| `_deepseek_ocr.py` | DeepSeek-OCR wrapper |

## Key Features

### Cross-Document Entity Protection

Same-named entities from different sources never overwrite:

```
Source A → 专家评审组.md (members: A)
Source B → coursepl-专家评审组.md (auto-prefix, members: B)
        → concepts/专家评审组.md (auto-aggregated: lists both)
```

Query "专家评审组怎么构成?" → reads concept page → cross-document synthesis.
Query "A的专家组有谁?" → exact hit on `专家评审组.md`.

### 12 Relationship Types

`uses` | `depends_on` | `extends` | `improves_upon` | `contradicts` | `supersedes` | `caused_by` | `fixed_by` | `replaces` | `relates_to` | `part_of` | `implemented_by`

Extracted from standard Markdown concept links and their surrounding relationship prose.
LLM prompt enforces explicit relationship keyword prefix.

### Schema-Driven Types

Entity types loaded dynamically from `schema.md`. Update the schema to change
what types the LLM can classify — no code changes needed.

### Quality & Lifecycle

| Feature | Mechanism |
|---------|-----------|
| Confidence | YAML frontmatter `confidence` field, +0.05 per reinforcement |
| Forgetting | Ebbinghaus curves (arch 260d, bug 20d...) |
| Contradictions | Auto-detected on re-compile, severity scored |
| Self-healing | `lint --auto-heal` fixes orphans, broken links |
| Audit | Every operation logged with timestamp + reason |
| Privacy | 5 sensitive-data patterns stripped before LLM ingestion |

## Dream Self-Looping

Dream handles local maintenance with git snapshots, quality gating, rollback,
and experience accumulation. The current host Agent runs external Research.

For a user-requested Research run, confirm the available Skills and retrieval
tools before starting. Use DeepResearch (`$deep-research-agent`) when installed.
If it is unavailable, use the host Agent's built-in Web Search to find sources
and Web Fetch to read the original pages. Both routes use the host's existing
connection and capabilities.

Run Dream in the foreground and open the printed Research task. Prepare
separate drafts citing pages you read. If the selected route cannot find and
read source pages, report the missing capability and leave the task pending.

Use the background command for local maintenance and task preparation.

```bash
python scripts/dream.py --foreground   # Run synchronously
python scripts/dream.py                # Run in background
```

### What happens

```
Phase 1 (Light Sleep)     ← updates page metadata from today's queries
Phase 2 (Audit)           ← aggregates 7d logs → feeds Phase 3+4
Phase 3 (Purify)          ← detects duplicates → merges → quality check → keep/rollback
Phase 4 (Enrich)          ← updates local metadata and prepares a Research task
```

### Safety guarantees

| Guard | Mechanism |
|-------|-----------|
| **Git snapshots** | Every modification is preceded by a `git commit` in `.wiki/.git`. |
| **Quality gating** | Before/after search results are compared across 3 dimensions (rank preservation, density, coverage). |
| **Auto-rollback** | If quality degrades below threshold (-0.15), `git checkout` restores the pre-modification state. |
| **Experience accumulation** | Degradations and lessons are recorded to `.wiki/dream/experiences.md` with deduplication. |

### Quality metrics

| Metric | Weight | What it measures |
|--------|--------|-----------------|
| Rank preservation | 0.40 | Did target pages maintain/improve search rank? |
| Density improvement | 0.30 | Did page content become richer? |
| Coverage score | 0.30 | Are all expected pages still findable? |

### Experience store

`.wiki/dream/experiences.md` — lessons learned from dream runs.  Each experience
is SHA256-deduplicated; repeated lessons increment a recurrence counter instead
of creating duplicates.  Max 100 entries; oldest single-occurrence entries
evicted first.  Experiences are loaded as context for future dream runs.

## Doctor Command

Report issues and trigger automatic diagnosis + repair:

```bash
# Natural language feedback (primary interface)
python scripts/doctor.py "专家评审组的信息不完整，缺少成员名单和评审流程"

# Targeted diagnosis
python scripts/doctor.py --check coursepl-专家评审组

# Direct repair actions
python scripts/doctor.py --recompile .wiki/source/doc.md
python scripts/doctor.py --re-ocr .wiki/source/slides.pptx

# Issue tracking
python scripts/doctor.py --list                        # List outstanding issues
python scripts/doctor.py --resolve iss-20260627-001    # Mark resolved
```

### Issue types and repair strategies

| Category | Detection keywords | Repair |
|----------|-------------------|--------|
| `missing_info` | 遗漏, 缺少, 缺失, 不全, 没有, 找不到 | Search sources → recompile |
| `incorrect_info` | 错误, 不对, 不正确, 识别错, 写错了 | Compare source → mark for review |
| `uncompiled` | 未编译, 没编译, 没入库, 没导入 | Locate source → compile |
| `ocr_missed` | OCR遗漏, PPT遗漏, 扫描不全, 解析遗漏 | Re-OCR → recompile |
| `search_quality` | 搜不到, 检索不到, 查不到, 排名低 | Update metadata (keywords, aliases) |
| `contradiction` | 矛盾, 冲突, 不一致 | Mark contradiction flags |
| `outdated` | 过时, 过期, 旧信息, 不再适用 | Mark stale status |

### Workflow

```
User feedback → classify (regex) → diagnose (wiki search) →
repair (strategy-specific) → verify (re-search) → persist (issues.json)
```

Issues are tracked in `.wiki/doctor/issues.json` for cross-session follow-up.

## Design Heritage

- [Karpathy's LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
- [Rohit's LLM Wiki v2](https://gist.github.com/rohitg00/2067ab416f7bbe447c1977edaaa681e2)

100% Karpathy v1 + 100% Rohit v2 core features.
