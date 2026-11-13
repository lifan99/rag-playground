# 本地运行与验收

在 WSL Ubuntu 中操作。服务代码独立位于 `rag_app/`，不运行或修改个人练习 `ingest.py`。页面结构在 `web/index.html`，交互入口是 `web/assets/app.js`，旧 Windows 预览副本不是当前交付入口，不能假定自动同步。以下命令用于本机启动；实际运行状态以进程与健康检查为准。

## 启动

```bash
cd /path/to/rag-playground
.venv/bin/python run_local.py
```

浏览器打开 `http://127.0.0.1:8765/#ask`。服务只绑定本机 loopback，不需要公网部署。默认数据存入 `data/knowledge.sqlite3` 和 `data/originals/`，原有 `data/dummy.pdf` 不会自动导入或改写。

直接打开 HTML 文件不能代替 HTTP 服务，页面会提示打开上述地址。端口已占用时先核对自己已有的服务，不结束未知进程。同一数据目录不能因换端口再开实例；独立演示应同时指定新 `--data-dir` 与空闲端口。关闭自己启动的服务用 Ctrl+C。

完整本地页面（含连续对话与框架 Agent）的运行依赖统一在 `requirements-mvp.txt`；`requirements-agent.txt` 是兼容入口。可选 BGE 使用已有独立环境，见[检索模式说明](retrieval-ui.md)。换环境时的依赖安装入口是：

```bash
.venv/bin/python -m pip install -r requirements-mvp.txt
```

## 可选后台索引

默认同步；`--background-jobs` 开启服务内单 worker，`--durable-imports` 进一步把解析结果与索引意图一起提交，必须与前者同时使用。两种模式仍同步解析 PDF，并只做词法重建；词法提交会清空现有向量。选择、任务状态、UUID 核对、显式重试与持久导入边界统一见[索引任务](indexing-jobs.md)。

正常退出要等实际写线程结束，不能靠删除锁文件绕过互斥。原进程未加载更新时，先确认生成/导入/索引无在途工作，优雅停止并确认退出，再按原有端口、数据目录、代理、向量和后台选项启动；不要只因页面静态资源更新就认定新 API 已上线。重启会清除短期模型会话，已提交聊天历史另行保存。

## 使用顺序

