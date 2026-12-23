# 知识库横向评测

| 题库 | 固定规模 | 检索范围 | 主要指标 |
|---|---:|---|---|
| SAG / MuSiQue | 1,000 题，11,656 段 | 全语料 | 首次回答正确率、逐条引用支持率、证据充分率、一次完整答对率 |
| SAG / 2WikiMultiHopQA | 1,000 题，6,119 段 | 全语料 | 同上 |
| SAG / HotpotQA | 1,000 题，9,811 段 | 全语料 | 同上 |
| PageIndex OSS | 62 题，34 份 PDF，1,945 页 | 每题限定其指定 PDF | 页级证据召回、语义等价率、耗时 |
| FDE 实际对话 | 8 题 | FDE 项目 | 完整答复耗时、事实覆盖、引用与核验正文一致性 |

## 首次作答与原文支持度

以第一次交付给用户的答案为准。主指标按问题计，缺少回答、无效输出和失败仍计入总题数。
检索召回、标准段落覆盖和路径长度只用来定位问题，不作为答对的必要条件。

- **首次回答正确率**按标准答案、别名和语义等价判断，独立于引用。
- **逐条引用支持率**按实际引用的不同句子编号计。要求原文位置与文字一致，并支持所述结论或其必要前提。另报空答数，避免少答导致引用率虚高。
- **证据充分率**按全部问题计。实际引用的内容需要联合证明回答所需的全部事实、关系、条件和比较。一篇文档可以独立通过。
- **一次完整答对率**要求同一题的首次回答正确、至少有一条引用、全部引用有效且支持回答、证据充分。
- **实际对话**还需对照链接中的原文和最终消息，检查是否真的回应了所有诉求。关键词、路径和正文逐字校验是独立检查，不能取代内容判读。

在单独的目录中保存 `benchmark_wiki_native.py --event-join` 的三份结果，按数据集命名为
`musique.json`、`2wikimultihopqa.json`、`hotpotqa.json`。这些文件需包含固定 SAG2 参考排名。
以下命令先生成首次答复，再核验每条引用并输出同题对照报告。答题端仅接收问题和按句编号的原文，
评审端只能看到该问题、给定参考答案、待评回答及其引用。两次调用使用独立会话。首次响应保存在
`.first` 文件中，若判卷中断，重跑同一命令会复用已有首次答复。评测目录应位于知识库外。

```sh
base=.benchmarks/knowledge
frozen="$base/frozen-retrieval"
out="$base/first-answer"
python3 scripts/benchmark_first_answer.py --data "$base/sag" --reference "$base/SAG-Benchmark" \
  --frozen "$frozen" --out "$out" --per-set 30 --workers 4
python3 scripts/benchmark_answer_report.py --data "$base/sag" --reference "$base/SAG-Benchmark" \
  --frozen "$frozen" --out "$out"
```

默认使用已登录的 Codex 标准档，按题号固定哈希顺序每库抽 30 题。全量为每库 1,000 题、
两边共 6,000 份首次回答，还需独立判卷。会消耗模型额度。可选 `--backend configured`
使用项目中已确认的模型连接，按服务商计费。读者模型和评审模型相同时可能有共同偏误。
双边共用生成器的结果须注明归档检索来源和模型，不能归为 SAG2 官方生成成绩。
预编译的影响通过冻结的检索顺序体现，原文支持度按实际引用判断。对话端到端结果单独列出。

### 已交付对话的独立判卷

`benchmark_dialogue_review.py` 读取正常对话入口保存的整组结果，不重新作答。
`--project` 指向已有原文的项目根目录，`--cases` 与对话复测使用同一份题目文件。
每个原文链接按引用位置独立核查，重复引用同一个文件也要逐次证明邻近的主张。
只有链接在该项目已发布的原文目录内，才会把对应全文交给已登录的标准档 Codex 判卷。
判卷输出保存原文指纹、支持性判断、原句摘录和字符偏移。要复核历史答复，应使用当时的原文快照。

```sh
python3 scripts/benchmark_dialogue_review.py --project "$project" \
  --run "$out/fde-normal.json" --cases evals/knowledge_benchmarks/fde.jsonl \
  --output "$out/fde-review.json"
```

一篇文档可以完整包含应答事实，但交付正文仍可能没有明确回答问题。此时证据充分、回答不完整，
一次完整答对计为失败。文件级判卷与公开短答的句子级判卷分别报告。

## SAG

[`sag.json`](sag.json) 固定了原始数据版本、数据校验和、SAG2 归档结果与原版 SAG
论文参考分数。数据和外部项目下载到 `.benchmarks/`，使用仅读取本地数据的评测。

```sh
python scripts/benchmark_knowledge.py prepare-sag .benchmarks/knowledge/sag
git clone https://github.com/Zleap-AI/SAG-Benchmark.git .benchmarks/knowledge/SAG-Benchmark
git -C .benchmarks/knowledge/SAG-Benchmark checkout bb7f82751ba1576219f9d9ebd021128603d130c3
for dataset in musique 2wikimultihopqa hotpotqa; do
  python scripts/benchmark_knowledge.py sag .benchmarks/knowledge/sag \
    --dataset "$dataset" --reference .benchmarks/knowledge/SAG-Benchmark \
    --output ".benchmarks/knowledge/$dataset-report.json"
done
```

两个本地分支共用一个内存 FTS5 索引。`wiki_bm25` 只执行第一轮检索，
`wiki_local_expansion` 增加按问点或专名的一轮补查。这里使用正式入口使用的分词策略，
其英文专名扩展用于受控对照。该表反映候选证据的召回，生产链路还要处理权限、版本和答复校验。

