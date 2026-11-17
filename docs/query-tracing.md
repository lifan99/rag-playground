# 查询追踪与本地复查（当前实现）

本文记录 2026-11-13 按单活动索引、模型会话与双文档比较接口核对的实现；本次文档整理未重新运行查询。业务检索位于 `rag_app/retrieval/search.py`，身份/页范围验证在 `documents/evidence.py`，API 将实际结果交给 `tracing.py` 归档；归档不参与选择证据。默认 TF、900/120；普通单次词法检索最多 30 候选、选中最多 5 引文，同页可返回互补证据。`/compare` 每侧独立检索再合并，工具轮也可累积证据，5 不是所有端点的全局引用上限；最终仍受预算与实际引用筛选。dense/hybrid 的候选和预算与词法不同，见下文。

## 从一次查询取得轨迹

trace 归档本身不改变 `/search`、`/ask`、`/compare` 的业务响应。当前生成元数据见[API 文档](api.md)。`/compare` 将两侧检索记在 `retrieval.sides`，引用带侧别；它不写普通问答生成评测字段，也不进入连续聊天。本文后续 `retrieval.result/candidates` 描述普通单次检索，不能直接当作双侧比较的平铺结构。

响应头包括：

- `X-Trace-ID`：本次请求新生成的 UUID。请求校验失败和本地访问保护拒绝也有 ID，但不保存未校验的请求正文。
- `X-Trace-Status: stored`：本次轨迹已提交到本地存储。
- `X-Trace-Status: unconfirmed`：没有确认保存成功，可能是存储失败、记录超限、写入忙或等待超时。它不改变原业务响应；查询错误仍保持原错误码。超时的后台写入可能稍后完成，因此不能由此推断记录一定不存在。

例如，在自己已启动的本地服务中，用非敏感的测试问题发起请求：

```bash
curl -i http://127.0.0.1:8765/search \
  -H 'Content-Type: application/json' \
  -d '{"question":"ZX768 proxy timeout"}'
```

从响应头复制 ID 后，以下接口只接受规范 UUID，不接受文件路径：

```bash
curl http://127.0.0.1:8765/query-traces/<trace_id>
curl http://127.0.0.1:8765/query-traces/<trace_id>/export -o review.jsonl
curl -X DELETE http://127.0.0.1:8765/query-traces/<trace_id> \
  -H 'Content-Type: application/json' -d '{}'
```

`GET /query-traces/{id}` 返回单个 JSON；`GET /query-traces/{id}/export` 返回 UTF-8、单行 `application/x-ndjson` 附件。
多个导出文件可按行连接。`DELETE` 只清理指定查询轨迹，既不删除原文档，也不影响索引。
不存在、过期或被清理的 ID 返回 `404 TRACE_NOT_FOUND`；轨迹存储读取失败返回 `503 TRACE_UNAVAILABLE`，不代表原查询失败。
这些接口沿用现有 Host/Origin 本地访问保护，没有增加用户账户或多用户隔离；不是公网接口。

## JSONL 的含义和边界

记录版本为 `rag-query-trace/1`，不是 CRUD-RAG 官方数据格式。主要字段：

| 字段 | 实际含义 |
| --- | --- |
| `trace_id / created_at / completed_at / endpoint / http_status` | 请求身份、时间、接口与实际 HTTP 状态 |
| `query / document_ids / validation` | 实际执行的、经现有校验及首尾去空白处理的问题和范围；校验拒绝时 query 为 null |
| `retrieval.config / config_sha256` | 实际规则、停用词、限制和 SQLite 版本；对排序键后的紧凑 UTF-8 JSON 做 SHA-256 |
| `retrieval.index_id / snapshot_scope` | 当前已提交索引快照及 `single_active_index_sql_read_transaction`；不再输出 generation/epoch，也不伪造代码 revision |
| `retrieval.requested_mode / config.mode` | 请求模式与实际执行配置；当前 `retrieval_contract_version=5` |
| `retrieval.candidates` | 同一索引读事务所得来源上的实际候选；词法最多 30，混合为两路各最多 30 的合并，可能超过 30；不是另跑一次检索 |
| `retrieval.candidate_snapshot_sha256` | 候选观测字段的内容摘要；排除 `decision / citation_id / overlap_terms` 三个筛选过程字段后，按候选顺序用相同 JSON 规范计算 |
| `retrieval.result` | 此次检索实际选中的证据及检索结果，包含原有检索说明文字 |
| `generation.status / execution_kind / response` | 是否进行生成、使用何种执行来源、结构校验通过的实际生成响应 |
| `generation.validation_reason`（可选） | 产品输出结构/引用校验失败的固定原因标签；不含模型原文，不改变公开错误响应 |
| `business_response / error_code` | 成功时的响应内容；HTTP 失败时响应内容为 null，并记录安全错误码，不记录异常消息或堆栈 |
| `evaluation` | 区分检索与当前 ModelClient 的 live、mock/custom transport；历史注入记录不视为真实调用，query trace 内官方评分仍为 null |

