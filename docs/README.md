# 文档导航

第一次使用，直接从[本地运行](local-run.md)开始。想了解项目用途和最短演示流程，先看[项目 README](../README.md)。

## 按你要做的事找入口

| 你想做什么 | 从这里开始 | 需要时继续看 |
| --- | --- | --- |
| 跑起来，上传并检索 PDF | [本地运行](local-run.md) | [界面指南](retrieval-ui.md) |
| 理解一次问答怎样完成 | [第一遍：跟读一次问答](answering-walkthrough.md) | [架构](architecture.md) · [第二遍：进阶参考](answering-reference.md) |
| 调用或修改 HTTP 接口 | [API](api.md) | 下方对应的专项契约 |
| 试工具调用、连续追问或双 PDF 比较 | [只读工具与 Agent](read-only-agent.md) | [本地连续对话](local-conversations.md) · [PDF 对比](pdf-comparison.md) |
| 跑测试，判断结果能说明什么 | [测试环境](test-environment.md) | [评测目录](../evaluation/README.md) · [离线检索诊断](offline-evaluation.md) |
| 查已有验证和后续工作 | [状态与历史验证](current-status.md) | [路线图](ROADMAP.md) |

## 修改功能或排查问题

下面这些文档负责具体行为。历史记录里的字段和状态可能已经变化，改代码时以对应专项文档及代码为准。

- **问答与模型**：[固定 RAG 的一次补查](fixed-retry.md)、[只读工具与 Agent](read-only-agent.md)、[本地连续对话](local-conversations.md)、[PDF 对比](pdf-comparison.md)。供应商预设的历史依据见[供应商准备快照](provider-preparation.md)，价格和可用性不是实时信息。
- **存储与索引**：[数据库](database.md)说明表、索引和事务；[索引任务](indexing-jobs.md)说明 CLI/HTTP 队列、worker 与持久导入；[删除契约](document-deletion.md)说明删除顺序、失败恢复和清理范围。
- **定位问题**：[查询追踪](query-tracing.md)说明本地诊断与导出；HTTP 字段、状态和错误集中在 [API](api.md)。
- **实验性备份与恢复**：依次读[快照捕获](snapshot-capture.md)、[清单核验](snapshot-verify.md)、[恢复语义审查](recovery-audit.md)。这些工具不自动包含会话库，核验通过也不等于已经证明可安全恢复。
- **准备发布**：[发布边界](../PUBLISHING.md)列出可入库文件与必须排除的数据。

旧 `LOCAL_SIMPLIFICATION` 和三份 `phase-five-*` 文档保留兼容入口及旧锚点；内容已合并，新文档请链接上述专项入口。

## 学习材料

[手写导入练习](ingestion.md)保留个人代码和未勾选项。服务里已经实现某项功能，不等于个人练习也已完成。练习引用的 `../../../ai-engineering/...` 教材位于仓库之外，在其他机器上需另行准备。

[第一遍：跟读一次问答](answering-walkthrough.md)从一条请求入手；第二遍查分支、预算和边界时，再看[进阶参考](answering-reference.md)。两篇按标明的代码基准讲解，并把历史验证另行标注。未随仓库发布的 v7 引用接力任务、提示和个人笔记应按当时版本阅读，旧行号与前端位置未必适用于现在；不要据此代填个人笔记或练习。

## 怎样读历史记录

公开仓库保留了部分历史验证摘要，原始证据包、历史索引、逐项文档清点和个人核验表未发布。找不到原产物时，只能把摘要当作带日期和范围的既有记录，不能声称已独立复核。AI 草拟或来源检查也不能替代人工标签，审核人和审核时间应保留原状。

需要判断一项能力是否适合使用时，先查[状态记录](current-status.md)中的验证范围，再读对应专项文档。历史批次的“当前”“本轮”和通过数只属于当时版本，不代表此刻服务或测试的状态。