1. 进入“管理”，打开上传入口，填写实际来源和版本（未知留空），选择一个不超过 10 MiB 的文字 PDF。
2. 页面先等待解析保存，再发送独立索引请求；后台模式改为提交任务并在任务面板核对。若同时显式开启 `--durable-imports`，解析结果与索引意图由服务端一起保存，页面按上传 UUID 核对；详见[持久导入](indexing-jobs.md#持久导入回执)。失败可查看原因并手动重试；“已解析”或“任务已接受”都不代表“可检索”。
3. 回到“问答”，结果类型选择“原文证据”，输入产品、错误码或异常现象。
4. 点击引用，核对从 1 开始的物理页正文，也可打开原 PDF。

默认检索是 SQLite FTS5/BM25，不调用嵌入模型；显式 dense/hybrid 使用本地 BGE，需另行准备向量。没有证据时明确提示不足。生成是否可用以当前服务开关和模型会话摘要为准；不会把摘录改名为模型答案。

## 生成模型与短期会话

生成默认关闭，BGE 只负责检索编码。使用 `RAG_ENABLE_GENERATION=1 .venv/bin/python run_local.py` 可打开生成硬开关；启动服务和保存配置不会自动调用模型，真实调用仍需明确服务、资料范围与预算。

如 WSL 直连模型服务的 TLS 握手失败，而现有本机 HTTP 代理可用，可显式指定仅供模型请求使用的代理：

```bash
RAG_ENABLE_GENERATION=1 .venv/bin/python run_local.py --model-proxy http://127.0.0.1:7897
```

`--model-proxy` 默认关闭；不自动采用系统代理或代理环境变量。只接受带有效端口、无凭据的 `http://127.0.0.1:PORT` 或 `http://[::1]:PORT`，保留模型 HTTPS 的证书校验，不跟随重定向。端口必须对应已有且可从 WSL 访问的代理；本项目不启动代理或修改 VPN/TUN 设置。该选项在默认及后台索引启动方式下均生效，与测试用的自定义模型 transport 互斥，避免模拟调用意外走向真实网络。

这是启动选项，页面的模型 API 地址仍填写供应商官方 HTTPS 地址（例如 `https://api.deepseek.com`），不能填写代理地址。变更启动选项需要停服重启，原会话密钥随之清除，需要在本机页面重新输入。开启代理和保存配置不会自动发起模型请求；点击“验证连接”或“生成回答”仍可能计费。2026-11-12 的无凭据检查仅确认此本机代理可完成 DeepSeek TLS 握手，不等同于真实 API 兼容或问答验收。

进入“管理”，展开“模型与 API 配置”，可选择 Qwen、Kimi、DeepSeek 预设，也可使用兼容服务 A/B 或 Ollama，再填写实际 model、endpoint、已核实的上下文窗口和凭据。代码预设的历史来源见[2026-11-11 供应商准备快照](provider-preparation.md)，其中价格和可用性不是实时资料；本次未联网更新。选择预设只填表，不自动保存或验证。已有有限公开调用结果与尚未完成的供应商验收范围见[当前状态](current-status.md)。A/B 是两组可配置目的地，不代表已验证过两家厂商。地址按所选服务要求填写，包含其需要的 `/v1` 前缀；Ollama 地址为服务根路径，仅本机 Ollama 可用 HTTP。输出限制字段及 JSON 能力放在高级设置，必须按实际服务核实。

保存只在本地校验，不发探针，也不开生成总开关。Key 保存后输入框清空，后端只在当前单进程会话中保留；正常 HTTP 路径不读 `RAG_MODEL_API_KEY`，旧环境变量不再作为隐式配置回退。换服务或 endpoint 必须提供新凭据；同一目标修改 model 可以保留原 Key。

“验证连接”会明确提示可能收费，只发固定公开 `OK` 探针，不发知识库。探针通过不等于 RAG 效果通过。选择“生成回答”发送本次问题和预算内证据；连续追问还会发送[有界已提交历史](local-conversations.md)。选择“PDF 对比”发送本次问题和两侧证据，不发历史；原文检索无需模型会话。停止等待或清除只能取消本地等待，不能保证撤销上游费用。

工程默认：空闲 30 分钟、绝对 2 小时；状态轮询不续期，替换配置不重置绝对期限。进程重启或主动清除会移除配置。默认请求总时限 60 秒，通用配置的输出默认值仍为 1024 tokens；Qwen、Kimi、DeepSeek 预设填入 8192 tokens，二者不能混同。证据软预算为 4096（UTF-8 字节保守估计，非计费用量）。上下文窗口由使用者填写并核对，真实调用的服务、资料范围与预算仍须另行授权；输出上限不是人民币费用硬上限。只支持单 worker、本地共享知识库，角色视图不是安全权限。

详细调用字段见[API](api.md)，工具预算见[只读工具与 Agent](read-only-agent.md)，验证与待办分别见[当前状态](current-status.md)和[路线图](ROADMAP.md)。

## 隔离测试

```bash
cd /path/to/rag-playground
.venv/bin/python -m tests.run_offline
```

测试使用临时目录、程序生成的无敏感 PDF 和 `httpx.MockTransport`，不访问用户资料、不调用真实模型。运行时以实际执行/跳过/失败计数为准，不把历史阶段测试数当成本次结果；环境和可选测试见[测试说明](test-environment.md)。数据库 SQL、约束边界与事务说明见 [database.md](database.md)。浏览器联调另使用独立数据目录和 8766 端口，不污染默认知识库。

可自行启动一个独立测试实例，不复用真实数据目录：

```bash
.venv/bin/python run_local.py --port 8766 --data-dir /tmp/zhiyuan-local-check
```

本页负责启动和首次操作；页面布局、模式就绪及向量操作以 [界面指南](retrieval-ui.md) 为准，字段、状态和错误以 [API 主文档](api.md) 为准，隔离方法与测试入口见 [测试环境](test-environment.md)。


固定公开技术诊断集与独立 LlamaIndex 指标环境见 [offline-evaluation.md](offline-evaluation.md)。它不调用模型，不使用真实知识库，生产依赖不增加。

本地向量启动、模式选择与准备流程见[界面指南](retrieval-ui.md)。实际向量就绪查运行服务状态，不把旧阶段的资料数量、服务开关或准备状态当作当前事实。

## 离线命令的失败定位

`python -m rag_app.cli --root <测试目录> rebuild` 失败仍退出 1，保留 `status=failed` 和 `error_code`，并返回固定的 `stage` 与 `message`。例如 `load_embedding_model` 表示检查 `--model-dir` 和已有编码依赖，`load_splitter` 表示检查公开 tokenizer 及已有切分依赖；两者即使同为 `FileNotFoundError` 也能区分。提示不会直接打印异常全文或本地路径。参数语法错误仍由 argparse 返回退出码 2。

`--document` 只限定哪些文档重新切块；提交时仍替换完整索引快照。其他文档内容保留，但全快照词项会重新计算，向量在未指定 `--vectors` 时失效；不会自动重新向量化。已有文档操作时门禁立即返回冲突，不等待排空，不自动重试。