`--reference` 校验固定版本中 SAG2 和 Agentic SAG2 的逐题文件哈希，按题目 ID 对齐，
分别重新计算 Recall@K 和 AllEvidence@K，并逐项比对公开指标。两组均为归档排名，
不参与本地检索和本机耗时统计。
可用 `--external NAME=PATH` 导入原版 SAG、SAG2 或其他系统在这批题上新跑的
`search_results.json` 或 JSONL。每条记录包含 `dataset_sample_id`（或 `id`）和
`retrieved_docs`，段落格式为 `标题\n正文`。可提供 `question`、`error`，以及实测的
`retrieval_latency_ms`。缺失题计入错误和零召回。`--limit` 用于固定的前 N 题冒烟验证，
论文的全量参考分数只显示在 1,000 题运行中。运行原版 SAG 或新运行 SAG2，按各自上游文档
配置模型、向量接口或 JEV。导入归档结果与本地基线无需模型密钥。

运行 `benchmark_wiki_native.py` 时，同一语料由 llm-wiki 的原文入库和正式索引流程处理。
Wiki 按原文标题分组，段落编号可逆映射到评测证据 ID。它可同时测生产 SQLite 索引和
`multi_hop_search`。增加 `--event-join` 可重建事件索引并测量包含跨文档关系补查的
`source_candidates`，结果列为 `llm_wiki_event_join`。省略 `--hybrid-limit`
可单独比较本地索引与事件检索。所有路径都从原题出发，答案键只用于评分。

```sh
for dataset in musique 2wikimultihopqa hotpotqa; do
  python scripts/benchmark_wiki_native.py .benchmarks/knowledge/sag "$dataset" \
    --wiki ".benchmarks/knowledge/native-$dataset" \
    --reference .benchmarks/knowledge/SAG-Benchmark \
    --hybrid-limit 1000 --hybrid-jobs 4 \
    --output ".benchmarks/knowledge/native-$dataset-full.json"
done
```

并行跑完整题集时适合比较召回和证据覆盖。用 `--hybrid-limit 100 --hybrid-jobs 1`
做单进程耗时抽样时，三方都按等间距从固定题序取同一组题。

## PageIndex OSS

```sh
git clone https://github.com/VectifyAI/PageIndex-OSS-Benchmark.git .benchmarks/knowledge/pageindex
git -C .benchmarks/knowledge/pageindex checkout ad4c0b92970a6f4801f09ff2e647389e8f5874fa
python scripts/benchmark_knowledge.py pageindex .benchmarks/knowledge/pageindex \
  --answers llm-wiki-sep=evals/pageindex_oss_results/predictions-lossless-v5-2026-09-19.configured-judged.json \
  --output .benchmarks/knowledge/pageindex-report.json
```

检索实验使用 `pdftotext` 读取原生文本层，为每份 PDF 单独建索引，以官方证据页为参考。
每份 PDF 的校验和、页数和查询范围均参与校验。官方 PageIndex 发布的 `results.json`
作为完整回答的参考数据随报告列出。用 `--answers NAME=PATH` 可重复导入各引擎的已评分结果，
通过 `doc_id + question` 和参考答案校验对齐。完整答复复刻和官方裁判的命令见
[PageIndex OSS 复刻流程](../PAGEINDEX_OSS_BENCHMARK.md)。真正对比两个引擎的完整答复时，
应使用相同的题目、回答模型、裁判、并发数和计时范围。公开报告缺少的耗时在输出中保留为空。

## FDE 正常对话

```sh
python scripts/benchmark_wiki_dialogue.py /path/to/FDE-project \
  --output .benchmarks/knowledge/fde-dialogue.json
```

用现有登录启动临时 Codex 对话，发送不带技能标签的原问题，计到完整正文事件。计时含命令、
检索、校验和模型输出，跳过预热。引用指向真实项目文件，正文要与核验器的输出一致。
`--only fde-08` 可测单题。10 秒用于统计，查询继续到交付。结果文件包含项目原文和源路径，
请留在本地评测目录。

## 本轮公共题实测

以下是同机顺序检索的结果。耗时只覆盖检索到候选排序，P95 使用最近秩计算。
SAG2 的参考列来自公开预测复算。

| 题库 | BM25 R@10 | 本地补查 R@10 | 本地补查 AE@10 | 本地补查 P95 | SAG2 R@10 |
|---|---:|---:|---:|---:|---:|
| MuSiQue | 55.21% | 61.29% | 31.50% | 13.32 ms | 86.62% |
| 2WikiMultiHopQA | 71.50% | 84.82% | 64.60% | 5.18 ms | 97.42% |
| HotpotQA | 86.65% | 90.10% | 81.50% | 10.90 ms | 99.00% |
| PageIndex OSS | 77.73% | 77.73% | 72.58% | 0.67 ms | — |

PageIndex OSS 还成功对齐仓库已有的 62 条完整答复和语义评分记录。该归档由
`deepseek-v4-flash` 配置完成，和 PageIndex 官方的模型及裁判配置存在差异。

FDE 正常对话使用 `gpt-6.2-sol` high，8 条正文与核验结果一致，共 9 处引用有效。
完整正文耗时 5.63–10.50 秒，7 条低于 10 秒。新增的移交阶梯题耗时 8.53 秒。
同一条题的热态本地探针中，取证和判断的中位耗时从 3.25 毫秒增至 5.80 毫秒，
取得首轮短名单缺失的第 17 章和三个可直接核验的阶段。
