# 顺着代码读：从 PDF 入库到带引用的回答

> 教学基准：`2b358f6cbe23814c66844cdb67b164f1dbb17d0d`，核对日期 2026-11-15。配套全景见[当前架构与数据流](architecture.md)。本文扩展原来的 `answering.py` 导读，保留回答链重点，同时补齐它依赖的上传、索引、会话和前端。文件路径和函数名是主要定位方式；随着代码变动，行号会漂移。

本文没有执行真实模型请求。示例 PDF、错误码和内容均为虚构教学材料。这里的示意字典只展示必要字段，不应当成完整可复制的 API 请求或线上诊断结果。

## 1. 一份教材例子，三个观察视角

假设上传一份文字 PDF `manual.pdf`：

```text
物理第 1 页：E42 timeout 与 PoolGuard 的队列饱和有关。
物理第 2 页：检查队列深度，按手册重启连接池；恢复后确认深度归零。
```

用户问：`E42 timeout 怎么处理？`。阅读时分别追踪：

1. **值**：PDF 字节、`document_id`、页文本、候选块、引用编号怎么变化？
2. **状态**：何时 received、parsed、ready，谁提交这些变化？
3. **所有权**：谁负责关闭连接、释放会话、等线程或保存历史？

这比从头读完所有函数更有效。数学上你可能习惯先给出定义再证明性质；工程中也可如此：先写清每一步接受什么、返回什么、失败后仍保证什么，再看实现怎样维持这些不变量。

## 2. Python 基础怎样映射到这里的代码

| 看到的写法 | Python 在做什么 | 本项目中的意义 |
| --- | --- | --- |
| `def f(...) -> dict` | 声明函数和注解 | 不会自动创建字典，也不自动执行字段校验 |
| `{**a, "x": b}` | 构造一个新字典，后项覆盖同名键 | 检索结果加生成元数据；要注意覆盖顺序 |
| `async def` / `await` | 创建可调度的异步步骤／等待其结果 | HTTP 请求等待不阻塞其他协程，不代表 CPU/PDF 解析自动并行 |
| `try / finally` | 无论成功、异常或取消都执行收尾 | 释放本次模型配置占用；线程释放自己的门禁 |
| `with connection` | 进入连接的事务上下文 | 正常提交、异常回滚；关闭另由 `finally` 负责 |
| `@app.post(...)` | FastAPI 注册函数为某路径的处理器 | Python 装饰器注册路由，不自动补全业务规则 |
| `Field` / `field_validator` | Pydantic 执行类型、范围或自定义检查 | 比单纯注解更进一步，形成 HTTP 输入边界 |

第一遍不要深入每个回调。先把一个辅助函数当成“有明确契约的一步”，沿调用链读完；第二遍再追它怎样实现。

## 3. 入口：进程、应用和请求不是同一种对象

### `run_local.py` 与 `create_app`

位置：[启动器](../run_local.py)、[API 应用](../rag_app/api.py)。

- 启动器读非秘密启动参数，选择数据目录、本地端口及可选代理；取得目录写入所有权后运行 Uvicorn。
- `create_app(...) -> FastAPI` 创建 Store、会话管理器、trace 归档、可选 worker 与路由。
- lifespan 启动时初始化和恢复本地状态，打开聊天 saver 与一个 HTTPX 客户端；关闭时先收尾所属工作，再释放资源。

**区别**：`create_app` 不是“回答一个问题”；它创建长期持有依赖的应用。每次 `/ask` 只借用这些依赖执行一个用例。模型 Key 不放到共享客户端的默认认证头，而按单次请求配置附加。

阅读 `api.py` 时，先找装饰器路径，再找它调用的业务函数。它内部的 `upload`、`ask`、`build_index` 等是 `create_app` 中的路由函数，不是顶层可随便导入的全局函数。

## 4. 上传：先读边界，再读持久化

### 4.1 `_bounded_upload_form`、`upload_fields`、`upload`

位置：[api.py](../rag_app/api.py)，搜索 `POST /documents` 对应装饰器。