词法无词项时不执行 FTS 候选 SQL，也没有候选快照哈希；dense/hybrid 按各自模式执行。失败记录安全错误码，阶段字段按实际执行进度保留，不能假定所有错误都发生在同一阶段。
检索在同一 SQLite 读事务中取得当前配置、块和页文本，再排序；导出的候选快照只描述实际候选及页摘要，不包含完整资料库。
它不能保证资料库未来可重放，不能保证未返回的候选没有变化，`chunk_id` 也不是跨重建的永久身份。

词法候选包括：候选排名、原始 BM25 分数、document_id、物理页码、chunk_id、原文、页内起止位置、页文本长度及 SHA-256、chunk SHA-256 和筛选决定。
BM25 分数按升序排列，数值不是置信度；同分仍按 chunk_id 排序。
筛选决定包括 `selected`、`insufficient_term_overlap`、`duplicate_document_page` 和 `not_evaluated_after_limit`。
最后一种表示原流程达到 5 条后停止评估，不能解释为该候选被相关性判断拒绝。
词法未进入 FTS 前 30 的内容不在该路记录范围。dense/hybrid 另有 `branch_candidates` 原始分数/排名、`fused_score`、融合决策和 `evidence_tokens`；BM25 越低越好，dense cosine 越高越好，RRF 按名次融合而不相加原始分数。融合可合并同来源重叠范围，预算 1536 token；实际提供引文以 `retrieval.result.citations` 为准，当前不另存 `provided_spans`。

## 手工复查一题

1. 选择合成技术 PDF 的问题，例如 `ZX768 proxy timeout`，执行 `/search` 并导出轨迹。确认 `http_status=200`、检索阶段完成、`evaluation.kind=retrieval_only`。
2. 查看 `retrieval.result.citations`，词法可用候选 `citation_id` 和 `decision=selected` 对应引用；dense/hybrid 可能合并多个候选，需结合 `members` 和最终 quote 核对，不能假定一候选等于一引文。核对实际问题、范围和配置限制。
3. 通过已有 `GET /documents/{document_id}/pages/{page_number}` 获取该页（本阶段自动验证只用临时合成资料）。先核对页正文的 UTF-8 SHA-256 与 `page_sha256`，再检查 `page_text[start_offset:end_offset] == chunk_text`。
4. 坐标是**已保存页正文上的 Python Unicode 字符位置、左闭右开**，不是 PDF 字节、印刷页码、视觉坐标或 JavaScript UTF-16 索引。`span_status=verified_stored_offsets` 才表示切片检查通过。
5. 当前表已保存 span，直接验证已存位置；即使原文重复出现，也不猜第一次匹配。候选记录会标明位置验证状态；若身份校验结果为 invalid，业务检索明确返回 `SOURCE_IDENTITY_INVALID`，不会继续交付不可信引用。
6. 阅读候选筛选理由，判断资料和问题是否真的相关。原文出处真实不等于语义回答正确，仍需人工判断。

`/search` 的说明文字不填入 `evaluation.generated_answer`。`/ask` 无证据时先返回，不检查模型会话；有证据时，生成硬开关关闭返回 `503 GENERATION_NOT_CONFIGURED`，开关已开但会话不存在/过期返回 `409 MODEL_SESSION_MISSING / MODEL_SESSION_EXPIRED`。存在有效会话时，缺少预期配置版本头为 `428 MODEL_REVISION_REQUIRED`，版本变化为 `409 MODEL_CONFIG_CHANGED`。这些前置失败不会调用模型，也不会产生生成答案。

当前统一使用 `ModelClient`：未替换的内置调用且没有自定义 transport 才标记 `live`；MockTransport/custom transport 标为非 live，不能当成真实模型验收。旧 Python 注入模型入口已移除，历史注入轨迹仍按其原执行来源解释。
只有 live 且结果为 answered 时 `eligible_for_live_answer_evaluation=true`；这仍不表示评分通过。

