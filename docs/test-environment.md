# 当前离线测试环境与历史复现

已有测试记录来自 Linux/WSL Python 3.12 环境，不能把 Windows 原生文件系统语义当作已经验收。常规依赖沿用 `requirements-mvp.txt` 和既有运行环境。以下区分当前入口与历史回执；本次文档整理未运行测试，也未升级生产环境。

```bash
PYTHONDONTWRITEBYTECODE=1 python -m tests.run_offline
```

此入口创建独立临时目录并设置 TMPDIR，安装随项目交付的 `tests/sqlite_isolation.py` guard，禁止测试连接目录外 SQLite 与真实网络。crash child 只允许自身 target 在父进程明确传入的 TMPDIR 内（不能等于根目录），继续使用同一 guard，不允许网络或再创建子进程。单活动索引的失败回滚、删除与重启断言由当前测试覆盖；已删除的多代机制测试变更单另随验收包保留。

默认评测契约测试通过 `tests/evaluation_fixture.py` 在隔离临时目录生成确定性 PDF、页文本、块身份及 16 题标签。内容完全虚构，不读取本机 `evaluation/fixtures/sqlite_technical_v1`；这些标签只用于格式、来源校验、失败分母与评分程序契约，不是历史公共资料的质量成绩。哈希、页内范围、qrels、问题完整性和部分失败断言仍执行，生成 PDF 和输出不加入 Git。历史公共资料诊断需单独准备对应资料并显式运行 `evaluation.run --fixture ... --out ...`，不属于默认纯合成回归；本次未执行。

## 历史基线环境问题（阶段二）

以下 118 项是当时结果，不是当前测试数。基线环境问题单独归因：原先的 deletion_crash_probe.py 从项目父目录导入某次任务的 sqlite_isolation.py，并硬编码 ROOT.parent/tmp；调用者还必须预设 TMPDIR。首次基线 5 个 KeyError；补 TMPDIR 后发现缺 helper。恢复第一阶段正式 review 中原版 helper、满足原环境后，**未修改基线源码的 118 项全部通过**。随后仅把同一 helper 纳入 tests 包并按显式临时根定位，解决可搬移性；这不是检索或切分质量改善。

## 当前可选切分测试

2026-11-11 复验直接使用此前保存的 `.venv-vector` 与本地 BGE 权重，没有安装依赖。当前架构提供两个显式入口：`evaluation.test_current_embedding_offline` 检查真实编码、持久化、删除及超长输入回滚；`evaluation.current_retrieval` 对既有公开 PDF 诊断题比较两种切分与三种检索模式。路径、实际计数和未通过/未运行边界见阶段五验证记录（本地资料未发布）。默认 suite 不加载真实编码模型。

候选切分环境为独立虚拟环境，固定版本清单见 `evaluation/requirements-splitter.lock`。只从官方 PyPI 安装；公开 tokenizer JSON 和来源/摘要位于 `evaluation/assets/`，测试不下载。此锁文件仅用于实验，不替换生产 requirements。依赖含独立 splitter 必需的 langchain-core 等传递包，不导入整个 langchain 应用或默认远端模型。

```bash
# 在已有候选/向量隔离环境中；不需要本轮重新安装：
RAG_TEST_SPLITTER=1 PYTHONDONTWRITEBYTECODE=1 python -m tests.run_offline
```

`evaluation.test_splitter_offline` 是当前可选切分测试的专用入口：它自行设置 `RAG_TEST_SPLITTER=1`，加载当前 `tests.test_splitter_candidate`，只执行其中两项测试。需在项目根目录、已有候选/向量隔离环境中运行；该解释器须具备项目运行依赖、`langchain-text-splitters==1.1.3` 和 `tokenizers==0.22.2`，并保留 `evaluation/assets/bge-tokenizer.json` 的固定摘要。无需模型权重，不下载依赖或资源。

```bash
PYTHONDONTWRITEBYTECODE=1 python -m evaluation.test_splitter_offline
```

该入口阻止网络和真实 `data/` 访问；仅使用合成文本及临时错误 tokenizer 文件。只有两项全部通过、零跳过、零网络尝试才返回退出码 0。缺依赖或版本不符应报告失败/未运行，不算通过，也不为此自动安装。上方 `tests.run_offline` 则执行完整测试集，并非只运行切分测试。

`evaluation.compare_phase_two` 等依赖已移除多代接口的旧比较脚本仍只能配合旧源码备份复现；不能与上述当前切分入口混为一类。当前公开检索诊断入口见[离线评测](offline-evaluation.md)。


普通 suite 默认跳过候选依赖专用测试；最小环境缺少 NumPy 时还会按各向量测试声明跳过，须报告实际计数。专用入口自行启用这 2 项；完整 suite 需显式设置 RAG_TEST_SPLITTER=1 才执行它们。不能把 skip 算通过。切分测试覆盖重复文本、代码缩进、表格文本、中文、空文本、token 上限、重复切分结果与原文范围稳定，以及错误 tokenizer 哈希拒绝。