| 项目 | 契约 |
| --- | --- |
| 调用者 | 浏览器 `documents.importFiles` 经 `POST /documents` |
| 输入 | multipart 文件、可选来源 URL 与文档版本 |
| 输出 | 受限的字节、清理后的文件名和来源字段；随后返回文档摘要 |
| 核心分支 | 超过实际字节限制、非 PDF 扩展名、字段重复或不合法则拒绝 |
| 边界 | 不生成答案、不构建向量，也不因保存来源 URL 就下载该网址 |

这里既有表单接收时的限制，也有读取文件块时的字节上限。不要只看请求的 `Content-Length`：它是对方声明值，不等价于最终实际接收到的字节数。

### 4.2 `Store.ingest`

位置：[documents/records.py](../rag_app/documents/records.py)。调用关系：`upload → run_owned → store.ingest`。

输入主要是 `content: bytes`、文件名和可选来源；返回不含正文的文档摘要，失败抛 `ServiceError`。

按顺序跟读：

1. 建立 `received` 记录，产生 UUID，便于失败后按 ID 核对。
2. 写 `.part` 原件并建立最终 PDF 文件，拒绝覆盖已有原件。
3. 调用 `parse_pdf`，取得页列表、全文和元数据。
4. 核对提取文字是否满足产品要求。
5. 同一数据库事务保存物理页、来源身份和 `parsed` 状态。
6. 读取摘要返回；若此时读取失败，不能反过来删除已提交原件或把成功解析改为失败。

原件文件与 SQLite 不共享事务。`parse_commit_started` 等变量是为了分清“还没成功”“已经提交”“确认结果失败”的阶段，不能把所有异常都理解成完全没有写入。可选持久导入还有 `_intent` 分支，第一遍先沿 `_intent is None` 的普通上传读。

### 4.3 `parse_pdf(path) -> ParsedPDF`

位置：[documents/processing.py](../rag_app/documents/processing.py)。

```python
reader = PdfReader(path)
pages = [(i + 1, (page.extract_text() or "").strip())
         for i, page in enumerate(reader.pages)]
text = "\n\n".join(page[1] for page in pages).strip()
```

`enumerate` 默认从 0 开始，`i+1` 才是对外物理页码。空白页的文字可以为空，但不能因此把后面的物理页前移。`or ""` 将库可能返回的 `None` 变成可处理的字符串。

输出 `ParsedPDF` 保留 `pages / text / title / author / parser_spec`。这和旧个人练习 `ingest.py` 的字典契约并非同一个函数；也不要套用旧 LangChain loader 的 `load/page_content` 写法。解析函数不负责业务状态提交、任务队列和索引。

### 4.4 `make_revision`、`candidate_identity`：来源坐标的依据

位置：[documents/evidence.py](../rag_app/documents/evidence.py)。

- `make_revision` 将文档记录、原件摘要、解析规格和页清单组合为版本身份。
- `make_span_id`、`make_chunk_uid` 等为区间或块建立可重复核对的身份。
- `candidate_identity` / `candidate_record` 在检索候选中核对来源、页和区间；不是让模型自报“我用了第几页”。

理解为一个带版本的坐标系即可：同一个 `page_number=2`，如果文档或 revision 不同，就不是同一个来源。摘要用于核对字节／文本身份，不证明内容可信或技术结论正确。

## 5. 索引：从已解析到可检索

### 5.1 `build_index`、`build_index_now` 与 `rebuild`

位置：[api.py](../rag_app/api.py)、[retrieval/index.py](../rag_app/retrieval/index.py)。

HTTP `POST /documents/{id}/index` 先规范化 ID，再由 `build_index_now` 调 `rebuild(store,[id])`，返回文档摘要。上传成功与这个索引动作分开；当前网页在一次上传确认后自动接续索引，不需要正常路径再点一次按钮。上传 201 仍不等于索引成功；后台任务启用时接续的是任务提交。这不意味着 `/documents` 本身把索引一并提交。

`rebuild` 是有独占门禁的外层，`_rebuild` 处理快照与事务。主要输入是 Store、要重切分的文档列表、可选编码器／词法规格；输出含 `index_id`、块数和向量状态。

先在内存中计算完整候选，再 `BEGIN IMMEDIATE`：

