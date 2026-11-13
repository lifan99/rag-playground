# 当前架构与数据流

本文维护代码结构与运行契约；验证结果见[当前状态](current-status.md)，未来范围见[路线图](ROADMAP.md)，字段与错误码见[API](api.md)。项目面向 Linux/WSL 的本机单用户演示，默认只监听 loopback。

## 四条请求路径

| 路径 | 实际编排与证据边界 |
| --- | --- |
| 原文检索 `/search` | 项目检索代码直接读取当前索引，返回本地证据，不调用生成模型 |
| 默认固定 RAG `/ask` | `answering.answer_question` 自编排检索、预算、一次模型请求、结构和引用校验 |
| Tools / Agent `/ask` | `retrieval/tool_loop.py` 通过 LangChain `create_agent` 执行模型与只读工具路由，沿用项目 `ModelClient` |
| PDF 对比 `/compare` | `comparison.py` 按问题分别检索两个固定文档 ID，再作一次有预算的生成；不走 Agent，不发历史或第三篇文档 |

```text
文字 PDF → documents/records.py → processing.py → 页文本和来源身份
        → retrieval/index.py → 当前 SQLite 索引
问题与范围 → retrieval/search.py → 本轮证据
          → answering.py（固定 RAG / 框架工具分支）
          → context / ModelClient / generation → 引用校验 → 页面
比较问题 → comparison.py → A/B 分别检索 → 双侧预算与引用校验 → 比较表
```

框架使用范围明确：默认固定 RAG、PDF 解析和索引、检索、双文档比较并未迁移为 LangChain RAG 链。工具模式使用 LangChain；`conversations.py` 使用 LangGraph `AsyncSqliteSaver` 保存**已提交**历史。运行中的 Agent 图状态只在内存；恢复对话不自动重发模型请求或继续执行工具。框架替换的讨论不等于代码已经完成迁移。

## 索引操作

单活动索引保存在 SQLite：`chunks` 同存块、词项、可选 float32 向量及摘要，`chunks_fts` 是 FTS5 索引，`index_metadata` 记录一份当前配置。默认 TF 词法、900 字符/120 重叠，不跨物理页；显式查询模式为 `lexical / dense / hybrid`，省略时 lexical。dense 为本地 BGE exact 检索，hybrid 使用 RRF；模型准备好与向量索引准备好是两件事。

`POST /documents/{id}/index` 只重新切分指定文档并保留其他合格文档的块，但提交替换当前词法快照并清空全部向量。`POST /retrieval/index` 显式准备向量，一次构建、校验、提交。失败不自动重试，也不静默把 dense/hybrid 改成 lexical。

停服后可用 `python -m rag_app.cli --root /path/to/data rebuild` 重建；`--vectors --model-dir /path/to/local-model` 显式向量化，`--token-split` 选择已安装的切分器。`status` 会初始化 schema，不是对旧库的纯只读取证。CLI 与网站共用 `.local-service.lock`。

没有多代发布、活动指针、独立 build/verify/publish 或 Milvus 主链。`index_id` 标识当前提交快照，不能用于重新发布历史版本；局部切分配置不同时明确标记 `mixed-per-document`。块、FTS、向量、配置及文档就绪状态在同一事务提交，失败保留最后提交结果。

## 数据、会话与删除

| 存储 | 职责 |
| --- | --- |
| `knowledge.sqlite3` 与 `originals/` | 文档、物理页、来源身份、当前索引、删除墓碑；可选上传回执在主库 |
| `jobs.sqlite3` | 可选词法任务队列；跨库不保证原子提交 |
| 查询轨迹库 | 本地诊断与导出；不决定证据是否合法，不是官方评测器 |
| `conversations.sqlite3` | 浏览器归属的已提交对话快照，不保存执行中的 Agent 状态 |
| 进程内模型会话 | 短期配置与凭据；服务重启清除，不随聊天恢复 |

浏览器 cookie 只隔离本机对话归属，不是身份认证、多租户或账户 ACL。历史只作有界追问背景，每轮重新检索、重新建立引用池。具体裁剪、来源失效和恢复行为见[本地连续对话](local-conversations.md)；工具预算、工具范围及停止规则只在[只读工具与 Agent](read-only-agent.md)维护。

删除先在主库提交墓碑并撤下正文/索引，再清理关联 trace、会话内容和原件，最终标记 complete；失败保留 pending，启动继续已接受的清理。晚到结果不得复活来源。当前语义与失败边界见[删除契约](document-deletion.md)。

## 后台任务与恢复边界

默认上传解析及索引由同步流程完成；可显式开启单 worker 后台词法索引，进一步开启持久导入回执。统一操作、重试、锁、投递与两库边界见[索引任务](indexing-jobs.md)，API 字段仍归 [API 主文档](api.md)。

快照捕获、字节清单核验与恢复语义检查是三个不同工具，均不能证明旧快照包含最新删除事实；没有自动灾备切换。既有知识库快照不自动包含聊天库。见[捕获](snapshot-capture.md)、[清单核验](snapshot-verify.md)、[恢复检查](recovery-audit.md)。

## 阅读代码与历史迁移

先读 `api.py` 的请求类型与路由，再沿 `documents/records.py → processing.py → retrieval/index.py → search.py → documents/evidence.py` 跟一份 PDF；问答从[固定 RAG 讲解](answering-walkthrough.md)进入。前端由 `web/assets/app.js` 组织 `questions.js`、`documents.js`、模型设置与操作状态模块。

旧 `evaluation/compare_phase_two.py`、`freeze_phase_two.py`、`phase_three.py` 及旧 embedding/Milvus 实验保留，用当时依赖和源码复现，不作为当前主链验收。原单活动索引说明已合并到本文，旧路径保留兼容入口；历史原文与处理清单见历史索引（本地资料未发布）和文档清点（本地资料未发布）。
