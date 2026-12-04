# 知源 · 本地技术资料问答

我做知源，是因为查技术手册时，我想从错误码、现象或自然语言问题直接找到对应的原文，而不是只得到一段看不出出处的回答。

- 上传 PDF、Word、PPTX、电子表格、文本或 EPUB，在选定资料里搜索。
- 点开引用，核对原页、段落或表格单元格。仅有扫描图或证据不完整时，会保留原件并标记待核查。
- 默认用 SQLite FTS5 做词法检索。准备好向量后，可切到精确向量或混合检索。开启生成后，可以围绕资料追问和补查。

## 在本机跑起来

需要 Python 3.12，下面以 Linux / WSL 为例。在仓库根目录运行：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-mvp.txt
.venv/bin/python run_local.py
```

打开 <http://127.0.0.1:8765/#ask>，进入「管理」上传一份可检索的手册，建好索引后回到「资料问答」，选中文档并点击「查原文」。这一步不需要模型密钥。默认数据在本机 `data/`。

要生成回答，停止原进程再用 `RAG_ENABLE_GENERATION=1 .venv/bin/python run_local.py` 启动，在本机管理页选择模型服务。若配置的是外部服务，发送问题时可能会把相关资料片段一并发给该服务。

## 代码从哪里读

- `rag_app/documents/`：上传、格式识别、原文和位置。
- `rag_app/retrieval/`：索引、词法与向量检索、证据筛选。
- `rag_app/answering.py`：问答流程与引用校验；`web/` 是工作台。

当前是本机使用版本。没把 OCR 草稿当作已确认原文，也没有把多租户公网部署标为已就绪。离线回归入口：`.venv/bin/python -m tests.run_offline`。