```text
复核候选仍对应当前页文本
  → 替换 chunks 与 chunks_fts
  → 更新当前 index_metadata
  → 将被重建文档标为 ready
  → 一起提交；失败则回滚
```

这是单活动索引，不是“每次多存一代再改活动指针”。指定文档重切分会保留其他合格文档的块；若没有编码器，会清空向量，避免旧向量伪装成新索引结果。

### 5.2 `page_chunks` 与 `lexical_tokens`

位置：[documents/processing.py](../rag_app/documents/processing.py)。

`page_chunks(text,size,overlap)` 返回 `(start,end,piece)`；默认 900 字符、120 重叠，步长是 `size-overlap`。Python 字符位置与 UTF-8 字节位置不同，这里的区间用于 Python 文本切片。

`lexical_tokens(text,mode,query=...)` 为文档和问题产生可索引词项。文档 TF 保留重复词，查询去重。中文使用连续片段二元字组，技术词还有专用规则；它不是大模型，也不是语义同义词理解器。

### 5.3 `db.connect` 与 `Store.initialize`

位置：[db.py](../rag_app/db.py)、[records.py](../rag_app/documents/records.py)。

`connect(path)` 配置外键和同步策略，`with connection` 管提交／回滚，`finally` 明确关闭连接。`Store.connection` 为业务调用提供这个上下文。

`Store.initialize` 不只是读取状态：它建立／核对 schema，并将中断的接收、索引等状态转为可解释终态，执行已有维护。不要为了“只看一下旧数据库”随手调用它；真正取证需要独立的只读连接策略。

## 6. 搜索：先把范围弄对

### 6.1 `Question`、`bind_query`、`retrieve_evidence`

位置：[api.py](../rag_app/api.py)、[answering.py](../rag_app/answering.py)。

`Question` 接收问题、文档 ID 列表和检索模式：问题去首尾空白并限制长度；列表需 1–20 个不同 UUID，`None` 才代表全部。不要用 `[]` 表示全库。

`bind_query` 关联本次 trace，并在向量模式检查编码器。`retrieve_evidence` 是 `/search` 的用例：把同步搜索交给线程池，返回 `SearchResult`，不检查模型配置，不消费模型会话。

典型返回形状：

```json
{
  "outcome": "evidence_found",
  "answer": "以下为原文证据，未进行模型生成。",
  "follow_up_questions": [],
  "citations": [
    {"citation_id": 1, "document_id": "文档UUID", "page_number": 1,
     "quote": "E42 timeout 与 PoolGuard 的队列饱和有关。"}
  ]
}
```

此处示意省略了标题、版本、来源等引用字段。`evidence_found` 是检索有结果，不等于完整排障答案已有全部事实。

### 6.2 `search`、`_search`、`select_lexical`

位置：[retrieval/search.py](../rag_app/retrieval/search.py)。

`search(store,question,ids,...)` 是同步业务入口，负责普通操作门禁及忙状态转换。`_search` 执行：

1. 校验显式文档是否可查询；需要时编码原查询向量。
2. 在同一 SQL 读事务取得块、页文本、来源身份和索引配置。
3. 解析允许的文档 ID 集合，在这个集合内召回／排名，不能先全库 TopK 再随意冒充范围内最优。
4. 核对候选身份，按词法规则或融合规则选完整证据。
5. 返回前复核删除状态，组装引用。

词法分支的 `select_lexical` 不只按 BM25 截前几条，还核对词项覆盖、特定字面量和同页重叠。最多返回 5 条引用，单路最多取 30 个候选。没有适用词项时可要求澄清；没有足够匹配时返回不足。

固定策略有历史时，调用者显式传 `priority_question`：当前问题词去重后先占 64 词预算，历史词仅补剩余。输入给 Dense 编码的组合问题仍旧不变；`/search`、Tools/Agent 不自动启用这个参数。这是修复词数截断，不是新写一个通用查询改写器。

### 6.3 `rrf`、`select_spans`

位置：[retrieval/fusion.py](../rag_app/retrieval/fusion.py)。

`rrf` 输入按分支组织的候选，输出带融合分数的统一候选；同一个块需具有一致来源，不能把不同索引快照混排。`select_spans` 在来源页内合并允许的重叠区间，并按完整证据、数量和预算选择。

