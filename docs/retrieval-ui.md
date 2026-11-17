# 问答界面、检索模式与索引准备

本页按 2026-11-13 代码说明当前页面使用方法。问答与管理是同一本机单用户应用的两个视图，不是员工/管理员权限。运行与模型配置见[本地运行](local-run.md)，验证结果与未决项统一见[当前状态](current-status.md)。

默认检索是词法模式，下拉选项显示「词法 · TF / BM25（默认）」。系统先用 SQLite FTS5/BM25 找候选，再按项目的规则挑选证据。索引使用单活动 SQLite 快照。是否有服务进程、模型是否加载、某份资料是否已有向量，应查实际进程和状态接口。实现可运行不证明混合检索更优，质量判断需要对应语料的证据。

## 两个视图

- **问答**默认打开。左侧是新对话与当前浏览器的本地对话列表；手机通过导航按钮打开抽屉。问题输入区在底部，上方逐轮显示生成回答、引用和可展开的工具动作。结果类型包括原文证据、生成回答、PDF 对比；普通文档范围默认折叠。
- **管理**集中上传、文档列表、删除与状态；模型与 API 配置可展开，模型摘要与错误始终可见。算法选择、向量准备和诊断位于高级设置。模型未配置时仍可检索原文，不会展示模拟回答。

“新对话”停止当前等待并清空当前输入与展示，已保存的旧对话仍在左侧。

生成回答会保存为本机已提交会话；更换文档范围、检索模式或回答方式后开始新对话。打开旧对话只恢复展示，不自动请求模型；删除对话需单独确认，不删除知识库 PDF。

会话 cookie 用于区分本机浏览器历史，没有账户权限含义。历史发送和来源失效规则见[本地连续对话](local-conversations.md)。

选择“原文证据”只检索，不调用生成模型或加入连续问答。

选择“生成回答”后，默认使用固定 RAG。也可选择[固定 RAG · 缺证据时补查一次](fixed-retry.md)（最多两次模型请求），或使用[只读工具调用、有限 Agent](read-only-agent.md)。

生成前仍须开启总开关并在管理页保存可用模型会话。恢复聊天不会恢复已过期或因服务重启丢失的 Key。

选择“PDF 对比”后分别指定 A/B 两篇不同且已就绪的 PDF，并描述比较主题。选择器可保留跨管理列表页的已选文档。结果按对比点展示双侧内容、差异与物理页引用；缺证明确显示“未找到依据”。这是按问题检索的证据对比，不是全文差异检查，不发送或保存连续聊天历史。对比成功后保留问题，切回原模式可继续查看原来的问答引用。具体边界见[PDF 对比](pdf-comparison.md)。

独立工作台、收藏页、历史页、统计卡和常见问题卡不再显示。引用标题与物理页保持可见，版本/章节/登记来源及检索算法信息按需展开。切换问答/管理保留当前结果与未保存的模型表单；不能把视图分离理解为服务端权限。

## 点击引用定位原句

原文证据卡片和生成回答中的行内引用，都可以打开对应物理页。页面会把当前引用与已保存的该页提取正文作精确比较：只有唯一匹配时才高亮并滚动到原句，方便核对长页后部的证据。

如果相同文本出现多次、当前正文找不到该片段，或引用为空，窗口会明确提示无法唯一定位，保留全文和“打开原 PDF”入口。不做模糊匹配，也不猜测重复文本中的哪一处是原始引用。高亮表示当前提取正文中的文本匹配，不是 PDF 的视觉坐标，也不代替对回答含义和引用充分性的人工检查。

从管理列表打开文档、切换物理页时按普通全文方式查看，不沿用上一条引用的高亮。引用加载失败后的“重新加载”保留这次定位请求；关闭窗口、切换到另一条引用或删除文档后，迟到的旧响应不能重新覆盖当前窗口。高亮定位状态只保存在当前页面内存中；生成对话中的回答和引用另按[会话持久化规则](local-conversations.md)保存在本机。

### 引用定位交付记录（2026-11-11，历史）

