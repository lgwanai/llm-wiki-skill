# 无向量事件检索验证

本次在既有 llm-wiki 上实现 SQLite 事件与实体联接。解析输出可回放的句子、列表项和表格行，别名从标题或明确归属的正文提取。查询用词面匹配与实体定位生成起点，以 SQL 查询推进关联事件，最终引用回到有效版本原文。已停止的向量试验未进入本次评测和对话入口。每轮先冻结代码，再用相同的公开语料和题目验证，且未把参考答案用于索引或排名。[实现与运行方式](STRUCTURED-EVENT-RETRIEVAL.md)

## 与 SAG 的对照

每套 1,000 题，沿用相同原文。R@10 是前十条证据召回率，AE@10 是前十条涵盖某题全部必要证据的比例。SAG 分数来自论文，SAG2 分数用公开逐题候选重算。两者的服务耗时未在本机复测。[SAG 论文实验](https://arxiv.org/html/2606.15971v2#A4) · [SAG2 评测](https://github.com/Zleap-AI/SAG-Benchmark)

| 固定题集 | 重构前 R@10 / AE@10 | 首版无向量 R@10 / AE@10 | 最终版 R@10 / AE@10 | SAG 论文 R@10 | SAG2 R@10 / AE@10 |
|---|---:|---:|---:|---:|---:|
| MuSiQue | 52.97% / 17.20% | 63.81% / 30.60% | 64.17% / 31.20% | 83.37% | 86.62% / 69.50% |
| 2WikiMultiHopQA | 69.85% / 39.70% | 89.48% / 74.90% | 92.08% / 81.00% | 93.57% | 97.43% / 93.10% |
| HotpotQA | 78.45% / 59.80% | 93.55% / 87.70% | 94.10% / 88.80% | 97.70% | 99.00% / 98.10% |

加深联接和关系类型加分两轮实验的整体收益很小。最终版采用第二轮的事件排序，保留同一段原文中的相邻关联事件，并让既有确定性答案优先进入引用校验。最终版三套题各 1,000 道均无执行错误，逐题候选顺序与第二轮一致。检索 P95 为 41–80 毫秒，计时到候选返回为止。[最终 MuSiQue](../.benchmarks/knowledge/event-join-final-musique.json) · [最终 2Wiki](../.benchmarks/knowledge/event-join-final-2wikimultihopqa.json) · [最终 HotpotQA](../.benchmarks/knowledge/event-join-final-hotpotqa.json) · [实现指纹](../.benchmarks/knowledge/event-join-final.sha256)

扩大第二版的候选池到 40 条后，MuSiQue 的候选召回为 80.84%，2Wiki 为 96.88%，HotpotQA 为 98.50%。MuSiQue 的候选召回仍低于 SAG 直接交付的前十条召回率。该数据表明继续调整最后的排序不足以补齐长链路证据，还需要改善跨段落的关系提取与实体消歧。[MuSiQue 候选诊断](../.benchmarks/knowledge/event-join-v2-musique-candidate-ceiling.json) · [2Wiki 候选诊断](../.benchmarks/knowledge/event-join-v2-2wikimultihopqa-candidate-ceiling.json) · [HotpotQA 候选诊断](../.benchmarks/knowledge/event-join-v2-hotpotqa-candidate-ceiling.json)

## 原文与工作流验证

FDE 库从已发布原文建立 634 个引用位置、63,317 个事件和 2,420 个实体，耗时 3.96 秒。原文更新后旧索引停止服务，查询回退到已有检索。重建后重新使用事件联接。直接表格与高确定性事实优先走既有校验流程。

验证覆盖段落切分、表格上下文、已知别名的归属、跨文档联接、生效版本替换，以及普通检索输出的原文字符范围。全量 pytest 为 560 通过、10 失败、4 报错。失败与报错均依赖上一轮移除的规则答案接口和旧消融测试。[完整测试日志](../.benchmarks/knowledge/event-join-final-pytest.log)

## 正常对话端到端验证

从 Codex 正常提交八条 FDE 问题，沿用同一宿主与事实、引用校验。最终版 7 条通过，6 条在 10 秒内通过。通过校验的最慢一条用时 10.71 秒。长尾请求在 25.04 秒交付，引用校验未通过。查询超过 10 秒时继续执行。最终版与结构块重构的通过数相同，长尾单次测量从 42.80 秒缩短到 25.04 秒。检索端的毫秒耗时和此处完整交付时间衡量的是两个阶段。[最终对话逐题记录](../.benchmarks/knowledge/event-join-final-fde-dialogue.json) · [上一轮对话验证](NATIVE-EVIDENCE-VALIDATION.md)