模型拒答或追问也记录实际响应，但不冒充已回答。CRUD-RAG 任务调用与评分观测适配已在 `evaluation/phase_four.py` 实现；有限公开 CRUD 子集已完成本地官方七指标计算，结果与限制见[当前状态](current-status.md)。query trace 不自动执行官方评分，评测台账与业务生成状态分开，详见 [离线评测入口](offline-evaluation.md) 和 工程记录（本地资料未发布）。

## 文本保存、容量与失败行为

这是**本地开发功能，默认保存新查询的问题和候选原文**，不是普通运行日志。请仅使用自己允许保留的非敏感测试资料；本次实施没有读取或导入任何历史真实资料。
默认位置是应用所用数据目录内的 `traces/query-traces.sqlite3`，与知识库 SQLite 分离。开发者可用 `create_app(..., trace_dir=Path(...))` 指定固定目录，HTTP 参数不能改变目录。
普通日志按操作记录关联标识：迟到检索使用 `trace_id`，文档处理使用 `document_id`；全局模型加载或索引准备失败只记录操作名与异常类。均不记录完整 query、正文、模型密钥、异常消息、堆栈或内部路径。

- 最多保留最新 100 条；超过时在新记录保存事务中清理旧记录。
- 记录保存期限 7 天：读取时隐藏过期记录，下一次保存时删除过期行。没有后台清理进程；长期不再使用时不会定时物理清理文件。
- 单记录最多 256 KiB，数据库页上限约 16 MiB；SQLite 事务临时 journal 也占空间。大记录可能在达到 100 条前触及容量上限。
- 数据目录新建时请求 0700、数据库请求 0600（实际权限仍受操作系统/挂载方式约束）。本地开发者及可读该账户文件的人仍可能接触明文。
- 单条 DELETE 是逻辑删除，不保证磁盘安全擦除；SQLite 空闲页、文件备份和自行导出的 JSONL 不属于自动保留策略，需自行管理。没有自动上传。
- SQLite 锁等待最多 100 ms；轨迹保存由线程执行，请求等待最多 500 ms，单写入门闩避免卡住时无界累积写入线程。底层文件系统操作不能被强制杀死，超时写入可能稍后完成。
- 无法确认保存时用 `X-Trace-Status: unconfirmed` 明示，保留业务原本的成功/失败响应。不能凭 trace_id 推断归档成功，也不能把一次模型未配置误报成已生成答案。

当前前端在调用错误中展示 trace_id；也可从浏览器网络面板或 curl 响应头取得。本次文档核对没有启动或重启服务，不以旧记录判断当前在线状态。
# 文档删除与轨迹补充（2026-11-01）

以下保留 2026-11-01 的补充记录；删除操作的完整说明见[文档删除说明](document-deletion.md)。单条轨迹 DELETE 仍只删除该轨迹。文档 DELETE 会清理所有显式关联文档 ID 的整条轨迹，包含未入选候选和范围关联。
pending/complete 文档墓碑均阻止相关轨迹读取、导出及晚到归档；待完成删除可能保留无法清理的物理数据，但不对外导出，重试完成后才返回成功。
已有下载文件、备份、其他历史轨迹目录及已经交付的浏览器内容不能撤回；逻辑删除不保证安全擦除。详见 [文档删除说明](document-deletion.md)。


轨迹仍使用 rag-query-trace/1。读取、保存和删除扫描对支持版本、对象及结构化引用字段统一校验，未知格式不能自动当作无关或直接导出，返回 TRACE_UNAVAILABLE/DELETE_PENDING。坏 JSON 继续使用既有 ValueError 异常映射。只读删除状态接口用于核对未知请求结果；获准启动后的有界续清只处理已经接受的 pending，不自动开始新的文档删除。

历史（2026-11-01）：当时授权的可读性整理将查询异常分类归入现有处理器，保留中间件兜底；冻结基线对照的 20 种 HTTP 正文及 14 条轨迹结果/阶段无差异（归一化随机 UUID/时间，候选摘要先逐次校验再归一化）。


## 来源身份（当前边界，沿用阶段一记录）

候选仍来自同一次 SQL、同一排序与限额；主键 LEFT JOIN 同快照读取档案，每份文档只解码一次。原字段和 HTTP 正文不变，候选追加 `identity`，因此候选快照摘要也相应改变；旧 `/1` 轨迹继续可读。

