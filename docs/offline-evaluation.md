> 当前公开诊断入口是 `evaluation/run.py`，已适配单活动索引。阶段二/三的旧比较脚本和冻结成绩仅作历史复现，见[单活动索引说明](architecture.md)。本次同步未重跑或改写历史成绩；AI 来源核对不算人工 span 验收。

# 固定离线检索诊断

此入口只测本地检索，不调用 /ask、LLM、embedding 或 judge，不承接生成评分。后来完成的有限公开 CRUD 子集结果见[当前状态](current-status.md)，不与本检索诊断混为一组。

数据集 `sqlite-technical-diagnostic/1` 包含 3 份 SQLite 官方 public-domain 文档节选排版的 ASCII PDF，共 12 页、16 题：12 道有证据题、2 道语料外题、2 道无有效词项题。它不是官方原版 PDF，不代表复杂版式质量，也不是留出集。

题目、事实组与 span 标签由 OpenAI Codex（AI）编写并逐段核对来源，状态为 `ai_authored_source_checked`，尚不称独立人工真值。fixture manifest 记录官方 URL、下载日期、原文哈希、许可、节选规则、PDF/页文本/问题/qrels 哈希。来源：<https://www.sqlite.org/lang_transaction.html>、<https://www.sqlite.org/wal.html>、<https://www.sqlite.org/foreignkeys.html>；许可：<https://www.sqlite.org/copyright.html>。

## 运行

在项目根目录使用现有运行环境执行检索，再用独立指标环境评分；每次输出必须是不存在的新目录。

```bash
RAG_ENABLE_GENERATION=0 .venv/bin/python -m evaluation.run \
  --fixture evaluation/fixtures/sqlite_technical_v1 --out /tmp/rag-eval-RUN_ID
.venv/bin/python -m evaluation.metrics --run /tmp/rag-eval-RUN_ID --backend reference
.venv-eval/bin/python -m evaluation.metrics --run /tmp/rag-eval-RUN_ID --backend llamaindex
```

run 自建临时 Store，不接受真实库路径；导入固定 UUID 仅在评测上下文 patch，不增加生产指定 ID 接口。全块清单与冻结 qrels 先对照，再调用真实 `rag_app.retrieval.search.search`。

输出目录含公开 fixture 副本、`run.json`、`questions.jsonl`、`candidates.jsonl`；各 backend 分别保存逐题 metrics 与 summary，不覆盖已有结果。run 记录代码/配置/版本与终态，backend summary 记录实际库版本；问题记录的 metrics 留空，实际分数在对应 backend 文件，避免混用。

`.venv-eval` 使用已批准安装的 `llama-index-core==0.14.25`，锁文件为 `evaluation/requirements-llamaindex.lock`，对应 Python 3.12/Linux wheel 解析清单；生产 requirements 没有增加依赖。不创建 RetrieverEvaluator、Settings.llm 或索引。离线进程全程阻止网络；urllib3 导入时会做 IPv6 bind 能力探测，指标导入上下文仅暂时将 socket.has_ipv6 设为 false 避免这次无关探测，随后恢复，guard 不放行任何连接。

## 口径与复查

分别报告原始 candidate@5/30、过滤后 selected@5，排名单位均为块。Hit 是任一相关块命中；逐题 RR 是首相关块的倒数名次，均值才叫 MRR。needed_span_coverage 要求同文档 revision/物理页的块区间并集完整覆盖事实组中任一 alternative；all_required 表示全部组覆盖。W01/W03 各有两个必要事实，Hit 不等于完整证据。

手算 `[X,A,B,C]` 中 X 无关，A/C 支持 G1，B 支持 G2：K=2 得 Hit=1、RR=1/2、coverage=1/2、all_required=0；K=3 得 1、1/2、1、1。实际复查可从 questions 的 question_id 找 candidates，按 identity 定位 fixture 页，再核对页切片、required_groups、相关 UID 与排名；查看对应 metrics 的三个维度。

有证据题合法空候选按项目规则计零，LlamaIndex 路径标 `project_empty_result_rule`，不声称是库返回零。非空分标 `llamaindex_0.14.25`；reference 分标 `reference_not_llamaindex`，没有 fallback。N/C 类指标为 null，另核对 outcome。空 gold 仅允许 N/C；未知/重复 UID、坏 hash/span/qrels、缺题或异常 trace 都失败，不去重、不补题、不吞成零。检索失败汇总为 partial，保留 12 题分母，不用成功子集均分冒充完整运行。

冻结诊断结果只证明这组可追溯资料的本地闭环；不代表真实生成质量、独立留出成绩或官方 CRUD 分数。

当前 run 的检索配置与 trace 共用实际模式描述。受控 FixtureError 增加 error_reason；意外异常只在 stderr 输出类型及项目相对代码位置，不输出异常正文、局部变量或外部绝对路径。CLI/逐题失败状态与评分分母不变；两类输出均不得将失败当空结果或成功。历史运行文件和成绩不覆盖。


## 第四阶段生成评测适配（2026-11-02 历史说明）

`evaluation/phase_four.py` 单独承接六类官方任务、窄模型调用和逐指标观测；不改本页历史检索评测。`python -m evaluation.phase_four --offline-demo --output /tmp/rag-phase-four-demo` 只生成六条合成台账，不运行官方指标、不请求模型。原时点用法、固定源码与依赖缺项见工程记录（本地资料未发布）；这些缺项不是后来所有运行环境的现状。当前结果与方法分层见[评测目录](../evaluation/README.md)。


历史 v9 事件台账说明：发起前 started，结束或取消追加同一 (sample_id, attempt_no) 的 finished；统计按尝试而非日志行数。取消传播、费用 unknown；仅 started 的记录也不自动重发。静态价格配置在批次调用前验证，错误不会吞掉已生成回答。
