# 本地文档证据问答接口

主体契约保留 2026-11-13 的核对记录。本文的多格式上传、来源位置及质量状态对应本分支实现。本文是现行 HTTP 契约入口，对照项目代码说明字段、状态和错误；[当前状态](current-status.md)集中记录已验证范围与未决事项。文末保留的旧测试数字属于其注明日期，不代表当前版本全量通过。服务是否运行、当前模型会话与向量是否就绪须在实际运行环境核对。

实现位于 `rag_app/`，与保留的手写 `ingest.py` 学习练习分开。运行方法见 [本地启动说明](local-run.md)，表结构、事务及索引见 [数据库设计](database.md)，解析练习与服务边界见 [ingestion.md](ingestion.md)。

按要做的事查阅：

| 任务 | 入口 |
| --- | --- |
| 找路由和成功状态码 | [端点总表](#端点) |
| 上传、查文档或建索引 | [PDF / DOCX 上传](#upload-contract)、[文档查询](#文档查询列表与来源)、[后台索引任务](#可选-http-后台索引任务) |
| 检索或生成回答 | [search / ask](#query-contract)、[引用与生成边界](#引用与生成边界) |
| 保存追问或对照两篇 PDF | [连续对话](#本地连续对话接口)、[双 PDF 对比](#compare-contract) |
| 排查失败或配置模型 | [统一错误](#统一错误与前端映射)、[模型会话](#模型会话与生成元数据) |

## 运行边界与状态

默认服务仅监听 `127.0.0.1:8765`，前端由同一服务的 `/` 提供。跨源请求被拒绝；直接打开 HTML 文件会显示本地服务入口。服务是本地单用户应用，没有账户鉴权、多用户权限、OCR 或流式输出。

- **上传**：只发送文件字节和可选来源信息，不接收服务器路径。
- **模型配置**：管理页面将 API Key 提交到 `/model-session`，普通问答页面不展示凭据表单。凭据只留在后端单进程的短期内存会话中，不回传、不写浏览器持久存储或 query trace。
- **回答方式**：默认固定 RAG 自编排；`fixed_retry` 最多补查一次；显式选择 Tools/Agent 时，由 LangChain `create_agent` 执行有界只读工具循环，见[架构](architecture.md)。
- **索引**：默认同步，后台词法索引需显式开启 `--background-jobs`；它不改变上传解析接口。

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| status | received / parsed / needs_review / failed | 原文件与解析结果的持久化状态 |
| index_status | not_indexed / indexing / ready / failed | 单独的全文检索索引状态 |
| queryable | boolean | 仅当 status=parsed 且 index_status=ready 时为 true |
| error | null 或 code/message | 文档处理错误 |
| index_error | null 或字符串 | 索引错误，不覆盖已成功解析的正文 |

`parsed` 不等于可检索，`queryable` 也不等于生成模型可用。默认是 SQLite FTS5/BM25 TF 词法检索；可选本地 BGE exact dense 与 RRF hybrid。向量与块同存 SQLite，未使用常驻 Milvus；模型 ready 与索引 ready 分开，见[检索就绪说明](retrieval-ui.md)。`indexing / failed` 字段保留读取旧记录，新重建不先写中间 indexing 状态。

前端显示 API 返回的文档、对话和结果。生成问答可将已提交会话保存在本机，通过 `conversation_id` 发送有界且来源有效的历史；不带 ID 的 `/ask` 仍为独立问题。会话 owner cookie 只用于区分本机浏览器的历史，不是账号或权限体系。原文检索与 PDF 对比不写入连续问答历史。收藏入口已撤掉，既有收藏存储保留，未迁移为后端文档。

## 端点

| 方法与路径 | 成功 | 用途 |
| --- | --- | --- |
| GET /health | 200 | 数据库状态、文档计数、默认检索方式、生成硬开关及 jobs 能力/worker 状态；浏览器会话另查 /model-session，不调用模型 |
| GET /retrieval/status | 200 | 单索引配置、本地嵌入模型与向量就绪状态 |
| POST /retrieval/index | 200 | 显式同步重建词法及向量索引，详见检索 UI 指南 |
| POST /documents | 201 | 上传一个 PDF 或 DOCX，同步解析并保存 |
| POST /document-imports | 202 | 可选：同步解析 PDF 或 DOCX，持久保存回执并按质量分流 |
| GET /upload-requests | 200 | 分页查询已有上传回执；关闭持久导入时仍可核对 |
| GET /upload-requests/{request_id} | 200 | 按请求 UUID 核对上传状态 |
| POST /upload-requests/{request_id}/dispatch | 200 | 显式确认不确定投递，使用原固定任务 ID |
| GET /library | 200 | 按标题或文件名分页查找可检索的文档 |
| GET /library/{document_id} | 200 | 读取一份可检索文档的目录摘要 |
| GET /library/{document_id}/find | 200 | 在所选手册的正文中按来源位置查原词 |
| GET /documents | 200 | 分页查询真实处理记录 |
| GET /documents/{document_id} | 200 | 状态、正文、元数据与来源 |
| POST /documents/{document_id}/index | 200 | 同步建立该文档的本地检索索引 |
| POST /documents/{document_id}/index-jobs | 202 | 可选：以 UUID 回执提交单文档词法任务 |
| GET /jobs | 200 | 可选：分页查询 HTTP 来源任务及 worker 状态 |
| GET /jobs/{job_id} | 200 | 可选：按回执核对任务 |
| POST /jobs/{job_id}/cancel | 200 | 可选：取消尚未领取的任务，保留原件 |
| POST /jobs/{job_id}/retry | 200 | 可选：显式重试未耗尽次数的失败/中断任务 |
| GET /documents/{document_id}/pages/{page_number} | 200 | 核对 PDF 页或 DOCX 结构单元 |
| GET /documents/{document_id}/file | 200 文件 | 按 ID 打开原 PDF，或下载原 DOCX |
| POST /search | 200 | 返回真实原文证据；不调用模型 |
| POST /ask | 200 | 检索后调用已配置的生成模型；无证据先返回，开关/会话错误分别表达 |
| POST /compare | 200 | 按问题分别检索两篇 PDF，返回双侧证据对比；无证据不调用模型 |
| GET /conversations | 200 | 当前浏览器的本机对话列表；首次建立 owner cookie |
| POST /conversations | 200 | 按固定文档范围、检索模式与回答方式创建对话 |
| GET /conversations/{conversation_id} | 200 | 读取已提交历史并核对来源有效性 |
| DELETE /conversations/{conversation_id} | 200 | 删除空闲对话的已提交快照 |
| DELETE /documents/{document_id} | 200 | 删除文档；失败恢复见文档删除说明 |
| GET /document-deletions/{document_id} | 200 | 只读核对删除状态 |
| GET /model-session | 200 | 当前会话配置摘要，不返回 Key |
| POST /model-session | 200 | 按配置版本保存；不调用模型 |
| DELETE /model-session | 200 | 清除配置并请求取消在途调用 |
| POST /model-session/check | 200 | 显式公开探针，可能产生费用 |
| GET /query-traces/{trace_id} | 200 | 本地查询诊断记录 |
| GET /query-traces/{trace_id}/export | 200 JSONL | 导出单条诊断记录 |
| DELETE /query-traces/{trace_id} | 200 | 删除单条诊断记录，不删除文档 |

文档、任务、上传请求和对话 ID 均为 UUID；各端点仍执行对应的规范化或规范格式校验。不存在的记录返回 404，非法 UUID 返回 422。任务重试使用 `/jobs/{job_id}/retry`；连续生成继续使用 `/ask`，没有第二套问答 `/chat` 或文档上传 `/retry` 路由。

<a id="upload-contract"></a>

## POST /documents 上传单份 PDF 或 DOCX

请求为 `multipart/form-data`，必填 `file`，每次一个 PDF 或 DOCX。由客户端生成 multipart boundary。PDF 提取已有文字并标记疑似需 OCR 的页；DOCX 按主文档的段落和表行保存来源单元。

- 文件内容最大 **10 MiB = 10 × 1024 × 1024 字节**，等于上限可接收。读取文件时累计检查，不能只依赖 Content-Length；请求整体另有边界开销上限。
- 文件扩展名为 `.pdf` 或 `.docx`，忽略大小写。服务按扩展名选择解析器并校验内容，可接收浏览器上报的通用 `application/octet-stream`。
- 只保留上传文件名的 basename，去除控制字符，长度 1–250；存储名由 UUID 生成，不能覆盖任意路径。
- 可选 `source_url`：不含账号密码的 http/https URL，最多 2048 字符。仅保存和展示，不自动抓取，也不自动认证为官方地址。
- 可选 `document_version`：去除首尾空白后最多 100 字符。两项缺失或空白保存为 null，不能伪造。
- 未知字段、重复字段、缺文件或错误字段格式返回 422；预检拒绝不建立记录。

```bash
curl -F 'file=@data/dummy.pdf;type=application/pdf' http://127.0.0.1:8765/documents
```

服务为本次上传分配 UUID，保存 `received` 记录并以 `.part` 暂存字节。原子建立 `.pdf` 或 `.docx` 原件后解析。可检索文本、来源单元、元数据与内容指纹在同一事务中提交。成功响应为 201。至少有一段检索文本时状态为 `parsed`。纯扫描 PDF、只有矢量图形并需复核的 PDF 或只有待复核内容的 DOCX 返回 `needs_review` 并保留原件。完全空白且无可识别图形的 PDF 沿用 `422 NO_TEXT`。

201 PDF 响应节选（数值为示例）

```json
{
  "document_id": "c671ad87-89d6-42ca-a288-5fa6bb3ce4ba",
  "status": "parsed",
  "summary": {"original_filename": "manual.pdf", "byte_size": 2048, "page_count": 3, "text_length": 420},
  "metadata": {
    "source_path": "data/originals/c671ad87-89d6-42ca-a288-5fa6bb3ce4ba.pdf",
    "total_pages": 3,
    "source_format": "pdf",
    "quality_counts": {"ready": 3},
    "title": null,
    "author": null
  },
  "provenance": {"source_url": null, "document_version": null},
  "index_status": "not_indexed",
  "index_error": null,
  "queryable": false,
  "error": null,
  "created_at": "2026-10-31T08:00:00Z",
  "updated_at": "2026-10-31T08:00:01Z"
}
```

`metadata` 包含 `source_path`、`source_format`、`total_pages`、`title`、`author` 和各质量状态的单元数 `quality_counts`。`summary.page_count` 与 `metadata.total_pages` 对 PDF 计物理页，对 DOCX 计来源单元。旧 PDF 记录可返回空的 `quality_counts`。`source_path` 是项目内的逻辑标识，原件统一通过 `/file` 读取。

`provenance.source_url` 与 `document_version` 由上传者填写。`provenance.source_sha256` 标识原件字节，`revision_id` 绑定文档 ID、字节摘要、解析器配置和来源单元文本摘要。缺少身份档案的旧记录可返回 null。`provenance.same_bytes_other_documents` 为具有相同原件摘要的其他文档数量，随资料库内的记录变化。业务版本始终取上传者填写的值，同名或相似上传分别保留。

同名上传产生不同 UUID，不覆盖、不去重。失败重试是用户重新上传，获得新 ID；旧失败记录保留。网络中断时只知道“结果未确认”，已知 ID 可查询；ID 未知时不能保证重新上传不会产生重复记录，不自动重传。

## 访客资料目录

`GET /library?q=MX20&limit=10&offset=0` 返回 `items / total / limit / offset`。未传 `q` 或去掉首尾空白后为空时列出所有可检索资料。关键词最长 200 个字符，按标题或原始文件名的连续子串匹配，忽略 ASCII 大小写，`%` 和 `_` 按字面查找。服务默认每页 20 份，`limit` 取 1 至 100，`offset` 从 0 开始。结果按标题、文件名、版本和文档 ID 排序。

每项含 `document_id / title / original_filename / document_version / page_count / source_format`，缺标题时显示文件名。目录只列解析成功、索引就绪且未开始删除的文档。`GET /library/{document_id}` 返回相同摘要，合法 ID 对应的手册不可用时返回 `404 LIBRARY_DOCUMENT_UNAVAILABLE`。查目录无需模型或聊天会话。

访客选定一本后，以 `document_ids: [所选 ID]` 发起原文检索或建立生成会话，后续请求沿用该范围。切换手册时创建另一段对话。目录可见性沿用本机共享资料库。

### 在所选手册中查原词

`GET /library/{document_id}/find?q=READY` 按来源位置在选定文档的检索文本里查连续原词，ASCII 英文忽略大小写。每个命中页返回首次出现的位置，`items` 含 `page_number`、从 0 开始的 Unicode 字符偏移 `start_offset`、保留原大小写的 `match` 以及前后各最多 48 个字符的 `before / after`。DOCX 的 `source_label` 给出段落或表行名称。词中空格与标点按原样匹配。

`q` 必填，最多 100 个字符，去掉首尾空白后必须非空。`limit` 默认 10，范围 1 至 30。返回的 `next_after_page` 可作下一次的 `after_page`，为 null 表示读完。零命中返回空列表，所选手册不可用返回 `404 LIBRARY_DOCUMENT_UNAVAILABLE`。查页只读取已保存的正文，不创建对话、调用模型或改变问答选证。

在只选这本手册的固定生成会话中，`POST /ask` 可带 `"source_anchor": {"document_id": "...", "page_number": 3, "start_offset": 14, "match": "READY"}`。查词结果给出每个来源单元里第一处命中的位置，读者也可在该单元的文本中选择同词的另一处。两种入口均传所选位置的 Unicode 字符偏移和原大小写，`document_ids` 必须只有该手册。服务端核对来源单元在该偏移处的原词，从已保存正文重建片段，再按同册问答预算送入模型；位置失配返回 `409 SOURCE_ANCHOR_UNAVAILABLE`。从旧回答选择引文继续使用原有的 `turn_id / citation_id` 形式。

## 文档查询、列表与来源

`GET /documents/{document_id}` 返回上述文档对象，另加 `text`。`parsed` 时为整份检索文本，`received`、`needs_review` 或 `failed` 时为 null。摘要尚未取得的字段可为 null，未得到元数据时 metadata 为 null。失败记录也返回 HTTP 200，因为查询本身成功。

列表参数：`limit` 默认 20、范围 1–100；`offset` 默认 0、非负；`status` 可省略或为 received / parsed / needs_review / failed。未知参数和无效范围返回 422。按 created_at 降序、document_id 升序排序。列表项不携带 text，其他字段同详情。

```json
{"items": [], "total": 0, "limit": 20, "offset": 0}
```

total 是状态筛选后的总数；超出末页时 items 为空但 total 不变。列表故障返回技术错误，不伪装为空知识库。页面标题筛选只作用于当前已加载页；不声明支持服务端全文文档搜索。当前页面没有收藏操作入口。

`GET /documents/{document_id}/pages/{page_number}` 的 `page_number` 从 1 开始。PDF 对应物理页，DOCX 对应正文顺序中的段落、表行或未支持的正文块。`parsed` 和 `needs_review` 均可读取。序号小于 1 返回 422，越界返回 `404 PAGE_NOT_FOUND`。

响应包含 `document_id`、`page_number`、用于检索的 `text`、不带全文的 `document` 和 `source_unit`。每个单元有 `kind`、`label`、`locator`、`quality`。旧 PDF 返回 `quality=unassessed`。新 PDF 的 `locator.page` 可通过 `/documents/{document_id}/file#page=2` 在阅读器中定位。DOCX 的 `/file` 返回 OOXML 附件，文件名保留上传时的名称。原件缺失返回 `404 ORIGINAL_NOT_FOUND`。

Word 正文段落的 `locator` 含 `part`、`body_block`、`paragraph`。表行含 `part`、`body_block`、`table`、`row`，各序号从 1 开始。`cells[].column` 指向表格网格列，`value` 为该单元格的原始提取值。对具有显式 `w:tblHeader` 且网格可信的表行，单元格还给出 `header`、`header_row`，并保留表头中的单位。未声明表头的表格进入复核，仍能读取单元格原值和网格列号。复核行可返回空 `text`，读者仍可从 `cells` 和 `/file` 核对原件。质量分流详见[摄取说明](ingestion.md#current-ingestion)。

## POST /documents/{document_id}/index：单独索引

Content-Type 为 application/json，请求体为 `{}`。只有 parsed 且未删除的文档可索引。指定文档按活动索引的词法模式重新分词，包括 ready 文档。首次建库默认 TF。默认切块为 900 字符、120 重叠，不跨来源单元。其他已索引文档保留原有的块和词项。本次提交仍清空全部向量，向量查询需显式重新准备。

块、FTS、配置、ready 和已有身份档案的切分配置在一个 SQLite 事务提交，不提前写 indexing。成功返回最新文档对象（不带 text）。失败保留上次提交的索引与文档状态；存储失败为 503 `INDEX_BUILD_FAILED`，忙为 409 `DOCUMENT_BUSY`，来源变化为 409 `SOURCE_CHANGED`。修复原因后可显式重试，不需要重启来解除中间索引状态。不存在/未解析/已删除分别为 404/409/410。

默认页面上传后独立调用同步索引；开启后台模式时改调下述任务入口，同步接口仍可用。“已解析”不等于“可检索”。当前选取最多 30 候选、5 引文；同页互补块可同时返回，不再限定每页一块。偏移按保存的单元检索文本中的 Unicode 字符计数。

## 可选 HTTP 后台索引任务

用 `run_local.py --background-jobs` 开启；关闭时 `/health.jobs.enabled=false`，任务接口返回 503 `JOBS_DISABLED`。开启时 health 的 jobs 增加 `state / active_job_id / error_code`；worker 状态为 not_started / idle / working / failed / stopped，与单条任务状态分开。`durable_imports` 表示是否启用下述持久导入，`upload_receipts_available` 表示已有上传回执表，可支持关闭写入后的只读核对。

### 提交与重放回执

`POST /documents/{document_id}/index-jobs` 接收 application/json，只有必填 `request_id`，不能附加词法、次数、范围或向量参数：

```json
{"request_id":"8b7bcd09-4d01-416e-a960-56b55d5ecaa1"}
```

UUID 规范化后就是持久 `job_id`，回执写入 `jobs.sqlite3`。新请求检查文档已解析且未删除。任务固定单文档、900/120 切块、`max_attempts=3`、`origin=http`，执行时继承活动词法模式。同一 UUID 和相同参数返回原任务的当前记录，不新建、不重新执行；同一 UUID 配不同文档或参数返回 409 `JOB_CONFLICT`。不同 UUID 不做文档级去重。已有回执可在文档后来被删除或 worker 失败后重放；202 表示取得该任务记录，不保证它此刻仍 queued 或索引已就绪。

任务对象包含 `job_id / origin / state / payload / attempts / max_attempts / created_at / updated_at / error_code / result / elapsed_s / peak_rss_kib`。`payload` 包含 version、operation、document_ids、lexical；内部领取 token 不返回。新 HTTP 任务使用整数 `version=2` 和 `lexical="active"`。旧 HTTP 回执保留整数 `version=1` 和 `lexical="tf"`，升级后尚待执行的旧 HTTP 任务同样沿用运行时的活动模式。无法解码或为 null 的持久参数显示 `payload=null`，并附 `payload_error=JOB_PAYLOAD_INVALID`；无法解码或不是对象的持久结果显示 `result=null`，并附 `result_error=JOB_RESULT_INVALID`。可解码但语义非法的参数在执行时失败。资源字段及索引影响见[离线队列](indexing-jobs.md#离线-cli)。

### 查询、取消与重试

`GET /jobs` 只列 HTTP 来源任务；`limit` 默认 20、范围 1–100，`offset` 默认 0、非负，`newest_first` 默认 false。默认按 created_at、job_id 升序，true 时均降序；未知查询参数返回 422。响应只有 `items` 和 `worker`，没有 total：

```json
{"items":[],"worker":{"state":"idle","active_job_id":null,"error_code":null}}
```

`GET /jobs/{job_id}` 返回单条任务；未知 ID 或 offline 来源均为 404 `JOB_NOT_FOUND`。列表支持后端分页；管理页目前取最新 100 条，并按已知回执补查未确认/未完成任务和正在执行任务，没有完整历史翻页界面。

两个操作接口均要求 JSON `{}`：

- `POST /jobs/{job_id}/cancel` 仅允许 queued → cancelled，保留原件、来源单元和当前索引。与领取竞争时只能一方成功；running 不可取消。
- `POST /jobs/{job_id}/retry` 仅允许 failed/interrupted 且 attempts 小于 3 时重新 queued。没有自动重试；每次实际领取增加次数。仅在重建尚未开始、门禁返回 `DOCUMENT_BUSY` 时重新排队，不消耗一次尝试。

不允许的状态迁移返回 409 `JOB_CONFLICT`。取消和重试没有独立操作幂等键，丢失响应后先 GET 核对，再由用户决定是否再次操作。worker 失败后，新入队和重试返回 503 `JOB_WORKER_UNAVAILABLE`；查询、排队取消和已有入队回执重放仍可用。

### 浏览器与持久化边界

仅开启后台索引时，上传解析仍在 `POST /documents` 中同步完成，浏览器随后单独入队；两步间关页可能留下已解析但未入队的文档，不会自动补交。浏览器用当前标签页的 `sessionStorage` 保存文档与请求 ID 映射，刷新页面只核对、不自动重发；服务端回执独立持久化。完整轮询和操作说明见[后台索引](indexing-jobs.md#选择运行方式)。

`succeeded` 及 `result.index_id` 只是该次历史完成记录。执行会清空整个活动索引的向量；当前是否可检索仍查文档 `queryable` 和 `/retrieval/status`。知识库提交与任务完成记录分属两个数据库，中断可能发生在提交后；重启将遗留 running 标为 interrupted 并等待显式重试，不能承诺 exactly-once。

### 可选持久导入

另加 `--durable-imports` 时，`POST /document-imports` 接收与 `/documents` 相同的 multipart 文件、来源和版本，再加必填 UUID `request_id`，返回 202 上传回执。解析结果与索引意图写入同一知识库事务；相同请求及内容只核对原回执，不再次解析。同一 ID 须匹配原字节、规范化文件名、来源地址和业务版本；任一不符返回 `409 UPLOAD_REQUEST_CONFLICT`。已删除 ID 重放返回 410。整份需复核时回执的 `state` 和 `upload_state` 为 `needs_review`，`dispatch_state=not_ready`，没有索引作业。重放可继续核对原回执。

`GET /upload-requests` 支持 limit（1–100，默认20）、offset 和 newest_first；`GET /upload-requests/{request_id}` 返回单条回执，不存在为404，已删除回执为200且不含指纹或来源修订。这些 GET 与既有请求核对在关闭持久导入时仍可用，不创建任务数据库。

`POST /upload-requests/{request_id}/dispatch` 只接受 JSON `{"confirm_uncertain":true}`，必须是布尔 true，不能附加字段。它在开启且可写的服务中明确投递同一个固定任务 ID，不重试已有任务的执行；已发布却丢失任务历史返回409 `JOB_RECEIPT_MISSING`。不确定提交先查询，不自动生成替代 ID。

字段、状态含义、重启策略、浏览器存储和删除边界以[持久导入回执](indexing-jobs.md#持久导入回执)为准；该可选入口不改变原 `/documents` 的201与同名独立上传契约。

<a id="query-contract"></a>

## POST /search 与 POST /ask

二者共用以下 application/json 基础字段：

```json
{"question": "ZX768 proxy timeout，应该检查什么？", "document_ids": null, "retrieval_mode": "lexical"}
```

- retrieval_mode 可省略或为 lexical / dense / hybrid，默认 lexical；错误值返回 422。未就绪的向量模式明确失败，不静默降级，详见[检索模式](retrieval-ui.md)。
- question 为去除首尾空白后 1–1000 字符的字符串。错误码、版本和环境直接写入问题；缺失、空白、类型错误、超长及未知字段返回 422，不静默截断。
- document_ids 省略或 null 表示全部已就绪文档；显式范围为 1–20 个互不重复的 UUID。空数组、重复/非法 ID 返回 422。
- 显式范围包含不存在 ID 返回 404 / DOCUMENT_NOT_FOUND；包含未就绪文档返回 409 / DOCUMENT_NOT_QUERYABLE，不悄悄跳过或扩大范围。
- 不接收路径、客户端上传的“可信引用”或完整文档正文。`/search` 是独立检索，不接收生成策略或会话 ID。

`/ask` 另接受两个可选字段：

| 字段 | 默认值 | 契约 |
| --- | --- | --- |
| `generation_strategy` | `fixed` | `fixed / fixed_retry / tools / agent`；固定 RAG、最多补查一次、只读工具调用、有限 Agent |
| `conversation_id` | `null` | 本浏览器已创建对话的 UUID；省略或 null 时不读取或保存会话历史 |
| `source_anchor` | `null` | 固定生成对话的原文位置，可选已保存轮次的引文或所选手册的原词位置。见[访客资料目录](#访客资料目录)和[原文追问](local-conversations.md#围绕某条原文追问)。 |

```json
{"question":"那怎样确认成功？","document_ids":null,"retrieval_mode":"lexical","generation_strategy":"fixed","conversation_id":"已创建对话的 UUID"}
```

带 ID 时，文档范围、检索模式、回答方式必须与创建对话时完全一致，否则返回 `409 CONVERSATION_SCOPE_CHANGED`。历史只提供追问背景，当前证据须重新检索；保存和恢复规则见下文[本地连续对话接口](#本地连续对话接口)。

`/search` 不调用生成模型（dense/hybrid 会调用本地嵌入模型）；命中返回 evidence_found，answer 仅解释这些是原文证据，不伪装成模型答案。`/ask` 复用同一真实检索链路；无可用证据时可直接拒答，命中后才要求生成模型。

| outcome（HTTP 200） | 用途 |
| --- | --- |
| evidence_found | 仅 `/search`：原文证据，未作模型生成或排障判断 |
| answered | 仅 `/ask`：模型生成原因、检查步骤、验证方式，且引用结构校验通过 |
| needs_clarification | 提示需要的补充信息，follow_up_questions 非空；当前本地检索只识别没有有效词项的泛问，复杂追问依赖模型 |
| insufficient_evidence | 明确当前资料不足，不生成无依据结论；不是技术故障 |

默认词法模式下，空知识库或全部文档尚未索引返回 insufficient_evidence；没有有效词项返回 needs_clarification。向量模式缺索引是明确错误，不当作无证据。模型未配置、模型调用故障或超时不能伪装成知识不足。

`/search` 示例（合成测试文档，不是真实产品官方资料）：

```json
{
  "outcome": "evidence_found",
  "answer": "以下为原文证据，未进行模型生成。",
  "follow_up_questions": [],
  "citations": [
    {
      "citation_id": 1,
      "document_id": "c671ad87-89d6-42ca-a288-5fa6bb3ce4ba",
      "document_title": "Synthetic support fixture",
      "page_number": 2,
      "section": null,
      "document_version": null,
      "source_url": null,
      "quote": "ZX768 proxy timeout. Check the upstream proxy configuration."
    }
  ]
}
```

两种业务无答案状态的示例：

```json
{
  "outcome": "needs_clarification",
  "answer": "请补充具体错误码、产品名称或问题现象。",
  "follow_up_questions": ["遇到的具体错误或异常现象是什么？"],
  "citations": []
}
```

```json
{
  "outcome": "insufficient_evidence",
  "answer": "当前可检索资料中没有足够相关的原文依据。",
  "follow_up_questions": [],
  "citations": []
}
```

### 引用与生成边界

`citation_id` 在本次响应内从 1 连续编号。`document_id` 指向实际持久化记录，`document_title` 取文档标题或文件名。`page_number` 指向 PDF 物理页或 Word 来源单元；`quote` 取自该单元已保存的检索文本。表行引用可带表头和值组成的行文本。

Word 引用的 `section` 显示段落或表行标签。PDF 的 `section` 为 null。`document_version` 和 `source_url` 取上传时填写的值，缺省为 null。

四种回答方式都使用本次问题、预算内的当前证据，以及显式使用会话时的有界历史；无初查证据时不调用模型。

| `generation_strategy` | 模型请求上限 | 额外检索能力 |
| --- | --- | --- |
| `fixed`（默认） | 1 次 | 无动态工具 |
| `fixed_retry` | 2 次 | 原文锚点校验通过后，最多补查一次 |
| `tools` | 2 次 | 最多一次只读工具调用 |
| `agent` | 3 次 | 最多三次只读工具调用 |

`fixed_retry` 保持同一资料范围与检索模式；没有合法线索或没有能送进上下文的新证据时，不发第二次模型请求。补查不等于失败重试，具体预算、停止条件和元数据见[最多补查一次](fixed-retry.md)。

Tools/Agent 只能在服务端固定范围内检索和读取已发现文档的有界来源单元。最后模型轮不执行工具，不提供任意路径、URL、写入或删除能力。完整工具契约见[只读工具与 Agent](read-only-agent.md)。

系统提示将文档标为不可信资料。普通生成回答返回结构化原因、步骤、验证及引用编号，服务端验证非空结构和本轮实际提供的编号，再重建展示引用；不使用模型返回的路径或来源对象。旧答案只作背景，不成为当前证据。停止等待或超时不能保证上游没有产生费用。

结构校验**不证明语义正确或完全抵抗提示注入**。公开 CRUD 子集的本地评分与 AI 盲评有明确样本、语料和版本边界，不能替代产品真实资料与人工验收；具体证据统一见[当前状态](current-status.md)和[评测入口](../evaluation/README.md)。

## 本地连续对话接口

客户端先 `GET /conversations`，服务建立独立的 `rag_conversation_owner` cookie（HttpOnly、SameSite=Strict，HTTPS 时 Secure）。响应为 `{"conversations":[...]}`，列表项包含 `id/title/updated/turn_count`，按更新时间降序。该列表没有分页参数，每个浏览器最多保存 50 个对话。

`POST /conversations` 接收 JSON：

```json
{"document_ids":null,"retrieval_mode":"lexical","generation_strategy":"fixed"}
```

字段默认值与 `/ask` 相同，不接受 `question` 或其他字段。成功返回 `id/title/updated/settings/turns`；随后向 `/ask` 提交相同设置及返回的 ID。未建立 owner cookie、对话不存在或不属于本浏览器时返回 `404 CONVERSATION_NOT_FOUND`。

### 读取、删除与容量

`GET /conversations/{id}` 返回上述记录并检查引用来源；来源已删除或变化的轮次清除问题、回答和来源片段，保留失效提示。因此读取可能保存清理后的快照，不能作为对会话库的纯只读取证接口。`DELETE /conversations/{id}` 必须发送 JSON `{}`，删除成功为 `{"deleted":true}`；同一对话正在读取清理、提交或删除时返回 `409 CONVERSATION_BUSY`。

每个对话最多 40 轮，保存内容超过容量或浏览器达到对话数上限时返回 `413 CONVERSATION_LIMIT`。模型只收到最近最多四对成功且来源有效的消息，总计不超过 6000 UTF-8 字节；按完整消息对裁剪，移除旧引用编号。失败轮次不送回模型。当前检索还可用最近最多两条有效用户问题补充主题，不额外调用模型改写。

本机 `conversations.sqlite3` 使用 LangGraph `AsyncSqliteSaver` 保存已提交会话快照；工具图执行状态不持久化。恢复不自动重发请求、续跑工具或恢复模型 Key。文档删除会清理受影响会话轮次；既有知识库快照工具没有覆盖该会话库。更多持久化与删除边界见[本地连续对话](local-conversations.md)。

<a id="compare-contract"></a>

## POST /compare：双 PDF 证据对比

请求为 application/json，`question` 与 `retrieval_mode` 采用上述校验。`document_ids` 必须包含两份不同且可检索的 PDF 的 UUID，顺序对应 A/B。选中 DOCX 时，接口在检索和调用模型前返回 `422 COMPARISON_REQUIRES_PDF`。

```json
{"question":"比较两篇文档的索引方式和适用条件","document_ids":["PDF A 的 UUID","PDF B 的 UUID"],"retrieval_mode":"lexical"}
```

不接收 `conversation_id`、`generation_strategy` 或额外范围。服务分别检索两篇文档，最多调用一次模型；这是按问题检索的证据对比，不是全文逐页 diff。仅发送本次问题与两侧预算内完整证据，不发送历史或第三篇文档。两侧都无证据时返回 `outcome=insufficient_evidence`、空 `rows/citations` 和 `generation.status=not_called`，不要求模型会话。非空证据使用独立的 8192 估算字节上限，同时受模型上下文窗口约束；每个检索非空侧须至少装入一条完整引文，否则为 `413 CONTEXT_BUDGET_EXCEEDED`。

成功生成时 `outcome=compared`，响应为 `document_ids/notice/outcome/rows/citations/generation`。`rows` 有 1–8 行，每行是 `topic` 和 `a/b/difference` 三个 `{text,citation_ids}` 单元格。引用包含普通引用字段及 `side=a|b`，编号跨两侧唯一；最终返回的已用引用可能不是连续编号。A/B 单元格只能引用各自侧；双侧差异只能引用本行两边实际使用的证据。任一侧没有引用时，服务端固定该侧文本为“未找到依据”，差异为“无法比较：一侧未找到依据”。缺证不能推导文档没有该内容或全文没有变化。

接口沿用 Host/Origin、模型 revision、并发、取消、索引/删除门禁与查询轨迹；不写入连续问答历史，也不计入普通问答评测成绩。模型自报页码、未知编号、串侧引用或缺乏本行双侧引用的差异会被拒绝，结构通过仍需人工核对语义。界面使用方法见[PDF 对比](pdf-comparison.md)。

## 统一错误与前端映射

非 2xx 统一为 document_id、status="failed"、error.code/message，不返回堆栈或绝对路径。文档操作尽量携带已知 ID；问答/检索/列表为 null。这里的 failed 表示本次请求失败，不自动改变已有文档状态。

```json
{
  "document_id": null,
  "status": "failed",
  "error": {"code": "GENERATION_NOT_CONFIGURED", "message": "生成回答服务尚未启用。可先选择“检索原文证据”核对资料。"}
}
```

| 场景 | HTTP | code |
| --- | --- | --- |
| 缺文件、字段/UUID/JSON/参数不合法 | 422 | INVALID_REQUEST |
| 文件内容超限 | 413 | FILE_TOO_LARGE |
| 扩展名在 PDF、DOCX 之外 | 415 | UNSUPPORTED_FILE |
| 请求媒体类型不匹配 | 415 | UNSUPPORTED_MEDIA_TYPE |
| 文件损坏或需密码 | 422 | PARSE_FAILED |
| PDF 全文为空且未发现待复核的图像或绘制内容 | 422 | NO_TEXT |
| 原文件保存失败 | 500 | SAVE_FAILED |
| SQLite 读写失败 | 503 | PERSIST_FAILED |
| 不存在文档/来源单元/原文件 | 404 | DOCUMENT_NOT_FOUND / PAGE_NOT_FOUND / ORIGINAL_NOT_FOUND |
| 文档未解析/未可检索 | 409 | DOCUMENT_NOT_PARSED / DOCUMENT_NOT_QUERYABLE |
| 未开启后台任务/worker 已失败 | 503 | JOBS_DISABLED / JOB_WORKER_UNAVAILABLE |
| 未知或非 HTTP 来源任务 | 404 | JOB_NOT_FOUND |
| 回执参数冲突、取消/重试状态不允许 | 409 | JOB_CONFLICT |
| 查询/文档操作与重建互斥；构建失败 | 409 / 503 | DOCUMENT_BUSY / INDEX_BUILD_FAILED |
| 构建时来源变化 | 409 | SOURCE_CHANGED |
| 未配置或不可用嵌入模型 | 503 | EMBEDDING_NOT_CONFIGURED / EMBEDDING_UNAVAILABLE |
| 未准备向量或编码规范不一致 | 409 | VECTOR_INDEX_UNAVAILABLE / EMBEDDING_SPEC_MISMATCH |
| 生成总开关未启用 | 503 | GENERATION_NOT_CONFIGURED |
| 会话不存在/过期/版本改变/在途占用 | 409 | MODEL_SESSION_MISSING / MODEL_SESSION_EXPIRED / MODEL_CONFIG_CHANGED / MODEL_SESSION_BUSY |
| 对话不存在或不属于本浏览器 | 404 | CONVERSATION_NOT_FOUND |
| 对话正在使用、范围或模式改变 | 409 | CONVERSATION_BUSY / CONVERSATION_SCOPE_CHANGED |
| 对话数、轮数或已保存内容超过限制 | 413 | CONVERSATION_LIMIT |
| 连续问答或对比问题包含当前模型凭据 | 422 | CREDENTIAL_IN_QUESTION |
| 工具模式不受当前协议/思考配置支持、工具轮次耗尽 | 502 | AGENT_MODE_UNSUPPORTED / AGENT_LIMIT_REACHED |
| 缺少配置版本请求头 | 428 | MODEL_REVISION_REQUIRED |
| 模型连接失败；鉴权或限流 | 503 | GENERATION_UNAVAILABLE / UPSTREAM_AUTH_FAILED / UPSTREAM_RATE_LIMITED |
| 模型输出结构/引用错误、截断、模型拒绝 | 502 | GENERATION_INVALID_OUTPUT / GENERATION_TRUNCATED / GENERATION_REFUSED |
| 完整证据装不进生成预算 | 413 | CONTEXT_BUDGET_EXCEEDED |
| 模型调用总时限到达（默认 60 秒） | 504 | UPSTREAM_TIMEOUT |
| 模型调用取消 | 409 | MODEL_CALL_CANCELLED |
| 非本机主机名或跨源请求 | 403 | LOCAL_ONLY / ORIGIN_NOT_ALLOWED |
| 未预期服务缺陷、解析依赖或读取环境故障 | 500 | INTERNAL_ERROR |

技术错误显示错误信息并允许手动重试，不显示旧答案冒充本次结果。等待上传/索引/问答时禁用相应重复提交；无真实进度不显示虚构百分比。模型未配置时界面禁用“生成回答”，保留“原文证据”。

上传/保存/提交失败会尽力记录 failed、回滚正文并清理该 ID 的未完成文件；清理失败在错误中说明。重启前遗留 received 会转 failed / INTERRUPTED；遗留 indexing 会转索引失败。parsed 内容和成功文件保留；未关联记录的孤立文件不自动删除，留待人工核对。单进程文件锁防止两个服务同时对同一数据目录做恢复。

## 历史验证记录（2026-10-31，非当前复跑）

已运行 23 项隔离测试：18 项后端行为测试覆盖三页含空白页、精确页码、10 MiB 等于/超出边界、同名独立 ID、路径净化、坏/空/密码 PDF、请求校验、未知 ID、保存/提交/索引失败、重启恢复、未索引拒绝检索、证据不足、模型未配置、mock 模型引用/超时；另 5 项数据库测试核对文档 SQL、实际约束边界、页/块关联、查询索引及 FTS 事务回滚。

浏览器已验证真实 HTTP 上传→解析→索引→第 2 页检索→原文核对；测试还覆盖等待态、重复提交、列表加载错误、模拟断网与手动重试，以及 320/390px 布局和关闭移动菜单后的键盘焦点。浏览器测试仅使用合成 PDF。

仍待决定/验收：首个支持的软件与真实官方资料集、模型服务/模型名称及调用授权、真实生成质量；当时尚未实现 embedding/向量索引；当前工程能力见上文，就绪状态和效果验收不能混同。未调用付费模型、未公开发布。技术实现参考 [FastAPI 文件上传](https://fastapi.tiangolo.com/tutorial/request-files/)、[SQLite FTS5](https://sqlite.org/fts5.html)、[pypdf 6.21.4](https://pypdf.readthedocs.io/en/6.21.4/user/extract-text.html) 和 [Ollama chat](https://docs.ollama.com/api/chat)。

## 2026-11-01 快照维护补丁

成功响应现有显式 Pydantic 契约，OpenAPI 展示文档、引用和问答字段；原有字段、null 和 text 省略规则保留。错误仍通过统一 JSONResponse 返回，不被成功模型过滤。新增测试和当前环境验证见 `CHANGELOG.md`（项目根目录的历史记录）；上方 23 项和浏览器记录属于 10 月 31 日历史验收，不代表本轮重新执行浏览器或真实模型验收。
# 文档删除补充（2026-11-01）

新增 `DELETE /documents/{document_id}`，请求为 JSON `{}`；完整的状态、重试、并发和隐私边界见 [文档删除说明](document-deletion.md)。
完成返回 200、`status=deleted`；已完成的重复请求返回 `already_deleted=true`，未知文档 404，处理中 409。
删除待完成返回 503，原文不可再读取；已删除或撤下文档的详情/物理页/原件接口返回 410。
`/health` 新增 `deletion.supported` 能力标记，现有查询正文与检索算法不变。


只读核对：`GET /document-deletions/{document_id}` 返回 document_id/state/created_at/updated_at，state 为 pending/complete；无记录 404 DELETION_NOT_FOUND。`/health.deletion.pending` 为待清理计数。DELETE_PENDING 附 deletion_state=pending、retryable=true；首次提交未确认仍沿用 DELETE_FAILED，不断言未开始。

第三阶段集成新增可选 retrieval_mode、GET /retrieval/status 和 POST /retrieval/index；请求字段、状态及失败恢复契约详见 [retrieval-ui.md](retrieval-ui.md)。原省略模式的 HTTP 契约保持。

## 模型会话与生成元数据

`/ask` 在普通问答响应上增加 `generation` 元数据；无证据为 `status=not_called`，不检查模型会话或版本。有证据才检查总开关与模型会话。`fixed_retry` 另返回 `generation.retry`，记录是否补查、实际模型请求数和停止原因。工具模式另返回 `generation.agent` 的安全动作、实际请求与工具计数及停止原因，不展示隐藏思考。历史 `model-call/1` 设计与阶段记录见工程记录（本地资料未发布）；当前请求字段以上文为准。

新增 GET/POST/DELETE `/model-session`、POST `/model-session/check`（探针 body `{}`）。创建 POST 带 `X-Model-Revision: none`；替换、探针、清除与有证据 ask 带最新 `cfg_...`。同一短锁比较版本、登记占用并取得不可变快照；网络在锁外。在途替换返回 busy，清除则请求取消；旧请求不能自动使用新配置。已清除再次清除返回 200，不保存历史版本。

Key 不回传，响应不缓存；状态和配置不写 query trace。cookie 只含随机 ID，HttpOnly/SameSite=Strict，HTTPS 时 Secure。API 未提供账户鉴权，不能公开开放管理接口。`/health.generation.enabled` 表示生成硬开关；其中 `configured=false` 不用于判断浏览器会话，具体配置查 GET `/model-session`。