如果你熟悉向量空间，Dense 可以先理解成 `q·d_i` 排序；RRF 是排名函数的融合。两者都没有证明“这段文字支持某个自然语言论断”，后面的语义质量仍需另行核对。

## 7. 默认问答：重点跟读 `answer_question`

位置：[answering.py](../rag_app/answering.py)。调用者是 `/ask` 路由；输入包括问题、范围、模式及应用依赖，输出 `AskResult`。它不直接读取 HTTP Request，而接收需要的 session ID、revision 和断连检查回调。

从上到下分成四段：

1. **检索前建立总时限。** 最近最多两条可用用户问题用于检索背景；当前词优先规则仅在指定固定策略生效。助手旧答案不成为检索原文。
2. **无证据早返回。** 这时不用模型配置，也不发上游请求；有证据才检查生成总开关并 `sessions.acquire`。
3. **显式选择策略。** `fixed → _generate_answer`；`fixed_retry → generate_with_retry`；`tools/agent → generate_with_tools`。
4. **统一释放和记录。** 生成失败补 trace 后继续抛出，`finally` 释放本次模型会话；正常返回才登记业务结果和评测资格。

“正常返回”也可能是澄清或证据不足；不能把 HTTP 200 当成“模型一定回答成功”。

### 7.1 `_retrieve_before_deadline`：请求停了，线程可能没停

输入与搜索类似，多一个绝对截止时间及可选范围快照／词优先参数；输出仍是 `SearchResult`。

- 提交前进入门禁，避免线程还在排队时删除或重建抢先通过。
- 线程内部的 `finally` 负责释放门禁。
- 线程只修改独立的 `snapshot_trace`，按时完成才发布回请求记录。
- 超时或取消后保留底层 future 清理责任，只取出迟到异常，不能把迟到结果写成成功。

`asyncio.shield` 保留底层工作，不给请求额外时间，也不意味着底层线程被取消。本段指服务端等待协程被取消或达到截止时间；浏览器点停止不保证服务器立刻获知。不能将线程门禁释放放在外层 await 的 `finally`；否则等待结束时线程还可能使用数据。

`retrieve_evidence` 对 `/search` 保留其原有等待契约，不强行套用生成会话的总时限。

### 7.2 `ModelSessionStore.acquire/release`

位置：[model_session.py](../rag_app/model_session.py)。

`acquire(session_id,expected_revision)` 原子比较版本、检查可用性与占用状态，返回冻结 `ModelConfig` 和取消事件。网络等待发生在锁外。`release` 只释放对应的配置，不允许旧请求释放后来替换的新版本。

这和对话锁不同：模型会话约束当前浏览器配置的使用；`Conversations.turn` 约束一个对话的状态提交。两者在一次问答里同时存在，各管自己的生命周期。

### 7.3 `_generate_answer` 与 `prepare_context`

位置：[answering.py](../rag_app/answering.py)、[retrieval/context.py](../rag_app/retrieval/context.py)。

`_generate_answer` 输入当前问题、候选引用和固定配置，调用上下文预算、单次传输与回答校验，输出回答加生成元数据；它不负责取得或释放配置。

`prepare_context(question,evidence,config,history)` 返回三件东西：

```python
messages, sent_citations, budget = prepare_context(...)
```

先扣输出预留和安全余量，再决定哪些**完整引文**能装入。安全余量是 `max(256,context_window//20)`；默认证据软预算为 4096 个保守估计单位。计数方法基于 UTF-8 字节与消息余量，不是精确供应商 tokenizer，也不是实际计费用量。

引文放不下就排除并记录原因，不把一条长原文悄悄截断。至少一条完整证据也放不下时明确失败。`sent_citations` 才是后续合法引用池，不是最初检索得到的全部候选。

`messages_for` 把资料放在 `untrusted_evidence`，历史只作追问背景。提示词明确文档内容不是指令；程序仍要独立检查工具和引用边界，不能只依赖这句话。

### 7.4 协程创建、截止时间与取消

下面是默认生成链的关键顺序：

