# 第二遍读代码：问答主线背后的边界

如果还没有跟完一次“发送 → 检索 → 生成 → 引用”，先读[第一遍导读](answering-walkthrough.md)。
这篇不要求从头读到尾。选一个你现在想弄懂的问题，再沿函数往下追。

代码核对基准为 `0dda41f4186c248ffbed568d9e7acf4970c5a524`。
下文沿用虚构的 `manual.pdf / E42 timeout` 例子，不代表真实模型已经跑通或给出了正确建议。

## 先选一个问题

- [遇到不熟悉的 Python 写法，应该怎样读？](#python)
- [请求开始前，应用已经准备好了什么？](#application)
- [PDF 上传成功，为什么还不一定能检索？](#ingest-index)
- [检索怎么保证范围和来源没有弄错？](#retrieval)
- [怎样拆开读默认问答，而不陷进每个回调？](#answering)
- [请求停止了，为什么后台工作还可能继续？](#cancellation)
- [模型传输失败，诊断能说明什么？](#transport)
- [生成和引用有哪些容易漏看的检查？](#grounding)
- [证据不足后，固定补查怎样多走一步？](#retry)
- [Tools 和 Agent 多了什么，没多什么？](#tools)
- [历史、草稿和引用怎样保持正确归属？](#conversation)
- [对比、后台任务和删除，应该追到哪里？](#other-flows)
- [最后怎样用测试检查自己的理解？](#tests)

<a id="python"></a>
## 遇到不熟悉的 Python 写法，应该怎样读？

先读它在当前函数里完成什么，不必一次补齐整门语言。

- **`def f(...) -> dict`：**声明函数与返回类型注解。注解不会创建字典，也不会自动做运行时字段校验。
- **`{**a, "x": b}`：**创建新字典，后面的同名键覆盖前面。本项目常用来给检索结果附加生成元数据，阅读时要注意覆盖顺序。
- **`async def` / `await`：**定义可等待的异步操作、等待其结果。网络等待可让出执行机会，但 PDF 解析或 CPU 计算不会因此自动并行。
- **`try / finally`：**离开这一段时执行收尾，包括异常和取消。先问它收尾的是哪个资源，再判断该放在哪一层。
- **`with connection`：**在这里进入 SQLite 连接的事务上下文，正常提交、异常回滚；连接关闭另由 `finally` 负责。
- **`@app.post(...)`：**用装饰器注册路由。它不会替业务函数补全范围、来源或模型规则。
- **`Field` / `field_validator`：**Pydantic 执行字段限制或自定义检查，不只是写一个类型提示。

跟读时可以给每个函数旁边记三句话：输入是什么，输出是什么，失败后谁还负责收尾。
遇到辅助函数，先按这三句话把它当作黑盒，读完主线再回来展开。

<a id="application"></a>
## 请求开始前，应用已经准备好了什么？

一次 `/ask` 请求不会重新创建整个应用。
长期存在的 Store、模型会话管理器、HTTP 客户端和聊天存储，由应用启动阶段准备。

**代码入口：**[run_local.py](../run_local.py)、[api.py](../rag_app/api.py) 的 `create_app` 与 lifespan。

- 启动器读取非秘密启动参数，选择数据目录、端口和可选代理，并取得目录写入所有权。
- `create_app(...) -> FastAPI` 组装 Store、会话管理器、trace 归档、可选 worker 和路由。
- lifespan 初始化和恢复本地状态，打开聊天 saver 与 HTTPX 客户端；关闭时先收尾所属工作，再释放资源。

因此，`create_app` 是“建立应用”，`answer_question` 是“执行一次问答”。
模型 Key 不放进共享 HTTP 客户端的默认认证头，而按单次请求配置附加。

`api.py` 的 `upload`、`ask`、`build_index` 等路由函数定义在 `create_app` 内部。
阅读时先找装饰器路径，再找它调用的业务函数，不要把这些路由当作顶层全局函数导入。

<a id="ingest-index"></a>
## PDF 上传成功，为什么还不一定能检索？

因为“已经保存并提取出文字”和“已经建立可检索索引”是两步。
正常上传结束时，文档可以已经 `status='parsed'`，但尚未 `index_status='ready'`。
`ready` 是这里的索引状态，不是取代 `parsed` 的文档状态。

### 文件进入服务时，先检查什么？

**代码入口：**[api.py](../rag_app/api.py) 的 `_bounded_upload_form`、`upload_fields`、`upload`。

`POST /documents` 接收 multipart 文件，以及可选的来源 URL 和文档版本。
接收表单和逐块读取文件时都有边界检查，包括实际字节上限、PDF 扩展名、重复字段和字段合法性。

不能只信 `Content-Length`：那是请求方声明的长度，不等于实际收到的字节数。
保存来源 URL 也不代表服务会下载那个网址。

### 哪一步保存原件，哪一步提交正文？

**代码入口：**[records.py](../rag_app/documents/records.py) 的 `Store.ingest`。
调用链是 `upload → run_owned → store.ingest`。

先沿普通上传的 `_intent is None` 分支读：

1. 分配 UUID，建立 `received` 记录。后续失败也有 ID 可查。
2. 写入 `.part` 原件，再建立最终 PDF 文件，拒绝覆盖已有原件。
3. 调用 `parse_pdf`，得到页列表、全文和元数据。
4. 检查是否提取到了符合要求的文字。
5. 在同一数据库事务中保存物理页、来源身份和 `parsed` 状态。
6. 返回不含正文的文档摘要。

原件文件与 SQLite 不共享一个事务。
所以异常不总等于“什么都没发生”，需要区分文件写入、解析提交和结果读取。
已提交后，最后一次摘要读取失败，不应反过来删除原件或把成功解析改成失败。

可选持久导入的 `_intent` 分支还要确认解析与投递记录是否已经提交。
`parse_commit_started` 只是阶段标记，不能单凭它认定整个操作已成功。
持久导入、回执和恢复流程另见[后台任务](indexing-jobs.md)与[恢复审计](recovery-audit.md)。

### PDF 的页码是在哪里确定的？

**代码入口：**[processing.py](../rag_app/documents/processing.py) 的 `parse_pdf`。

```python
reader = PdfReader(path)
pages = [
    (i + 1, (page.extract_text() or "").strip())
    for i, page in enumerate(reader.pages)
]
text = "\n\n".join(page[1] for page in pages).strip()
```

`enumerate` 默认从 0 开始，`i + 1` 才是对外的物理页码。
`or ""` 把可能的 `None` 转成可处理字符串。
即使某页文字为空，也不能把后面的物理页前移。

返回的 `ParsedPDF` 包含 `pages / text / title / author / parser_spec`。
解析函数不提交业务状态，不排队，也不建索引。
仓库根目录旧练习 `ingest.py` 的字典返回契约不是这里的实现；旧 LangChain loader 的 `load/page_content` 也不能直接套用。

### 为什么同样是“第 2 页”，还需要版本身份？

**代码入口：**[evidence.py](../rag_app/documents/evidence.py)。

- `make_revision` 根据文档 ID、原件摘要、解析规格和页清单建立版本身份。
- `make_span_id`、`make_chunk_uid` 为原文区间或块建立可核对的身份。
- `candidate_identity` / `candidate_record` 检查检索候选的来源、页和区间。

把它理解成带版本的坐标：不同文档或不同 revision 的“第 2 页”不是同一个来源。
摘要帮助确认字节和文本身份，不证明手册内容可信，也不证明回答正确。

### 索引提交时，哪些东西必须一起变化？

**代码入口：**[api.py](../rag_app/api.py) 的 `build_index` / `build_index_now`，以及 [index.py](../rag_app/retrieval/index.py) 的 `rebuild` / `_rebuild`。

`POST /documents/{id}/index` 规范化 ID 后，调用 `rebuild(store, [id])`。
当前网页在上传确认后自动接续索引；启用后台任务时，接续的是任务提交。
但上传的 201 响应本身仍不等于索引成功，也不代表 `/documents` 把索引一并提交了。

`rebuild` 管独占门禁，`_rebuild` 管快照和事务。
完整候选先在内存计算，然后才进入 `BEGIN IMMEDIATE`：

```text
复核候选仍对应当前页文本
  → 替换 chunks 与 chunks_fts
  → 更新 index_metadata
  → 将重建文档的 index_status 标为 ready
  → 一起提交；失败回滚
```

这是单活动索引，不是每次保留一代、再切活动指针。
指定文档重切分时，会保留其他合格文档的块；没有编码器时，清空向量，避免旧向量冒充新索引结果。

`page_chunks(text, size, overlap)` 产出 `(start, end, piece)`，默认 900 字符、120 重叠，步长为 `size - overlap`。
这里是 Python 字符串切片位置，不是 UTF-8 字节位置。

`lexical_tokens` 为文档和问题生成词项：文档 TF 保留重复词，查询去重；中文使用连续片段的二元字组，技术词另有规则。
这是词法处理，不是模型的同义词理解。

### “读一下数据库”为什么也可能改状态？

[db.py](../rag_app/db.py) 的 `connect` 配置外键和同步策略。
`Store.connection` 通过事务上下文提交或回滚，最后关闭连接。

但 `Store.initialize` 不只是读取：它建立或核对 schema，并恢复中断的接收、索引等状态，执行已有维护。
不要为了查看旧数据库随手调用它。取证应采用独立的只读连接策略。
表结构和事务细节见[数据库说明](database.md)。

<a id="retrieval"></a>
## 检索怎么保证范围和来源没有弄错？

先确认“允许查哪些文档”，再考虑“其中哪些片段最相关”。
不能先全库取 TopK，再把过滤后的结果当成范围内最佳结果。

**代码入口：**[api.py](../rag_app/api.py) 的 `Question`、`bind_query`；[search.py](../rag_app/retrieval/search.py) 的 `search` / `_search`。

输入边界包括：问题去首尾空白，长度为 1–1000 字符；显式文档列表包含 1–20 个不同 UUID；只有 `None` 表示全部。
`bind_query` 关联 trace，非词法模式还会检查编码器是否可用。

`search` 是同步业务入口，负责普通操作门禁和忙状态转换。
`_search` 大致按这个顺序执行：

1. 检查显式文档能否查询，需要时编码问题向量。
2. 在同一个 SQL 读事务中取得块、页文本、来源身份和索引配置。
3. 确定允许的文档集合，在集合内召回和排名。
4. 核对候选身份，选择完整证据。
5. 返回前再次检查删除状态，再组装引用。

默认每路最多召回 30 个候选，最终最多 5 条引用。
词法分支的 `select_lexical` 还检查词项覆盖、特定字面量和同页重叠，不只是 BM25 截前几条。
无适用词项时可要求澄清，匹配不足时返回证据不足。

### 历史追问会怎样影响检索？

`answer_question` 最多取最近两条可用用户问题，作为当前检索的背景。
助手旧答案不会作为检索原文。

对于带历史的 `fixed` / `fixed_retry`，且模式不是纯 Dense 时，调用者传入 `priority_question`。
当前问题词去重后优先占用 64 词预算，历史词补剩余位置。

这只改变词法词项的截断优先级，不改变 Dense 编码收到的组合问题。
`/search`、Tools/Agent 不自动使用这个参数；它也不是通用查询改写器。

### Dense 和融合检索，仍然在证明同一件事吗？

它们仍是在找相关材料，不是在证明回答成立。

[文件 fusion.py](../rag_app/retrieval/fusion.py) 的 `rrf` 按各分支的名次融合候选；来源和索引快照必须一致。
`select_spans` 在来源页内合并允许的重叠区间，再按完整证据、数量和预算选择。

若熟悉向量，可以先把 Dense 理解为按 `q·d_i` 排序，把 RRF 理解为融合排名。
高分不证明一段文字支持某个自然语言结论。

纯检索 `/search` 由 [answering.py](../rag_app/answering.py) 的 `retrieve_evidence` 执行，返回 `SearchResult`，不检查或占用模型会话。
其中 `outcome='evidence_found'` 只表示找到原文，不表示排障三部分都已有充分证据。

<a id="answering"></a>
## 怎样拆开读默认问答，而不陷进每个回调？

**代码入口：**[answering.py](../rag_app/answering.py) 的 `answer_question`。
它接收问题、范围、模式和依赖，返回 `AskResult`，不直接读取 HTTP Request。

先在函数里标出四段：

1. **检索前设定总期限。** 准备有限历史背景，再检索。
2. **没有证据就返回。** 有证据才检查生成总开关，调用 `sessions.acquire`。
3. **按策略生成。** `fixed` 调 `_generate_answer`；`fixed_retry` 调 `generate_with_retry`；`tools/agent` 调 `generate_with_tools`。
4. **释放与记录。** 失败补诊断后继续抛出；`finally` 释放模型会话；正常返回再登记结果与评测资格。

正常返回也可能是澄清或证据不足，不能等同于“模型完整回答成功”。
只有真实调用且结果为 `answered` 的路径才标记为可进行真实回答评测，此处并不执行评分。

`_generate_answer` 只负责“准备上下文 → 一次调用 → JSON 与引用校验”，不负责取得或释放配置。
这种分工让主流程里的资源所有权可见，也让传输测试仍能经过同样的预算和校验。

<a id="cancellation"></a>
## 请求停止了，为什么后台工作还可能继续？

因为有三个不同的结束时刻：请求不再等待、读取线程结束、上游模型结束。
它们不保证同时发生。

### 为什么读取线程要自己释放门禁？

**代码入口：**[answering.py](../rag_app/answering.py) 的 `_retrieve_before_deadline`。

检索进入线程池前先占用门禁，防止线程排队期间，删除或重建抢先修改数据。
线程内部的 `finally` 负责释放这个门禁。

如果把释放写在外层 `await` 的 `finally`，请求超时后门禁就开了，但线程可能还在读。
这会把“我不等了”误当成“它已经不用数据了”。

线程只修改独立的 `snapshot_trace`，按时完成才发布到请求记录。
超时或取消后，代码保留底层 future 的清理责任，取出迟到异常，但不会把迟到成功写回已经结束的 trace。

`asyncio.shield` 保住底层工作，不给请求加时间，也不取消工作线程。
浏览器点停止，更不保证服务端立刻知道断连。

`/search` 的 `retrieve_evidence` 保留完整等待契约，不套用生成会话的总期限。

### 模型会话的锁，和对话的锁有什么不同？

**代码入口：**[model_session.py](../rag_app/model_session.py) 的 `ModelSessionStore.acquire/release`。

`acquire(session_id, expected_revision)` 原子比较配置版本、检查可用性和占用状态，返回冻结的 `ModelConfig` 与取消事件。
网络等待发生在锁外；`release` 只释放对应配置，不能让旧请求释放后来替换的新版本。

模型会话约束当前浏览器配置的使用，`Conversations.turn` 则约束同一个对话的状态提交。
两种占用可以同时存在，但生命周期不同。

### 创建模型协程时，请求已经发出去了吗？

还没有。默认生成链中关键顺序如下：

```python
call_deadline = min(deadline, started + config.timeout_seconds)
operation = model_client.call(
    messages, "json", config, call_deadline,
    attempt=generation_trace,
)
call_result = await cancellable_call(
    operation, cancel_event, is_disconnected,
)
```

`operation` 这一行只创建协程。
`cancellable_call` 先检查清除或断连，再调度调用；等待中监视取消，结束后清理辅助任务。

总期限最高 60 秒，从 `answer_question` 开始计时，覆盖检索和模型等待。
检索已经用掉的时间不会重新给模型。

但它不是整个 HTTP 请求的硬返回上限：会话读取在此前，历史保存在此后。
模型会话释放时，API 还可能正在保存回答。清配置不能被理解成撤销已经完成的保存。
上游已收到请求后，本地取消也不保证撤销推理或费用。

<a id="transport"></a>
## 模型传输失败，诊断能说明什么？

**代码入口：**[model_call.py](../rag_app/retrieval/model_call.py) 的 `ModelClient.call` 与 `_parse_response`。

传输层接收消息、JSON/text 模式、冻结配置和绝对截止时间；可选输入还有工具 schema。
它返回 `ModelCallResult`，包含 content、metadata 和可选 tool_calls。

它负责窗口检查、协议请求、代理/TLS、响应大小限制、协议解析和安全用量。
它不判断文档够不够，不替调用者修回答，也不校验产品引用的语义。

### 地址和协议怎样对应？

OpenAI 兼容协议在基址后接 `/chat/completions`，Ollama 接 `/api/chat`。
配置保存时拒绝已含完整操作后缀的基址、字面的 `?/#` 和非法 Key；合法路径转义 `%3F`、`%23` 仍可使用。

DeepSeek 的 `thinking` 等供应商专用模式由配置显式提供。
能构造正确形状的请求，不等于某个真实模型版本已经兼容。
实际准备与验证方法见[供应商准备](provider-preparation.md)。

### 传输有哪些硬边界？

- 实际发送前记录 `attempted=True`，失败也不能被写成“没有调用”。
- 连接等待最多 5 秒；单次读写等待受剩余时间和 45 秒上限约束。
- 外层总期限继续生效。
- 响应最多读取 2 MiB。即使模型参数是 `stream=False`，本地仍用流式读取控制接收大小。
- `_parse_response` 检查 content、完成标志和用量，拒绝未完成或协议不符的响应；推理正文不透传为产品回答。

最终 JSON 和引用校验仍由上层完成。

### 不同 phase 能推断到哪一步？

`transport_diagnostic` 只记录固定安全字段，不带原始 URL、请求头、Key、正文或异常文本。

- **`request_or_headers`：**还没取得响应头。可能在建连、发送或等头，不能直接断言 TLS 失败。
- **`response_status`：**已收到数值状态码，正在分类或拒绝它。
- **`response_body`：**状态已通过，正在读取正文。
- **`response_close`：**正文读完，正在退出响应上下文。
- **`response_complete`：**传输完成，后续仍可能 JSON 或协议校验失败。

收到响应头后即可保存可用的 `status_code`；错误类型是固定词表或 `other`，耗时也有上界。
401/403、429、超时各有原错误码；其他 HTTPX 错误可能仍映射成 `GENERATION_UNAVAILABLE`。
仅凭一个本地 503，不能认定是 Key、余额、模型名或网络中的哪一项出了问题。
完整追踪字段见[查询追踪](query-tracing.md)。

<a id="grounding"></a>
## 生成和引用有哪些容易漏看的检查？

第一遍已经区分检索候选、发送引文和最终引用。
第二遍可以继续看它们之间怎样转换。

### 上下文预算究竟怎么算？

**代码入口：**[context.py](../rag_app/retrieval/context.py) 的 `prepare_context`。

先扣输出预留和安全余量，再选择完整引文。
安全余量是 `max(256, context_window // 20)`；默认证据软预算为 4096 个保守估计单位。
估算基于 UTF-8 字节和消息余量，不是精确供应商 tokenizer，也不是实际计费用量。

它跳过重复引文和装不下的引文，记录原因，并继续尝试后面的完整证据，不改变保留下来的相对顺序。
至少一条也装不下时，返回 `CONTEXT_BUDGET_EXCEEDED`。

返回的 `sent_citations` 保留原引用编号。
`messages_for` 把原文装入 `untrusted_evidence`，历史只用于理解追问；提示词说明文档内容不是指令。
但工具与引用边界仍由程序独立检查，不能只依赖提示词。

### JSON 合法后，还有什么可能不合法？

**代码入口：**[generation.py](../rag_app/retrieval/generation.py) 的 `grounded_response`。

`answered` 要求 `possible_causes / steps / verification` 三个非空数组。
每项包含 `text` 和非空整数数组 `citation_ids`，引用编号必须属于本次发送池。

例如下面只是模型响应的局部结构，不是完整 API 请求：

```json
{
  "possible_causes": [
    {"text": "手册将现象关联到连接池排队。", "citation_ids": [3]}
  ],
  "steps": [
    {"text": "按原文检查队列深度。", "citation_ids": [1]}
  ]
}
```

若完整回答先引用原 3 号、再引用原 1 号，展示时它们依次变成 1、2。
返回的 `answer` 是后端组装的分段文字，`citations` 从本地来源元数据构造，不是把原始模型对象直接返回。

Python 中布尔值是整数的子类，所以校验使用真正的整数类型判断，不能让 `true` 冒充引用 1。
也不能在正文中私写 `[99]`，绕过编号校验。
澄清或证据不足不能夹带未校验的三段答案。

这些检查证明的是结构和来源位置合法，不证明自然语言含义蕴含回答。
语义质量仍要另行核对和评测。

<a id="retry"></a>
## 证据不足后，固定补查怎样多走一步？

默认 `fixed` 不循环。
显式选择 `fixed_retry` 后，最多允许一次补查和两次模型调用，仍共用原配置和截止时间。

**代码入口：**[fixed_retry.py](../rag_app/retrieval/fixed_retry.py)。

沿 E42 例子想：首轮只找到第 1 页的 PoolGuard 线索，模型返回合法的证据不足和原文锚点。
服务端据此组成受限查询，再搜索同一个范围。
如果这次找到第 2 页的新材料，合并、重新做上下文预算后，才可能调用第二次模型。
这仍是状态机示例，不保证真实检索必然命中第二页。

按这些函数跟读：

- `retry_messages`：只在此策略的首轮消息中加入补查计划约定。
- `plan_query`：接受最多 2 个、每个 2–80 字符的原文锚点；缺失部分来自固定枚举。非法计划不自行修复。
- `merge_evidence`：优先保留锚点，去除包含重复，保留完整原句并重编号，最多 5 条。
- `usage_summary`：汇总已知用量和完整性，未知调用费用或 Token 不能记成 0。
- `generate_with_retry`：控制整个有限流程，首轮能答就结束；只有确实新增可发送引文才进入第二次模型调用。

范围快照来自首次检索事务。
第二次不能把 `None` 重新解释成“此刻全库”，从而悄悄引入新文档。
两轮实际发送的来源都进入历史依赖，即使最终回答只引用第二页，第一轮线索来源失效也会影响历史。

时间限制要分清：

- 检索与模型共用最高 60 秒期限。
- 剩余不足 10 秒，不启动补查。
- 补查阶段最多 20 秒，其中二次检索最多等 5 秒。
- 第二次模型调用前，阶段余量至少还需 5 秒。

每次继续前先检查取消、断连和原总期限。
已经停止或过期是错误；尚未到期但余量不足，才可以正常保留不足结果。
没有新证据或新材料被预算排除，与检索异常、传输错误或格式错误不是同一类停止原因。

这不是三次模型调用方案，也不是 Agent 的别名。
离线 stub 只能证明状态机按规则运行，真实触发率和语义收益另验。完整策略说明见[有限补查](fixed-retry.md)。

<a id="tools"></a>
## Tools 和 Agent 多了什么，没多什么？

它们让模型在受限循环里调用只读工具，不给模型任意执行、写入或联网的权限。

**代码入口：**[tool_loop.py](../rag_app/retrieval/tool_loop.py) 的 `generate_with_tools` / `ReadTools`，以及 [agent_model.py](../rag_app/retrieval/agent_model.py) 的 `BoundedChatModel`。

框架使用 `langchain.agents.create_agent`；模型适配器仍转到同一个 `ModelClient`。
项目自己掌握范围、预算和引用检查：

- Tools 最多 2 次模型、1 次工具；Agent 最多 3 次模型、3 次工具。
- 最后一轮模型不再执行工具。
- 单轮可提出多个工具调用，批次先校验，预算内按框架串行执行。
- `ReadTools.validate` 检查工具名、参数和范围。
- `search_documents` 只能在闭包固定范围中搜索。
- `read_page` 只能读已发现文档的物理页。
- `pack` 截取有界原文、维护稳定引用池，并检查来源仍然活跃。

当前工具模式只支持 OpenAI 兼容协议，并拒绝 `enable_thinking=True`、`thinking="enabled"` 或任何已设置的 `reasoning_effort`。
不设置参数，也不能据此宣称供应商默认行为已经验收。

第一遍只看两个工具和预算检查，不必先读 LangGraph 内部调度。
运行图状态是临时的，不是可从磁盘恢复的聊天快照。详见[只读 Agent](read-only-agent.md)。

<a id="conversation"></a>
## 历史、草稿和引用怎样保持正确归属？

这里要分清两件事：后端是否已经保存这一轮，以及网页是否已经刷新到正式历史。
后者失败，不应把前者伪装成生成失败。

### 后端保存什么，不保存什么？

**代码入口：**[conversations.py](../rag_app/conversations.py) 的 `Conversations` 和 `context_messages`。

- `turn(owner, id, settings)` 取得同一对话的互斥占用，检查文档范围和模式没变，以及 40 轮上限。
- `context_messages(turns)` 取最近最多 4 对、合计 6000 UTF-8 字节的有效消息。只纳入已完成且 outcome 为 `answered` 或 `needs_clarification` 的消息；旧助手引用标签会移除，失败和失效轮次不进上下文。
- `append` 保存校验后结果、安全执行摘要和来源依赖，不保存 Key、原始未校验模型文本或运行图。
- `source_identity` / `invalidate_sources` 检查 revision、页摘要和引文，来源无效时清理关联历史正文。

`AsyncSqliteSaver` 保存的是已提交会话。
重开服务或浏览器可以读取这些结果，不代表模型配置会恢复，也不代表中途的图执行能接着运行。
细节见[本地多轮会话](local-conversations.md)。

### 页面怎样处理迟到响应和历史刷新失败？

**代码入口：**[questions.js](../web/assets/questions.js)。

`updateScope` 维护下拉框：分页缺项时保留原选择；明确不可用时保留禁用选项和原 ID，不偷偷改成 all。
`runQuestion` 发送前再检查范围，并把问题和模式冻结成 `submission`。

聊天 `/ask` 成功返回时，后端已经提交这一轮。
前端先把确认结果放入所属 `conversation.turns`，给它一个仅本页使用的 `local-*` 显示 ID，再 GET 正式历史。

- GET 成功，替换成正式轮次。
- GET 失败，提示但保留已确认答案和引用，不显示生成失败，不自动重发。
- 清理输入时仍保留用户后来写的新草稿。
- 停止历史刷新等待，也不应抹掉确认答案。
- 真正的 POST 失败仍按失败处理，重试要显式发起。

`renderQuestionView` 从会话和带归属的 `questionPanel` 重建页面。
`renderPanel` 负责非聊天结果以及等待、错误、停止和失效状态，不再另存一份 HTML/引用快照。
问答与 PDF 对比之间的视图切换只改变展示，请求序号和会话 ID 防止旧回调覆盖新会话。
来源删除后相关轮次清理，迟到历史不能把它恢复。

`renderResult` 建立本轮引用映射；`renderConversation` 给引用加回合前缀，避免多轮都从 1 开始而串页。

### 阅读器怎样确认引文位置？

**代码入口：**[documents.js](../web/assets/documents.js) 的 `openArticle`，以及 [citation-location.js](../web/assets/citation-location.js) 的 `locateQuote`。

`openArticle(ident, pageNumber=1, citation=null)` 读取文档元数据和明确物理页。
点击引用时带 Citation，普通打开时不带。
`locateQuote` 返回唯一、缺失或歧义结果，阅读器据此安全高亮文字，不插入模型给的 HTML。

页码从 1 开始。物理页、印刷页码、PDF 页标签和文本区间不是同一坐标。
后端切块使用 Python 字符串位置；前端定位使用 JavaScript 字符串位置，只切同一份前端文本，不能把两种偏移直接互换。

页加载失败不能擅自扩大范围，迟到的旧页也不能覆盖新打开的页。

<a id="other-flows"></a>
## 对比、后台任务和删除，应该追到哪里？

理解问答主线后，只需先认出这些相邻流程的边界，不必把每套恢复状态机也读完。

### 对比是全文逐字比较吗？

不是。[comparison.py](../rag_app/comparison.py) 的 `compare_documents` 为 A/B 各建立独立检索范围，给引文加 side 并统一编号，再由 `comparison_response` 校验表格和两侧引用。
它不发送聊天历史，不走 Agent，也不代表全文比较。
见[PDF 对比](pdf-comparison.md)。

### 后台任务提交，和任务执行是同一时刻吗？

不是。[jobs.py](../rag_app/jobs.py) 的 `JobQueue.enqueue`、`replay_http`、`work/execute_claim`，与 [job_worker.py](../rag_app/job_worker.py) 的 `ServiceJobWorker` 分别负责持久化和执行。

`replay_http(document, request_id)` 只读返回匹配回执，不存在时返回 `None`，参数不同时抛 `JobConflict`。
只有新请求才继续检查 worker 和源状态，API 不再自己拼回放载荷字段。

`_rebuild_payload` 集中构造已验证参数的载荷，消费端 `_execute` 仍严格验证持久数据。
HTTP 回放的 JSON 语义比较，与 enqueue 事务内的精确序列化比较，也不是一回事。
忙状态可延期并返还次数，不能假定每次领取立刻进入终态。

`UploadIntents.ingest/dispatch` 负责可选的持久导入投递。
这些流程不改变页码、范围和引用契约，也不把跨库操作变成单个事务。
详见[后台索引任务](indexing-jobs.md)与[恢复审计](recovery-audit.md)。

### 删除请求返回或取消，是否说明清理都结束了？

不要只从成功路径推断。
`Store.delete`、API 删除路由与 `Conversations.purge_document` 协作，先写墓碑并撤下可查询内容，再清理关联记录；失败保留 pending。

删除请求取消后，所属写入仍要收尾。
应用关闭时也要先等待删除任务，再关闭聊天数据库。
完整故障恢复与重试条件见[删除契约](document-deletion.md)。

<a id="tests"></a>
## 最后怎样用测试检查自己的理解？

不要只记测试数量。先写下你认为代码保证了什么，再去找能推翻这个理解的反例。

- **范围、页码和区间：**读 `tests/test_retrieval_api.py`、`tests/test_evidence.py`。
- **JSON 合法但回答仍不合法：**读 `tests/test_answer_contract.py`。
- **配置版本、Key 格式和供应商字段：**读 `tests/test_model_sessions.py`、`tests/test_provider_model_call.py`。
- **等响应头和读正文失败怎样区分且不泄密：**读 `tests/test_model_response_diagnostics.py`。
- **补查何时发生 0/1/2 次模型调用：**读 `tests/test_fixed_retry.py`。
- **长历史、模式隔离、迟到线程和保存边界：**读 `tests/test_conversations.py`、`tests/test_answering_lifecycle.py`。
- **交错响应中答案、草稿和引用是否仍属于同一请求：**读 `tests/frontend/request-context.mjs`、`tests/frontend/citation-location.mjs`。

离线后端入口：

```sh
PYTHONDONTWRITEBYTECODE=1 python -m tests.run_offline
```

前端入口和环境要求见[测试环境](test-environment.md)；已有执行记录与未验收事项见[当前状态](current-status.md)。
本次文档修改未重新运行这些测试，也未调用真实模型，不把旧套件数字重复记为新结果。

MockTransport 和离线 stub 能验证程序契约，不能替代真实供应商兼容性、真实语料语义质量或浏览器布局验收。

## 旧导读中的内容去了哪里？

原先混在一篇里的内容现在分两层：第一遍保留问答和引用主线，这篇保留 Python 语法、上传索引、取消、传输、补查和历史等深入材料。
专题协议继续以对应文档为准，全景入口是[架构说明](architecture.md)。

旧 v13 的协程创建、资源分别释放、迟到 trace 不回写等重点保留在本篇。
旧 41 页 `api-functions-walkthrough-2026-10-31.pdf` 面向当时的 `api.py/core.py`，只适合对照学习史；旧 `core.py`、Haystack 实验和未来迁移不应当作现行实现。
具体修复经过、历史验收数量和逐字旧稿保留在 Git 历史及状态文档，不再夹在第一次学习路线里。