当次交付未修改检索排序、默认模式、引用内容、API 或模型调用。前端 **69 项通过**（原有 56 项、新增 13 项），HTTP 资源服务契约 **2 项通过**。真实 Edge 的 **6 类场景通过**：合成 PDF 上传、词法检索及页末引用定位，普通翻页/管理查看，360px 显示；另用明确标注的受控响应验证重复、缺失和行内引用。后面三类是显示行为测试，没有真实生成。桌面和 360px 截图已复看，测试浏览器与临时服务均确认退出。这些计数只属于该次交付，不代表连续对话或 PDF 对比加入后的全量结果。

当次外部交付工作区的 `citation-location-slice/` 中，`citation-location-frontend-v3.json`、`assets-receipt.json`、`browser-v1-receipt.json` 和 `independent-review.md` 保存验证证据；应用状态由 `apply-receipt.json` 与 `delivery-verification.json` 记录。这些是交付包定位名，不是仓库内相对路径。原源码备份定位为 `/home/user/project-backups/rag-playground/citation-location-slice-20261111T201620Z/source`。第八批的 524 项完整后端回归属于更早基线，当次仅改前端，没有重复该全量测试；也不据测试数量宣称问答质量已验收。

## 启动与状态

普通词法启动见[本地运行](local-run.md)。需要本地 BGE 时，复用已安装环境与模型（不下载）：

```bash
cd /path/to/rag-playground
VECTOR_PY=/absolute/existing-vector-environment/bin/python
BGE_LOCAL=/absolute/verified-local-model-directory
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1   "$VECTOR_PY" run_local.py --embedding-model-dir "$BGE_LOCAL"
```

`GET /retrieval/status` 返回 `default_mode=lexical`、当前 `index_id`、`lexical`、`chunking`，以及两个独立状态：

- `model.state`：`ready / not_configured / unavailable`，加载失败附 `error_code`。
- `vector.state`：模型可用时为 `ready / index_missing / unavailable`；模型缺失或加载失败时为 `model_not_configured / model_unavailable`。损坏或编码规范不一致附错误码。

模型 ready 不等于索引 ready。这里没有 generation、epoch 或后台 preparation 状态。

检查其他状态时，使用对应接口：`GET /health` 检查数据库和全局生成硬开关；`GET /model-session` 检查浏览器模型会话配置。两者均不会触发模型调用，嵌入就绪仍由 `/retrieval/status` 确认。

## 查询与准备

在管理 → 高级设置中选择词法、向量或混合；`POST /search`、`/ask` 与 `/compare` 的 `retrieval_mode` 可为 `lexical / dense / hybrid`，省略时为 lexical。已保存对话固定其检索模式，切换后需新建对话。检索与生成是两回事，`/search` 不调用生成模型。

向量模式需要本地模型和匹配的索引；未配置/加载失败为 503 `EMBEDDING_NOT_CONFIGURED / EMBEDDING_UNAVAILABLE`，索引缺失为 409 `VECTOR_INDEX_UNAVAILABLE`，规范不同为 409 `EMBEDDING_SPEC_MISMATCH`，持久数据损坏为 503 `VECTOR_METADATA_INVALID / VECTOR_DATA_INVALID`。这些故障不会伪装成无证据或静默改用词法。向量模型不可用不影响词法检索。

管理 → 高级设置中的“准备向量索引”显式发送 `POST /retrieval/index`，JSON 为 `{"chunking":"fixed900"}` 或 `{"chunking":"token256"}`。一次同步构建所有已解析、未删除的资料，并在单个 SQLite 事务提交块、FTS、向量和配置；成功返回 `index_id / chunk_count / vector_state`。

这是实际编码与替换操作，不是就绪检查；取消等待或超时不保证服务端已经取消。先刷新状态确认，再手动决定是否重试，不自动重发。

`fixed900` 保留 900 字符/120 重叠；BGE 完整输入超过 512 token 会报 `EMBEDDING_INPUT_TOO_LONG`，不截断。`token256` 需已有可选 splitter 依赖，会改变切块；不会自动选择。没有解析文档为 409 `NO_PARSED_DOCUMENTS`，有冲突操作为 409 `DOCUMENT_BUSY`；构建失败保留上次提交的索引，接口按责任返回 `INDEX_BUILD_FAILED / RETRIEVAL_BUILD_FAILED` 或具体模型/来源错误。