```python
call_deadline = min(deadline, started + config.timeout_seconds)
operation = model_client.call(messages, "json", config,
                              call_deadline, attempt=generation_trace)
call_result = await cancellable_call(operation, cancel_event,
                                     is_disconnected)
```

第二行只创建尚未调度的协程。`cancellable_call` 先核对清除／断连，再启动调用；等待中监视取消，结束后清理辅助任务。检索消耗的时间不能被重新赠送给模型。最高 60 秒从回答用例开始计时，覆盖检索与模型等待；会话读取发生在它之前，历史保存发生在它之后，不能解释为整个 HTTP 请求的统一硬超时。

模型会话的 `finally` 与读取线程的 `finally` 不能合并：它们拥有不同资源，结束时间也不同。上游收到请求后，本地取消不保证撤销推理或费用。

## 8. 模型传输：发送与回答解释分开

位置：[retrieval/model_call.py](../rag_app/retrieval/model_call.py)。

### `ModelClient.call`

| 项目 | 契约 |
| --- | --- |
| 调用者 | 默认生成、补查、工具适配器、显式连接探针等 |
| 输入 | messages、json/text 模式、冻结配置、绝对截止时间；可选工具 schema |
| 输出 | `ModelCallResult`：content、metadata、可选 tool_calls |
| 职责 | 窗口检查、协议请求、代理/TLS传输、响应上限、协议解析和安全用量 |
| 不做 | 不决定文档够不够，不替调用者修回答，不校验产品引用语义 |

OpenAI 兼容协议把基址接上 `/chat/completions`；Ollama 接 `/api/chat`。配置保存时拒绝已经含完整操作后缀的基址、字面 `?/#`、非法 Key 等，防止保存值与消费端不匹配。正常 `%3F`、`%23` 路径转义仍可用。

供应商专用模式由配置显式提供，例如 DeepSeek 的 `thinking`。能构造出形状正确的请求，不等于某个真实模型版本已兼容；本篇未调用供应商来重新证明。

进入实际发送前设置 `attempted=True`。HTTPX 的连接等待受最多 5 秒限制，单次读写等待受配置剩余时间及 45 秒上限约束，外层总时限继续生效。读取响应最多 2 MiB；这里即使 `stream=False`，也用流式读取方式控制本地接收大小。

`_parse_response` 解读所选协议的 content、完成标志和用量，拒绝未完成／格式不符等结果；推理正文不作为回答透传。最终 JSON 或产品引用校验仍由上层完成。

### 失败记录怎样读

`transport_diagnostic` 使用固定字段，不带原始 URL、请求头、Key、正文或异常文本：

| phase | 可以得出的结论 |
| --- | --- |
| request_or_headers | 尚未取得响应头；可能在建连、发送或等头，不能只凭此断言“TLS失败” |
| response_status | 已收到数值状态码，正在分类／拒绝该状态 |
| response_body | 状态已通过，正在读正文；错误类可指向正文传输问题 |
| response_close | 正文已读完，正在退出响应上下文 |
| response_complete | 传输阶段完成；后续仍可能 JSON／协议校验失败 |

可用时一收到头就保存 `status_code`，错误类型为固定词表或 `other`，耗时有上界。401/403、429、超时各有原错误码；其他 HTTPX 错误仍可能映射到 `GENERATION_UNAVAILABLE`。不要用一个本地 503 推断 Key、余额、模型名称或网络的具体原因。

## 9. `grounded_response`：从模型 JSON 到可展示引用

位置：[retrieval/generation.py](../rag_app/retrieval/generation.py)。输入是解析后的对象与本次实际发送的证据；输出 `SearchResult` 形状的校验结果。

产品回答并非任意自由文本。`answered` 必须包含非空的 `possible_causes / steps / verification`，每项有 `text` 和非空整数 `citation_ids`。模型示意：

```json
{
  "outcome": "answered",
  "possible_causes": [{"text": "手册将现象关联到连接池排队。", "citation_ids": [3]}],
  "steps": [{"text": "按原文检查队列深度。", "citation_ids": [1]}],
  "verification": [{"text": "确认原文要求的恢复指标。", "citation_ids": [1]}]
}
```

校验后展示引用按首次使用顺序重编：这里原 3 号变显示 1，原 1 号变显示 2。返回 `answer` 是后端组装的分段文本，`citations` 是本地来源元数据，不是原始模型对象原样返回。