`source_id` 就是上传 UUID；`revision_id` 绑定原件字节摘要、真实解析配置和物理页哈希；`span_id` 绑定已存页的 Python Unicode code point 左闭右开坐标；`chunk_uid` 另绑定切分配置。整数 `chunk_id` 和展示 `citation_id` 不作为跨重建稳定标识。重复句依已有 offset 区分，必须验证 `page[start:end] == chunk_text`。

无档案标为 `legacy_unrecorded`，历史字段与 UID 为 null；只有已验证范围可给 `lspan1:`，不证明原 PDF 历史。坏 JSON、未知身份版本、revision/页哈希不符或坏范围标为 `invalid` 与有限原因码，不冒充 legacy，也不赋可信 UID。当前业务遇到 invalid 身份即明确失败，不返回引文；没有档案的 legacy 仍可检索，但不能算已验证原件历史。它仍是候选快照，不代表完整语料 revision 或未来索引 generation。

配置描述现按真实模式生成：lexical 为 FTS5/BM25 与实际 complementary/legacy_page 策略；dense 为归一化向量精确 cosine 排序，hybrid 为词法与向量两路等权 RRF。dense 当前同样经过单路 RRF（名次不变）。每路候选上限 30；向量路径预算 1536 token，RRF 常数 60。未适用的词项门槛/预算为 null，不表示已执行。配置版本为 retrieval-description/2；历史轨迹不重写。


历史第四阶段引入的 generation 增量使用 `model-call/1` 与 `technical-support/1`：记录配置版本、真正发送的引用 ID、预算方法、usage 状态、finish_reason、受控错误和分阶段耗时。不保存 Key、cookie、请求头或上游原始响应。无 usage/未锁定价格时 cost=null/unknown；当前 mock/custom transport 不标为真实答案评测；旧 Python 注入仅存在于历史记录。会话设置与公开探针不进入 query trace。既有本地问题与证据保存边界不变。


历史 v9 变更说明：generation.attempted 在实际传输边界置 true；失败调用保留 transport 来源，不写成 not_called。预取消/预算失败不置 true。检索超时使用线程私有 trace，迟到读取不修改已归档的超时结果。


## 产品输出校验原因（兼容增量）

`grounded_response` 拒绝产品输出时，HTTP 状态仍为 502，错误码仍为 `GENERATION_INVALID_OUTPUT`，公开提示保持不变；本地 trace 的 `generation.validation_reason` 额外说明具体校验分支。普通日志和 HTTP 错误正文不新增该字段，旧 `rag-query-trace/1` 记录仍可读取，缺少标签不代表校验成功。

标签只来自固定规则：`response_not_object`、`outcome_invalid`、`non_answer_has_sections`、`message_invalid`、`follow_up_questions_invalid`、`clarification_questions_missing`；三段答案另用 `possible_causes` / `steps` / `verification` 加固定后缀 `entries_invalid`、`entry_not_object`、`text_invalid`、`citation_ids_missing`、`citation_ids_invalid`、`citation_ids_duplicate`、`inline_citation`，例如 `steps.citation_ids_duplicate`。这里的段名由代码定义，不使用模型提交的任意字段名、正文或引用值。

JSON 解析失败、上游协议错误、鉴权失败等不冒用该标签；成功、追问和证据不足的正常响应也不增加该字段。受限本地 trace 原有的问题/检索证据保存规则保持不变，不因此保存未校验的模型响应。

底层传输只将网络异常转换为网络错误、将响应 JSON/协议字段解析异常转换为上游格式错误。来自本地发送代码或自定义 transport 的编程异常继续向上传播，由现有 HTTP 边界返回 `500 INTERNAL_ERROR`；不再误标为 `502 GENERATION_INVALID_OUTPUT`。已开始的尝试仍保留 `attempted` 和执行来源，错误正文与 trace 不写异常消息或上游原文。

连接探针在自己的 HTTP 处理边界转换本地意外异常，阻止原异常穿过 ASGI 服务器进入常规日志。日志仅记录固定操作 `model_probe`、`INTERNAL_ERROR` 和异常类型，不附带异常消息、请求头或堆栈；模型配置/探针接口仍不创建 query trace。业务 ServiceError 和任务取消沿用原语义，释放会话仍由 finally 负责。