## 历史比较的依赖失败记录

历史第一次阶段二比较在导入 Store 时缺 Starlette，检索尚未开始；补齐与现有 runtime 相同的 starlette==1.10.0 后重跑。失败日志单独保留，不计作质量零分，不从成功分母中隐藏。真实运行库、原件及用户轨迹从未用作这些 fixture 或参数选择。

## 问答测试入口

历史 v10 变更移除了 `ModelGateway` / `create_app(model=...)`。HTTP 测试通过 `generation_enabled=True`、`model_transport=httpx.MockTransport(...)` 和公开 `/model-session` 接口建立合成配置，再带 `X-Model-Revision` 请求 `/ask`。`tests/model_fixture.py` 只辅助构造协议响应和会话请求，不替换问答、预算或引用校验函数。底层协议单测直接验证同一个 `ModelClient`。

模拟响应必须包含所选协议的完成标志；无效内容仍要穿过产品 JSON/引用校验。检索故障注入点随用例迁移为 `rag_app.answering.search_documents`。测试需要开关时使用 `app.state.generation_enabled`；默认关的产品行为不变。完整测试仍使用上方离线入口，不能将 mock 成功计为 live。

## 离线故障现场保留

当前离线 runner 若发现隔离根目录的 `.retain-for-inspection`、目录身份变化或未捕获异常，会打印 `OFFLINE_TEST_ROOT_RETAINED` 并保留现场，正常返回时结果为失败。清理中途失败时停止后续清理并保留剩余现场，不能保证此前尚未删除任何内容。崩溃演练在无法确认所属子进程已退出时使用该标记，外层 runner 不再自动删除其数据库。先按日志核对所属测试进程和现场，再决定如何清理；这不是对真实项目数据的操作。详细证据见第三批可靠性验证（本地资料未发布）。

## 当前前端模块检查

```bash
node tests/frontend/interleavings.mjs
node tests/frontend/indexing-jobs.mjs
node tests/frontend/durable-imports.mjs
node tests/frontend/citation-location.mjs
node tests/frontend/provider-presets.mjs
node tests/frontend/request-context.mjs
```

此外，当前代码还有固定补查状态的渲染检查：

```bash
node tests/frontend/fixed-retry.mjs
```

前六个入口使用 Node 内置能力、少量 DOM 占位与可控制完成顺序的假 fetch，实际导入产品模块；覆盖配置摘要/编辑版本/clear-probe、取消/迟到响应、列表次序、上传后按钮恢复和向量未就绪提示。无需安装前端依赖。`fixed-retry` 直接检查产品渲染辅助函数的状态文案、请求次数和转义，不是浏览器或真实模型测试。

历史执行环境中的 Node 位于 Windows；当时先将模块和测试逐字复制到任务目录并核对 SHA，以绕开 WSL UNC 的父目录包解析限制。这是原环境的处理记录，不是所有读者都需要的准备步骤；包内入口在正常本地 checkout 可直接运行。

`indexing-jobs` 和 `durable-imports` 两个入口分别覆盖持久索引任务和可选持久导入的受控交互，包括响应丢失、原 UUID 核对、刷新仅 GET、显式投递、关闭模式只读历史和共享有界轮询。它们使用假 fetch，不证明真实服务或浏览器行为；实际 Edge 验证另外保留临时服务与合成 PDF 的报告。新后端取消测试会在真实工作线程仍被测试事件阻塞时取消请求并结束 lifespan，通过另一描述符实际尝试 `flock`，验证锁一直保持到写线程退出；不把异步任务取消等同于线程停止。

`citation-location` 包含原句定位、连续聊天及 PDF 对比交互；`provider-presets` 与 `request-context` 分别覆盖预设和请求上下文。实际通过数见[当前状态](current-status.md)，本页命令不代表已经执行。

上述模块测试不是浏览器结果。以下 18 项是 v11 时点历史：真实 Edge → 临时 FastAPI → 合成 SQLite/假编码器/MockTransport 的18项交互另在审查包提供脚本、结果及清理证据，涵盖两服务模拟、失败/取消、多标签版本、旧响应交错、上传、向量失效、显式重建和删除。真实模型与真实资料均未使用。

## v12 页面精简验证（已独立复验并应用）

以下为历史 v12 验证记录，不表示本次文档整理重跑：当时沿用 `node tests/frontend/interleavings.mjs` 的十项请求交错断言，新增新建问答不删除历史/收藏且丢弃迟到响应、历史回填不自动提交及取消清除保留记录两项。真实浏览器另检查默认两视图、桌面与 390/360 像素手机、折叠设置可达、键盘抽屉、引用和管理操作；截图只含合成资料。既有错误、revision、密钥不落存储、上传向量失效和删除一致性断言保留。冻结验证结果见 v12 评审包；应用后的复验另存应用证据包，不能用历史次数冒充本轮结果。