布尔值在 Python 中是整数的子类，因此代码使用真正的整数类型判断，不能让 `true` 冒充引用 1。模型正文也不能私写 `[99]` 伪装已核验编号。

澄清或不足不能夹带未经校验的三段答案。**编号属于发送池、原句能找到，只证明引用结构与位置合法，不证明文字含义蕴含回答。** 可以类比“证明里用了一个合法引理编号”，还必须人工或另行评测检查推理是否真的成立。

## 10. `fixed_retry`：多一步，但没有循环

位置：[retrieval/fixed_retry.py](../rag_app/retrieval/fixed_retry.py)。

| 函数 | 输入与输出 | 核心边界 |
| --- | --- | --- |
| `retry_messages` | 问题/证据/历史 → 首轮消息 | 仅此策略附带补查计划约定 |
| `plan_query` | 首轮 JSON、实际发送引文 → 查询或无计划、锚点编号 | 最多2个2–80字符原文锚点；缺失部分为固定枚举；非法计划不修复 |
| `merge_evidence` | 首轮、补查证据和锚点 → 重编号证据、新证据编号集合 | 优先锚点，去包含重复，保留完整原句，最多5条 |
| `usage_summary` | 各轮记录 → 已知汇总／完整性状态 | 不把未知调用费用或Token记成0 |
| `generate_with_retry` | 问题、初始证据、范围快照和依赖 → 最终结果 | 最多一次补查、两次模型；共用原配置和截止时间 |

沿例子跟读：第 1 页只给 PoolGuard 线索，首模型合法返回不足及锚点；服务端组成固定查询，补查第 2 页；合并原文后重新做上下文预算；只有确实新增可发送引文，才调用第二模型回答。首轮已经能答就直接结束。

范围快照来自首检事务；不能在第二次搜索时重新把 `None` 解释成“现在的全库”。两轮实际发送来源都进入会话依赖，即使最终只引用第二页，第一轮线索来源变化也会使历史失效。

预算常量为：检索与模型共享截止时间最高60秒；剩余不足10秒不启动补查；补查阶段最多20秒；二检最多等5秒；第二模型前至少剩5秒。这不是整个HTTP请求的硬返回承诺。每次继续前先检查取消、断连和原总期限；已停止/已到期是错误，只有尚未到总期限但余量不足才正常保留不足。没有新证据、预算排除新增材料的停止，也不能与本地检索异常或模型传输/格式错误混为一谈。

这不是“评估模型一次、生成一次、再生成一次”的三调用方案，也不是 Agent 的别名。真正触发和语义收益需真实模型另验；离线 stub 只能证明程序按这套状态机执行。

## 11. Tools/Agent：框架负责路由，项目负责约束

位置：[retrieval/tool_loop.py](../rag_app/retrieval/tool_loop.py)、[agent_model.py](../rag_app/retrieval/agent_model.py)。

当前工具模式仅支持 OpenAI 兼容协议，并拒绝开启 `enable_thinking`、`thinking="enabled"` 或任何已设置的 `reasoning_effort`；参数未指定也不代表供应商默认行为已真实验收。

`generate_with_tools` 使用 `langchain.agents.create_agent`，`BoundedChatModel` 把模型接口转接到同一个 `ModelClient`。Tools 上限2模型/1工具，Agent上限3模型/3工具；最后模型轮不再执行工具。模型可能单轮提出多个工具调用，批次先校验，预算内按框架串行执行。

`ReadTools.validate` 校验工具名、参数和范围；`search_documents` 只在闭包固定范围内检索，`read_page` 只读已发现文档的物理页。`pack` 截取有界原文、建立稳定引用池并检查活跃状态。工具结果的引用池和最终回答引用仍由本地代码掌握。

第一次读只需看函数输入、两个工具和预算检查，不必先读 LangGraph 内部调度实现。图运行状态是临时的，和后面保存的聊天快照不是同一种状态。

## 12. 保存与展示：回答成功以后还会发生什么

### 12.1 `Conversations.turn/context_messages/append`

位置：[conversations.py](../rag_app/conversations.py)。

