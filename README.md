# 知源本地技术知识库

上传 PDF 或 Word（`.docx`），用技术名词、错误码或故障现象检索。点击引用可查看 PDF 物理页，或核对 Word 正文中的段落、表和行。工作台另支持生成回答、连续追问和两份资料的证据比较。

项目面向本地单用户，尚不提供公开部署或多用户权限体系。

## 先跑通一次检索

在 Linux / WSL 的项目根目录操作，需要 Python 3.12 和 venv 支持。首次运行：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-mvp.txt
.venv/bin/python run_local.py
```

已有环境只需执行最后一行。打开 <http://127.0.0.1:8765/#ask>，依次操作：

1. 从「本地工作台」进入「管理」，上传一份不超过 10 MiB 的文字 PDF 或 DOCX，等到资料显示可检索。
2. 回到「资料问答」，点「选择资料」选定手册，输入技术名词、错误码或现象。生成关闭时点「查原文」即可查看证据，无需模型配置。
3. 点击出处核对 PDF 的物理页或 Word 的段落、表行。原文视图可打开 PDF 或下载上传时的 Word 原件。「在书中查词」可定位到所选资料里的具体词句。

纯扫描 PDF 会保存原件并显示待复核。混合 PDF 的文字仍可建索引，图片页会标记需要 OCR。当前版本尚未运行 OCR。[摄取范围与复核方法](docs/ingestion.md#current-ingestion)

服务只监听本机，资料默认保存在 `data/`。用 Ctrl+C 停止自己启动的实例；端口或数据目录已被占用时，先核对原实例，不要另开服务共用数据目录。启动选项、后台索引和可选向量检索见[本地运行](docs/local-run.md)与[界面指南](docs/retrieval-ui.md)。

## 再试生成回答和 PDF 比较

生成默认关闭。先停止自己启动的实例，再启用生成；如原来使用了其他启动参数，重启时一并保留：

```bash
RAG_ENABLE_GENERATION=1 .venv/bin/python run_local.py
```

在“管理”的模型配置中填写服务、模型名、endpoint 和上下文窗口。需要鉴权时，只在本机页面输入 Key，不把它写进文档或启动命令。保存配置只做本地校验；“验证连接”和“生成回答”可能计费。

真实生成会把问题和预算内原文发给所选服务，连续追问还会带上有界历史。请先确认资料允许发往该服务。

访客首页显示「发送」后，可以围绕所选手册连续追问。要问同页某一处原词，点「就此处提问」，也可从草稿点「核对原页」。只有点「发送」才会提问。已保存的问题可从历史回到当时的原页和位置。

「本地工作台」还提供下列模式。

- **生成回答**：默认固定 RAG 先检索，再组织可能原因、检查步骤和验证方式。需要多找一次证据时，可选[固定 RAG 补查](docs/fixed-retry.md)。也可选择只读工具调用或有限 Agent，查看实际搜索、读页和停止原因。范围与次数限制见[只读工具与 Agent](docs/read-only-agent.md)。
- **PDF 对比**：选择两篇不同且已就绪的文档，再输入比较问题。表格列出主题、A/B 内容、差异结论和双方引用；一侧缺证时显示“未找到依据”。比较只覆盖问题相关证据，不做逐页穷尽的全文 diff。

API 地址、代理与模型会话清理见[本地运行](docs/local-run.md)，比较流程见[PDF 对比](docs/pdf-comparison.md)。

## 回答怎样回到原文

```mermaid
flowchart LR
    PDF[PDF] --> Pages[物理页与质量标记]
    Word[DOCX] --> Units[正文段落与表行]
    Pages --> Index[按来源位置切块并索引]
    Units --> Index
    Question[问题与文档范围] --> Search[检索原文证据]
    Index --> Search
    Search --> Raw[返回证据与来源位置]
    Search -->|有证据| Fixed[默认固定 RAG：一次生成]
    Search -->|有证据且选择 Agent| Agent[Agent：只读搜索与读页]
    Fixed --> Validate[结构与引用校验]
    Agent --> Validate
    Validate --> Answer[回答与可点击引用]
```

块保留文档 ID、来源位置序号和检索文本内的字符偏移。Word 的表行另有表号、行号和列号，表头与单位随数值保存。检索限定在所选文档中。生成只能引用本轮实际发送的证据，页码和原句由服务端重建。引用合法能帮助定位来源，但回答中的每句解释是否有依据，仍需回页核对。

默认固定 RAG 的编排在 [`answering.py`](rag_app/answering.py)，由项目代码管理检索、上下文预算、一次模型请求和结果校验。可选 Tools/Agent 才使用 LangChain `create_agent`（底层 LangGraph）做模型与工具路由，仍遵守相同的范围和引用规则。另有 [LangGraph SQLite saver](docs/local-conversations.md) 保存已提交对话，不恢复执行中的 Agent 任务，也不自动重发中断请求。

## 为什么先用 SQLite 和固定 RAG

本地单用户场景下，SQLite 同时保存页文本、块和索引配置，FTS5/BM25 提供默认词法召回。索引更新可以在事务中提交，读取证据时保持一致快照，不必再维护一个常驻检索服务。向量检索需要显式准备，是可选项。

固定 RAG 让证据、调用次数和失败原因更容易追踪，也为工具与 Agent 提供对照。Agent 是否值得采用，要在同题、同范围下比较事实质量、调用成本和延迟。已有小型框架检索实验不足以给出普遍排名，也没有改变默认主链。模块职责与可选策略见[架构说明](docs/architecture.md)。

## 如何验证，哪些还没验证

离线工程回归使用临时目录、合成 PDF / DOCX 和模拟模型，检查文档范围、页码、引用、取消、删除和恢复契约。已有环境可运行：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m tests.run_offline
```

以实际运行的通过、失败和跳过数为准，环境要求见[测试说明](docs/test-environment.md)。模拟测试通过不等于真实模型兼容或回答质量通过。

仓库文档还记录了公开 CRUD-RAG 新闻子集上的 Direct、固定 RAG、Agent 对照及来源核验的 AI 盲评。这些历史结果不是官方全集复现，也不是技术手册或私有资料的人工验收；本次文档修订未重跑实验。结果口径与限制见[评测说明](evaluation/README.md)和[状态记录](docs/current-status.md)。

真实技术资料的代表性质量验收、真实模型下的双 PDF 比较、公开访问权限和灾备仍有验证缺口。问答/管理视图与浏览器 cookie 不构成账户权限；已提交会话可恢复，但进行中任务不承诺续跑。数据删除和关停的失败边界见[删除契约](docs/document-deletion.md)。

## 从哪里继续

| 你想做什么 | 入口 |
| --- | --- |
| 配置服务、熟悉页面 | [本地运行](docs/local-run.md) · [界面指南](docs/retrieval-ui.md) |
| 理解实现、调用接口 | [架构](docs/architecture.md) · [HTTP API](docs/api.md) |
| 跟读一次固定 RAG 请求 | [问答讲解](docs/answering-walkthrough.md) |
| 查已有验证和下一步工作 | [状态记录](docs/current-status.md) · [路线图](docs/ROADMAP.md) |
| 找专项文档 | [文档目录](docs/README.md) |

服务代码在 `rag_app/`。[摄取说明](docs/ingestion.md#current-ingestion)列出当前格式范围，后半保留历史练习。
