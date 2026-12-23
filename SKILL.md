---
name: llm-wiki
description: >
  Query, build, and maintain a personal LLM Wiki knowledge base. Use for questions
  about a Wiki or Obsidian knowledge base, ingesting sources, remembering notes,
  searching compiled knowledge, building code documentation with source-line
  citations, keeping provenance from PDF, Word, PowerPoint,
  EPUB, audio, video, textbooks, and exams, managing ledgers or Wiki status,
  and sharing or importing Wiki modules. 支持查知识库、入库、整理、维护与分享。
  In a Wiki project, also use for questions and shorthand topics about its
  existing materials, even when the user does not mention the Wiki.
---

# LLM Wiki v2

## Agent query workflow

查库是一轮独立任务。用户说「继续」时，沿用最近一条未答复的查库问题。
只有用户本轮明确要求继续入库或维护时，才恢复对应工作单。普通问答走下面两步，使用当前宿主 Agent 综合。
引用沿用查询结果提供的文章标题及项目相对路径。归档答案使用相对于该文件的路径。
交互引用可使用项目内的短链接。查询器校验其解析目标和原文一致后才会用它交付正文。

**直接读取命令的标准输出。普通查询请勿重定向到临时文件、加 `head` 或分段读取。**

1. If this turn already has verified Wiki Markdown from the Codex prompt hook,
   deliver the complete Markdown and links directly. Otherwise, **run the query
   as the first tool call after loading this skill.** Use the
   workspace path already supplied by the host as the working directory. A Wiki
   project explicitly named by the user takes precedence. Use the skill's `Base
   directory` for the script path, and pass the original question as one argument.

   ```sh
   python3 "/absolute/path/to/llm-wiki-skill/scripts/query.py" --require-wiki --mode agent -- "<original question>"
   ```

   Keep the user's Wiki project as the working directory. Use the shell tool's
   `workdir` option, or prefix the command with `cd "<wiki project>" &&` when
   needed. The query resolves and checks the Wiki directory itself. Skip directory
   confirmation (`pwd`, `ls`, status), reference reads, and other searches. Run
   the command directly and use its stdout. If the host stores the output as a
   tool artifact, read that result once. The query continues through retrieval
   and source selection. Report a missing Wiki, runtime error or evidence gap
   when the command returns one.
   If a path error explicitly identifies a wrong directory and the correct project
   path was supplied, correct the working directory and retry once. Do not use
   manual search, alternate commands, or maintenance to recover a failed lookup.
2. **Deliver the verified reply once.** In the interactive Wiki client only,
   a signed `Wiki client delivery` line together with `Verification: pass`
   means the client renders the whole original block. End that turn with just
   `OK`. In ordinary chat, after `Verification: pass`, send exactly the
   Markdown between `-----BEGIN VERIFIED WIKI ANSWER-----` and the status line.
   The text, links, whitespace, and order in that block are already final.
   Omit both markers. End the turn immediately after copying the block.
   If the result is a Wiki evidence selection, submit the evidence IDs using its
   verification command. The same delivery rule applies to the verified Markdown
   returned by that command. If verification returns
   `selection_missing_goals` with `retry_allowed`, keep the `retained_evidence` IDs and use
   the listed original excerpts to complete the same submission before expanding.
   If verification reports
   `insufficient_evidence`, rerun the original lookup once with
   `--hybrid-retrieval` to expand it. If it reports `evidence_changed`, rerun
   the lookup once to retrieve the new revision. For a conventional
   synthesis handoff, answer from the result and verify once. For a simple "what is X" lookup,
   give the definition or named items in one cited sentence. Use a short list
   when the user asks for details. Keep any qualifications that affect the answer.
   Put the supplied `[[cite-N]]` marker on each factual line. The verifier expands
   it to the article title and relative link. Use the full supplied link if the
   output does not show a marker. Keep qualifiers and source terms. Send the draft to the printed
   `--verify-agent-answer` command from the same project, using inline input on POSIX.
   On success, use the returned block as the exact final reply.
   If verification returns an `answer` field with corrected links, deliver it verbatim.
   When `answer_missing_parts` is reported, use its source markers to cover the
   listed parts in the verified draft. Revise only when `retry_allowed` is true. Otherwise report
   the evidence gap and end the turn. The verifier
   handles any requested `--file-back`. Query completion requires no compilation,
   lint, worklist checks, memory writes, or follow-up tool calls.

Use `python` or `py -3` if those are the host's available Python launchers.
Normal lookup uses the query output as its only reference. Put any requested query
flags before `--`. For formats, retrieval diagnostics, or standalone model mode,
read the query reference below.

The default query command tries the original-source index first. It delivers a
verified direct answer when the evidence is explicit and uses the host's current
model connection for evidence selection. [Query modes](references/query-workflow.md#query-modes-and-retrieval)

## Default compile workflow

用户给了文件、代码仓库或文章并要求编译、入库时，直接在目标 Wiki 项目中运行
`python3 "/absolute/path/to/llm-wiki-skill/scripts/compile_v2.py" "<source>" --mode auto`。
普通文章由当前 Agent 继续完成编译，结构化法规可直接在本地发布。整个默认流程无需单独的模型 API
或 Key，无需弹出模式选择，也无需先检查模型配置。只有用户明确要求使用独立模型 API 时才指定
`--mode llm`。编译结果给出 `published_revision` 即已验证并发布，返回工作单时按编译说明继续执行。

含代码和文档的目录走同一个父工作单。先完成项目代码工作单，再逐份完成文档工作单；所有子任务都完成后，
运行 `compile_todo.py verify` 校验**父工作单**。只有父工作单返回 `coverage_complete: true` 才能报告整目录编译完成，
并同时报告 `relationships` 中的代码关系和文档关系数量。子任务的发布结果只说明该项已发布。

新增或更新的原文发布后，在目标 Wiki 项目中运行技能目录下的 `scripts/search.py --index-events`，
让新版本可以参与事件与实体联接。批量入库在最后一次发布后刷新一次。正常对话继续使用同一个查询入口。

安装 spaCy 的 `en_core_web_sm` 和 `zh_core_web_sm` 后，可以用
`scripts/search.py --index-relations` 为当前 Wiki 编译跨文档关系。关系保留具体谓词、方向、适用条件和原文位置。
索引同时记录原文的实体出现位置和明确声明的别名，用于沿已找到的证据补查原文。
此后 `--index-events` 会同步刷新关系索引，只重新解析新增或修改的原文。
关系索引刷新的同时预生成相邻关系视图。查询按种子和关系读取当前视图中的原文位置。
分项问题也可按原文谓词和实体角色查找候选。带条件或否定的关系仍需结合原文核对。

可选的 `python3 scripts/search.py --compile-predicates` 会先编译本地关系，再使用已登录的 Codex 标准档
为至少在两处原文出现的高频谓词生成检索用近义表达。每次最多选 128 个谓词，只提交谓词及编号。
缓存位于 `.wiki/graph/.predicate-vocabulary.json`，再次执行仅处理尚未缓存的词。
常规 `--index-events` 在本地复用词表。跨文档联接按原文中的实体和角色定位到具体句子，
近义词只用于检索，回答仍须核对原句、方向和适用条件。

单独编译源码时，先做静态分析，再由宿主完成代码工作单。重新编译同一目标时，只处理变更和受影响的页面。
查询代码行为时，引用查询结果中带 `路径:L开始-L结束` 的源码证据。
 [代码编译说明](references/compile-workflow.md#code-sources)

初始化 Wiki 时，用 `wiki init --agent-name "<当前宿主 Agent 名称>"` 登记身份，可同时保存
当前已确认的音频和图像能力。收到音频或视频时，用同一名称和模型/工具配置读取记录，只补查未知的能力。
音频支持时直接交给当前 Agent 听辨。视频先用已有工具提取音轨，复用同一识别流程，再根据带时间戳的转写选取少量关键帧。开头和结尾
可以稍密，中间围绕主题、演示或画面变化选帧，保留帧及其时间戳。宿主支持子 Agent 时，将独立
素材或已选关键帧分组交给子 Agent 并行识别，主 Agent 统一汇总、校验并发布。音视频处理流程
只使用当前会话已具备的识别能力和已有工具。 [音视频编译说明](references/compile-workflow.md#audio-and-video-sources)

## Other workflows

Read only the reference for the operation the user requested. Use absolute script
paths with the Wiki project as the working directory.

| Request | Entry point and reference |
| --- | --- |
| Follow a compile worklist or handle document images | [Compilation and OCR](references/compile-workflow.md) |
| Query formats, advanced search, or diagnostics | [Query modes and retrieval](references/query-workflow.md) |
| Initialize, check status, lint, maintain, or diagnose a Wiki | [Wiki operations](references/wiki-operations.md) |
| Manage a ledger, share a Wiki ZIP, or import OKF | [Wiki operations](references/wiki-operations.md#commands) |

Agent compile and query use the host's model connection. For an explicitly
requested `--mode llm`, confirm the endpoint, model ID, and any required API key
through the configured environment or secret store. [Configuration](CONFIGURATION.md)
