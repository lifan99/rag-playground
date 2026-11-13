# 知源 RAG 学习项目

本地单用户的 PDF 文档问答与学习项目。上传文字 PDF 后，可查原文证据、生成带物理页引用的回答、连续追问，也可围绕一个问题对比两篇 PDF。问答与管理设置是两个操作视图，不是账户权限系统。

默认固定 RAG 由项目代码自行编排；可选只读工具与有限 Agent 使用 LangChain `create_agent`。LangGraph 组件保存已提交的本地对话历史，不提供进行中任务的断点续跑。PDF 对比按问题分别检索两篇文档，不是全文 diff。详见[架构](docs/architecture.md)。

## 开始使用

在已有依赖的 WSL 项目目录中：

```bash
.venv/bin/python run_local.py
```

打开 `http://127.0.0.1:8765/#ask`。生成默认关闭；先上传合成或获准资料，建立索引并核对原文。生成、模型会话、可选向量及后台任务的设置见[本地运行](docs/local-run.md)。已有服务占用数据目录时，不再启动第二实例。

| 想了解什么 | 入口 |
| --- | --- |
| 现在实现了什么、验证到哪一步 | [当前状态](docs/current-status.md) |
| 启动、配置与日常使用 | [本地运行](docs/local-run.md) · [界面指南](docs/retrieval-ui.md) |
| 模块职责、数据流和接口 | [架构](docs/architecture.md) · [HTTP API](docs/api.md) |
| 后续工作与尚未验收的事项 | [路线图](docs/ROADMAP.md) |
| 全部文档、学习材料和历史记录 | [文档目录](docs/README.md) |
| 检索诊断、公开问答实验与指标边界 | [评测说明](evaluation/README.md) |

公开 CRUD 子集实验与 AI 盲评已有结果，不能当作官方全集复现、人工验收或真实产品语料质量结论。最新验证范围及未通过的全量尝试统一记在[当前状态](docs/current-status.md)，历史测试数不累计为当前通过数。

手写 `ingest.py`、`exercises/`、原始资料和历史成绩保留。独立服务模块的进展不代表个人练习已经完成。
