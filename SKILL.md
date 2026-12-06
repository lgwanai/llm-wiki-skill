---
name: llm-wiki
description: >
  Query, build, and maintain a personal LLM Wiki knowledge base. Use for questions
  about a Wiki or Obsidian knowledge base, ingesting sources, remembering notes,
  searching compiled knowledge, building code documentation with source-line
  citations, keeping provenance from PDF, Word, PowerPoint,
  EPUB, audio, video, textbooks, and exams, managing ledgers or Wiki status,
  and sharing or importing Wiki modules. 支持查知识库、入库、整理、维护与分享。
---

# LLM Wiki v2

## Agent query workflow

查库是一轮独立任务。用户说「继续」时，沿用最近一条未答复的查库问题。
只有用户本轮明确要求继续入库或维护时，才恢复对应工作单。普通问答走下面两步，使用当前宿主 Agent 综合。
引用沿用查询结果提供的文章标题及项目相对路径。归档答案使用相对于该文件的路径。

**直接读取命令的标准输出。普通查询请勿重定向到临时文件、加 `head` 或分段读取。**

1. **Run the query as the first tool call after loading this skill.** Use the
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
   tool artifact, read that result once. A timeout, missing Wiki, runtime error, or
   empty result ends the query. Report the error or evidence gap immediately.
   If a path error explicitly identifies a wrong directory and the correct project
   path was supplied, correct the working directory and retry once. Do not use
   manual search, alternate commands, or maintenance to recover a failed lookup.
2. **Answer from the result and verify once.** For a simple "what is X" lookup,
   give the definition or named items in one cited sentence. Use a short list
   when the user asks for details. Keep any qualifications that affect the answer.
   Copy the supplied citation, including its article title and relative target,
   onto each factual line. Send that draft to the printed
   `--verify-agent-answer` command from the same project, using inline input on POSIX.
   On success, immediately deliver the exact verified draft and end the turn.
   If verification returns an `answer` field with corrected links, deliver it verbatim.
   Correct and resubmit one draft only when `retry_allowed` is true. Otherwise report
   the evidence gap and end the turn. The verifier
   handles any requested `--file-back`. Query completion requires no compilation,
   lint, worklist checks, memory writes, or follow-up tool calls.

Use `python` or `py -3` if those are the host's available Python launchers.
Normal lookup uses the query output as its only reference. Put any requested query
flags before `--`. For formats, retrieval diagnostics, or standalone model mode,
read the query reference below.

## Default compile workflow

用户给了文件、代码仓库或文章并要求编译、入库时，直接在目标 Wiki 项目中运行
`python3 "/absolute/path/to/llm-wiki-skill/scripts/compile_v2.py" "<source>" --mode auto`。
普通文章由当前 Agent 继续完成编译，结构化法规可直接在本地发布。整个默认流程无需单独的模型 API
或 Key，无需弹出模式选择，也无需先检查模型配置。只有用户明确要求使用独立模型 API 时才指定
`--mode llm`。编译结果给出 `published_revision` 即已验证并发布，返回工作单时按编译说明继续执行。

含代码和文档的目录走同一个父工作单。先完成项目代码工作单，再逐份完成文档工作单；所有子任务都完成后，
运行 `compile_todo.py verify` 校验**父工作单**。只有父工作单返回 `coverage_complete: true` 才能报告整目录编译完成，
并同时报告 `relationships` 中的代码关系和文档关系数量。子任务的发布结果只说明该项已发布。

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