上传后的 `POST /documents/{id}/index` **每次重建指定文档**，包括已经 ready 的文档；保留其他文档的块，但重算整个快照的词项并清空所有向量。之后 dense/hybrid 必须重新显式准备，不能沿用旧向量。

上传有效 PDF 或手动建立文档索引前，页面一次确认“已有全部向量索引将清空”，可以取消；上传后的自动索引不重复确认。不论成功或失败，结束上传后重新计算按钮状态。成功提示只声明词法索引就绪，并提示向量/混合需手动重建；不会自动编码。取消不发请求，等待超时仍表示结果未确认，需刷新状态核对。

## 停服离线重建

```bash
cd /path/to/rag-playground
.venv/bin/python -m rag_app.cli --root data status
.venv/bin/python -m rag_app.cli --root data rebuild
# 仅在明确决定编码所选资料时：
"$VECTOR_PY" -m rag_app.cli --root data rebuild --vectors --model-dir "$BGE_LOCAL"
# 可追加 --token-split；可重复 --document UUID 选择重切文档。
```

CLI 与服务共用进程锁，服务运行时返回 `LOCAL_SERVICE_RUNNING`。`status` 会初始化本地 schema，不是只读取证命令。`--document` 保留其他有效文档的块；带 `--vectors` 仍编码整个最终快照。失败检查错误码和存储/模型原因后重试 `rebuild`，没有 verify/publish/resume 阶段、向量文件缓存或跨文件安装协议。不要用恢复旧数据库的方式撤销已接受的删除。

实现入口：`rag_app/api.py` → `retrieval/index.py::rebuild` / `retrieval/search.py::search`；持久布局见[数据库设计](database.md)，历史实验见阶段三记录（本地资料未发布）。


## 前端代码阅读入口

`web/index.html` 保留页面结构，`web/assets/styles.css` 负责布局与样式，`/assets/app.js` 以原生 ES module 加载。必须从本地 HTTP 服务打开；文件直接打开或模块资源缺失时保留静态提示。FastAPI 只挂载 `web/assets/`，不会因此公开数据库或原件目录。

| 文件 | 自己维护的状态与职责 |
| --- | --- |
| `web/assets/documents.js` | 文档列表、分页、原文窗口、删除/上传/索引、检索就绪摘要 |
| `web/assets/questions.js` | 问答/对比请求与取消、结果引用、范围选择、本地对话展示与恢复 |
| `web/assets/tool-actions.js` | 有界工具过程的安全动作摘要与回答方式名称 |
| `web/assets/model-settings.js` | 会话摘要、表单编辑基准 revision、保存/探针/清除请求 |
| `web/assets/operations.js` | 依据三个模块的当前快照计算按钮可用性，集中更新操作控件 |
| `web/assets/app.js` | 导航与明确的跨功能回调；不持有上述业务状态 |
| `web/assets/http.js`、`ui.js` | 请求错误/取消连接；安全文本渲染、通知和既有浏览器偏好 |

阅读代码时，可从三条操作路径开始：

- 提交问题 → `questions.runQuestion` → `/search`、`/ask` 或 `/compare` → 引用展示。
- 上传 → `documents.importFiles` → 同步索引或已启用的后台任务/持久导入 → 刷新列表和检索摘要。
- 保存模型 → `model-settings.saveModel` → `/model-session` → 更新当前版本。

`app.js` 连接删除后引用失效、模型配置清除后停止问答等明确回调；问答模块通过独立接口维护本地会话。

模型摘要读取有自己的请求序号，保存/清除会使较早摘要失效；表单 revision 仍与只读摘要分开，刷新不会偷偷给旧表单绑定新版本。索引/删除/准备操作前后撤销旧列表和检索摘要的写回资格。问答在错误处理等待刷新后再次检查请求序号，取消后不能用旧错误覆盖新结果。原文窗口关闭也撤销在途页响应。

前端仍使用原生 ES module；问答/管理切换不构成认证权限。页面成功展示、模型连接成功、引用结构合法与回答语义质量分别核对；最近实际验证的范围和限制见[当前状态](current-status.md)。