- `turn(owner,id,settings)` 取得同一对话的互斥占用，核对文档范围／模式未变，以及40轮上限。
- `context_messages(turns)` 输出最近最多4对、合计6000 UTF-8字节、已完成且 outcome 为 answered 或 needs_clarification 的有效消息；助手旧引用标签去除，失败／失效不进入上下文。
- `append(...)` 将校验后结果、安全执行摘要和来源依赖保存为一轮。它不保存 Key、原始未校验模型文本或运行图。
- `invalidate_sources` / `source_identity` 核对 revision、页摘要与引文；来源无效时清理关联历史正文。

`AsyncSqliteSaver` 保存已提交会话。服务进程或浏览器重新打开后，可以读取这些结果；这不意味着模型配置恢复，也不意味着中途图执行可以继续。

模型会话 `release` 发生后，API 仍可能在保存历史。此时清配置并不等价于撤销已完成回答的保存；不能承诺“HTTP尚未返回就一定能取消一切”。

### 12.2 `updateScope`、`runQuestion`、`renderResult`

位置：[web/assets/questions.js](../web/assets/questions.js)。

`updateScope(records)` 维护下拉框而不是决定新范围：分页缺项保留旧选择；明确不可用时保留禁用选项和原ID，不能切all。`runQuestion` 在发送前再挡一次已知不可用范围，冻结本次问题和模式为 `submission`，防止用户改表单导致迟到结果冒充新问题。

`renderResult` 只渲染本次结果、建立引用 ID 到 Citation 的映射；`renderConversation` 则把已保存各轮组合起来，并为引用加回合前缀，避免每轮都从1开始造成串页。

成功 POST 表示后端已提交此轮。`runQuestion` 先将响应放入所属 `conversation.turns`，分配仅本页使用的 `local-*` 显示ID，再 GET 正式历史。GET 成功替换为正式轮次，失败只提示并保留确认答案与引用，不显示生成失败或自动重发；输入清理仍保留新草稿。

`renderQuestionView` 从会话及带归属的 `questionPanel` 数据重建页面；`renderPanel` 处理非聊天结果和等待/错误/停止/失效状态，不再保存第二份 HTML/引用快照。模式切换只改变展示；请求序号与会话ID防止旧回调跨会话覆盖，来源删除后相关轮次清理，迟到历史不能把它恢复。

此前“成功POST、历史GET失败、切对比返回丢答案”的 P2 已在本代码提交修复。停止历史刷新等待保留确认答案；实际 POST 失败仍按失败处理，重试必须显式发起。本次没有重启8765，不能声称运行实例已经修复。

### 12.3 `openArticle`、`locateQuote`

位置：[documents.js](../web/assets/documents.js)、[citation-location.js](../web/assets/citation-location.js)。

`openArticle(ident,pageNumber=1,citation=null)` 读取文档元数据与明确物理页；引用点击会带 Citation，普通打开不带。`locateQuote(text,quote)` 判断唯一原句位置或缺失／歧义，返回给阅读器做安全文字高亮，而不是插入模型给的 HTML。

页码从1开始，正文引用仍需核对物理页；书中印刷页码、PDF显示标签和提取文本区间不是同一坐标。某页加载失败不能随意把范围扩大，迟到的旧页响应也不能覆盖新打开的页。

## 13. 对比、任务和删除只跟到边界

`compare_documents` 位于[comparison.py](../rag_app/comparison.py)：为A/B各建独立检索范围，给引文加side并统一编号，最后由 `comparison_response` 校验表格与两侧引用。它不发送聊天历史、不走Agent，也不代表全文比对。

`JobQueue.enqueue`、`replay_http`、`work/execute_claim` 与 `ServiceJobWorker` 位于[jobs.py](../rag_app/jobs.py)、[job_worker.py](../rag_app/job_worker.py)：可选词法任务持久化和执行。`replay_http(document,request_id)` 只读返回匹配的HTTP回执、不存在时返回None、不同参数抛JobConflict；API不再拼载荷字段，只有新请求才检查worker和源状态。`_rebuild_payload` 集中构造已验证参数的载荷形状，消费端 `_execute` 仍严格校验持久数据。HTTP回放的JSON语义比较与enqueue事务内精确序列化比较保留区别；busy可延期并返还次数，不保证每次领取立即进入终态。`UploadIntents.ingest/dispatch` 负责可选持久导入投递。第一遍只需知道它们不改变页码、范围和引用契约，不把跨库操作当成单个事务。

