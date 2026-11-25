# 索引任务与持久导入

本文统一维护离线 CLI、可选 HTTP 后台索引和持久导入的操作契约。默认仍是同步上传解析与索引；HTTP 字段、错误码和分页只在 [API](api.md)维护。历史测试与应用回执见历史索引（本地资料未发布），不从本文推断服务当前是否运行。

- 还没决定怎么运行：从[运行方式](#选择运行方式)选起。
- 请求发出后没收到响应：先核对[任务回执](#任务回执与公共状态机)或[持久导入回执](#持久导入回执)，不要换 ID 自动重发。
- 要停服运行队列：看[离线 CLI](#离线-cli)及[所有权边界](#所有权跨库与删除边界)。

## 选择运行方式

| 方式 | 入口 | 上传解析与入队责任 |
| --- | --- | --- |
| 默认同步 | `run_local.py` | 浏览器上传成功后独立请求同步索引 |
| HTTP 后台索引 | 加 `--background-jobs` | 上传和解析仍同步；浏览器取得文档 ID 后独立入队 |
| 持久导入 | 再加 `--durable-imports` | 同步解析完成时，在主库原子保存解析结果和索引意图；同一 worker 投递任务 |
| 离线 CLI | `python -m rag_app.jobs` | 显式入队、显式运行有界 worker，不创建 daemon |

`--durable-imports` 必须同时开启 `--background-jobs`。以下是另建临时目录的运行示例，不表示本次执行：

```bash
.venv/bin/python run_local.py --background-jobs --durable-imports   --port 8766 --data-dir /tmp/zhiyuan-import-check
```

HTTP 任务固定单文档、900/120 切块和最多 3 次执行。同步索引、后台索引与持久导入都沿用执行时的活动词法模式，首次建库默认 TF。单文档重建只重新切分和分词选中的文档，保留其他合格文档已有的块和词项。提交仍替换整个快照并清空全部向量，之后需显式准备 dense/hybrid 索引。

仅开启后台索引时，解析完成到浏览器入队之间关页，可能只留下“已解析、未索引”；重新打开后从列表显式建立索引，没有自动补提交。持久导入减少这段意图丢失窗口，但上传解析仍同步，也没有跨库原子事务。

## 任务回执与公共状态机

`jobs.sqlite3` 只保存任务、无正文的参数/结果和固定错误码，不存原文或凭据。浏览器提交前生成 `request_id`，规范化 UUID 就是该索引任务 `job_id`；同 ID 同参数返回原任务当前记录，不同参数返回冲突，不同 ID 不按文档去重。202 表示取得记录，不保证仍 queued 或索引已就绪。

| 状态 | 操作与含义 |
| --- | --- |
| queued | 等待领取，可以取消；取消不删 PDF、解析页或当前索引 |
| running | 在 `BEGIN IMMEDIATE` 内领取，增加 attempts 并取得内部 claim_token；不能取消或强杀 |
| succeeded | 本次完成记录，仍需核对当前文档和索引 |
| failed | 排除原因后，在次数限制内显式重试 |
| interrupted | 上次执行结果未确认，可能已经提交；先核对再决定重试 |
| cancelled | 排队已取消，不能原地重试 |

### 次数、重启与未知结果

数据库唯一约束只允许一行 running；完成写入校验 claim_token，旧 token 不覆盖后来结果。下一次 worker 成功取得进程锁后才把遗留 running 标为 interrupted，保留 attempts，不自动重跑。失败、中断、成功、取消和达到次数上限的语义不混用；只有 failed/interrupted 且未耗尽上限可显式 retry。

仅在重建尚未开始、门禁返回 `DOCUMENT_BUSY` 时，worker 重新排队并退还本次次数；这不是失败后的自动重试。HTTP 最多 3 次，CLI enqueue 可显式设 1–5 次。

入队响应丢失先按原 UUID 查询，必要时明确用原 ID 重放。取消/重试没有独立操作幂等键，响应丢失先核对，刷新不会自动重发写请求。worker 领取或完成写入不确定时停止；新入队及重试拒绝，查询、排队取消和已有回执重放仍可用。

## 离线 CLI

先停服务并确认词法重建影响，再运行 worker：

```bash
.venv/bin/python -m rag_app.jobs --root data enqueue --max-attempts 3
.venv/bin/python -m rag_app.jobs --root data enqueue --document 文档UUID
.venv/bin/python -m rag_app.jobs --root data list
.venv/bin/python -m rag_app.jobs --root data work --max-jobs 1
.venv/bin/python -m rag_app.jobs --root data cancel 任务ID
.venv/bin/python -m rag_app.jobs --root data retry 任务ID
```

`--document` 可重复；`--max-jobs` 范围 1–100。enqueue 只保存意图，不执行重建；运行时读取当时文档，不冻结入队时的库。无范围任务可能包含后来新增文档；已删除或删除待完成的指定文档失败，无范围任务排除它们，不复活原文。

省略 `--lexical` 时，重建沿用当前索引的词法模式。要更改全库模式，去掉 `--document` 并显式指定 `--lexical`，如 `python -m rag_app.cli --root data rebuild --lexical tf_technical`。指定文档的重建若请求与活动模式不一致，返回 `LEXICAL_MODE_REQUIRES_FULL_REBUILD`。升级前已持久化的 v1 离线任务仍按旧回执记录的词法模式执行。旧 HTTP 任务沿用执行时的活动模式，原 UUID、尝试次数和重放记录保留。

所有队列 CLI 入口会创建缺失的表，`list` 不是对未知目录的纯只读取证。work 成功或无任务退出 0，有失败退出 1；非法状态迁移也退出 1。payload 损坏仍被领取并计一次失败，报告 `JOB_PAYLOAD_INVALID`，不回显坏 JSON，不阻塞后续任务；这不是 SQLite 文件修复。

`elapsed_s` 是本次执行耗时；`peak_rss_kib` 是 Linux 进程自启动以来 RSS 高水位，不是单任务增量峰值。retry 清除上一尝试的结果、错误与资源摘要，但保留累计 attempts；没有每次尝试的独立历史明细。

## 持久导入回执

`POST /document-imports` 使用文件与预先生成的请求 UUID。服务端固定该请求的文档 UUID 和任务 UUID；任务 ID 与上传请求 ID 不同。第一次接收时 received 文档和 receiving 回执一起保留，只有成功保留请求的调用才解析；解析成功时，页/证据/parsed 状态与 pending 索引意图在同一 `knowledge.sqlite3` 事务中提交。

两种 HTTP 入口的 ID 不要混用：

| 入口 | ID 关系 |
| --- | --- |
| `/documents/{document_id}/index-jobs` | 客户端 `request_id` 规范化后就是 `job_id`；文档已经存在 |
| `/document-imports` | 上传 `request_id`、文档 UUID、任务 UUID 各有职责；服务端固定后两者，任务 ID 不等于上传请求 ID |

回执表示有可核对的记录，不表示索引可用。页面区分解析中、解析失败、待投递、投递未确认与已接受；最终查任务状态、文档 `queryable` 和 `/retrieval/status`。

响应丢失先 GET 核对。若原请求不存在，保留 UUID，由用户重新选择同一文件、来源、版本和文件名手动核对；字节或这些字段不一致返回冲突，不覆盖文档。解析失败或进程中断不会自动重新解析，重复请求返回原记录；重新导入须明确发起新请求。提交不确定时先核对，不能因客户端收到异常便删除可能已提交的原件。

### 投递、重启与显式确认

同进程中新提交的 pending 意图由 worker 有界投递：主库先改 publishing，再向独立任务库写固定 ID，最后确认结果。两个 SQLite 文件没有跨库原子事务。

重启不盲目补发旧 pending/publishing；先查固定任务 ID。参数一致时返回其当前记录，找不到则保留不确定，等待用户核对和显式确认。曾发布却丢失任务历史的记录禁止继续投递，缺回执不能证明从未运行。

`POST /upload-requests/{request_id}/dispatch` 要求 `{"confirm_uncertain":true}`，仅确认同一固定任务的交付，不重试执行；已有 failed/interrupted 仍走原任务 retry。关闭持久导入后，已有回执可只读查询/同请求核对，新导入和投递拒绝；读取不创建任务库，也不为旧文档回填意图。

`jobs.durable_imports` 表示启动能力，写入还受 worker/停服状态限制；`upload_receipts_available` 只说明有表，不证明记录新鲜或备份一致。回执 `job_lookup` 区分 present/missing/unavailable/conflict，读失败不能伪装为不存在；accepted 仅表示实际观察到参数一致的任务。请求指纹、来源修订、文件名、正文及凭据不在回执响应中。

## 页面刷新与持久性

浏览器 `sessionStorage` 保存文档→任务 UUID 映射；持久导入额外只保存最多 100 个上传请求 UUID，不存 PDF、正文、文件名、来源、版本或凭据。同标签页刷新可恢复，关闭标签页不保证保留，也无跨设备恢复。存储失败会提示，服务端已接受任务仍存在。

管理页取最新 100 条 HTTP 任务和上传回执，额外查询已知未确认/未完成任务及当前执行任务。后端有分页，前端没有完整历史翻页；旧回执需已知 ID 或后端分页核对。待确认时每 5 秒刷新、每轮最多 60 次，隐藏页面暂停；失败或耗尽需手动刷新。停止轮询不停止 worker；迟到读取不能覆盖较新的写响应。

## 所有权、跨库与删除边界

### 服务锁与实际线程

知识库、CLI 与网站共用 `.local-service.lock`，平台目标为 Linux/WSL。

- 后台模式先取得排他非阻塞锁，再初始化、恢复已接受删除和启动 worker；正常退出停止领取，等待实际线程结束再释放锁。
- 未领取的 queued 保留；再次以 `--background-jobs` 启动会继续领取 HTTP 来源的 queued，interrupted 仍等待显式 retry。
- 默认 `run_local.py` 也保护仍执行的写线程：提交前复制锁描述符，实际函数结束才关闭。取消 HTTP 等待不表示线程终止。
- 直接 `create_app()` 或 Store 调用若没有提供所有权，不自动获得跨进程保护。

### CLI 与 HTTP 的来源边界

队列迁移在 `BEGIN IMMEDIATE` 内进行，旧任务标为 offline。HTTP worker/接口只处理 http 来源；CLI list/work 不筛来源，显式停服后 work 可处理两者。启动恢复可把任一来源旧 running 标为 interrupted。CLI enqueue/list/retry/cancel 不获取长期 worker 锁，允许排队控制；work 从恢复检查到最后一个任务一直持锁。

### 跨库提交与删除

知识库提交可能成功而任务成功回执尚未写入便崩溃。因此 interrupted 不等于回滚，UUID 入队幂等不等于 exactly-once。`succeeded` 和 `result.index_id` 只记录当次完成，之后重建/删除/恢复会改变现状。

删除接受事务同时标记已有上传回执 deleted，清空指纹及来源修订，保留无内容 UUID 和历史状态阻止复活。重复同 ID 上传返回 410；启用可写服务的显式投递也返回 410，关闭/失败/停止中的服务可能先返回 503。已有索引任务仍检查文档墓碑，不补替代任务。

文件系统与数据库不是同一事务，也无跨库 exactly-once 或断电一致性承诺。旧快照缺少较新删除事实时不能直接恢复后开放服务；会话库还需单独考虑。参考[删除](document-deletion.md)、[恢复检查](recovery-audit.md)和[会话保存](local-conversations.md)。

## 实现与历史证据

`run_local.py → api.py → job_worker.py → jobs.py` 负责服务入口、边界、单 worker 和任务持久化；`upload_intents.py` 与 `documents/records.py` 负责上传意图/事务，`worker_lease.py` 负责锁租约；前端为 `documents.js` 与 `indexing-jobs.js`。

原离线队列记录（本地资料未发布）、后台索引记录（本地资料未发布）、持久导入记录（本地资料未发布）逐字节保留为历史。独立崩溃、恢复、锁保护和各批测试结果见历史索引（本地资料未发布），不作为本次重新执行结果。