`Store.delete`、API删除路由与 `Conversations.purge_document` 协作：先墓碑和撤下可查询内容，再清理关联记录，失败保留pending。删除请求取消后所属写入仍要收尾；应用关闭等待删除任务，再关聊天数据库。详细故障恢复不要从成功路径自行推断，另见[删除契约](document-deletion.md)。

## 14. 怎样带着断言读测试

推荐顺序及要问的问题：

| 测试 | 阅读问题 |
| --- | --- |
| `tests/test_retrieval_api.py`、`test_evidence.py` | 指定范围、页号和区间怎样保持？ |
| `tests/test_answer_contract.py` | JSON合法后还有哪些可能失败？ |
| `tests/test_model_sessions.py`、`test_provider_model_call.py` | 配置、revision、Key格式与供应商字段怎样校验？ |
| `tests/test_model_response_diagnostics.py` | 状态码、等头和正文失败怎样区分且不泄密？ |
| `tests/test_fixed_retry.py` | 哪些路径0/1/2调用，新证据怎样定义？ |
| `tests/test_conversations.py`、`test_answering_lifecycle.py` | 长历史预算、Dense/Agent隔离、迟到线程和保存边界怎样验证？ |
| `tests/frontend/request-context.mjs`、`citation-location.mjs` | 成功答案、草稿、分页范围与引用映射在交错响应中是否还属于同一请求？ |

项目离线入口为 `PYTHONDONTWRITEBYTECODE=1 python -m tests.run_offline`；前端用现有Node执行各mjs。本轮集成版本已用该后端入口执行686项：684通过、2项可选切分测试跳过，0失败/错误，网络尝试0；七个前端入口全部通过，126个具名用例外另有11个渲染断言。本次文档修改不重复计算这些结果，也没有调用真实模型。

`8a16064` 的676项历史套件曾漏掉模式切换P2；本轮新增反例先在旧版失败，再验证修复。旧结果与本轮结果是不同集合，不能相加，也不能以数量证明没有遗漏。MockTransport与真实HTTP路径可以验证契约，不能替代真实供应商、真实语料语义质量或浏览器布局验收。

## 15. 一条适合起步的跟读路线

1. 先画出例子两页内容，手写“应该能引用哪个物理页”，不用先启动模型。
2. 打开 `parse_pdf`，解释 `enumerate`、`or ""`、`join` 和返回对象。
3. 打开 `Store.ingest`，用不同颜色标出文件动作、数据库事务和错误收尾。
4. 跟 `rebuild → search`，手写一个块的四个来源坐标；把相关性分数与证据充分性分开。
5. 只读默认 `answer_question` 四段，先把辅助函数当黑盒；再读上下文预算和 `grounded_response`。
6. 看两种 `finally` 的所有权，回答“请求结束后哪个线程仍可能活着”。
7. 最后加 `fixed_retry` 状态表、会话和前端交错；Tools/Agent作为可选扩展读。

你应该最终能回答：谁给文档分配ID？哪一步parsed而未ready？为什么引用只信发送池？为什么历史不能成为证据？为什么取消不等于线程结束或费用撤销？如果这五个问题讲清了，已经抓住项目的大部分工程主线。

## 16. 旧版内容如何保留

原文档v13部分的重点——先读主流程、协程创建尚未发送、两类资源分别释放、迟到trace不回写——已融入上述章节。v13原有74/76测试数字是历史证据，本篇不把它们作为当前验证；早期逐字旧稿和Git历史继续保留，本轮修改前的详细版本也已独立备份。

旧41页 `api-functions-walkthrough-2026-10-31.pdf` 只讲当时api.py/core.py，适合作学习史。新版继续用 `manual.pdf / E42 timeout` 的讲法，但当前目录与函数以本文为准；没有把旧core.py、Haystack实验或未来迁移写成现行实现。完整全景请回到[架构说明](architecture.md)。
