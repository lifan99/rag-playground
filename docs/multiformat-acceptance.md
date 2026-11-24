# 多格式摄取首批验收

## 范围与基线

这批交付覆盖 DOCX 正文和有明确表头的规则表格，以及 PDF 的逐页质量分流。首批选 Word，是因为原始正文、行、列和表头可独立定位，能检验系统是否把数值归给了正确的业务对象。PDF 保留既有文字抽取和引文偏移，增加保留扫描件与复核图文页的路径。

开发目录为 WSL 的 `/home/fanli/projects/zhiyuan-multiformat-ingestion`，分支为 `feature/multiformat-ingestion`。它从独立整合仓库的 `bdee36a3c0eee314242d2eb1b0f66db06b58923b` 克隆，并移除了克隆的远端。日用目录的 `main` 在 `31a7ab2`，另有未提交修改。主分支整合另取 GitHub 的实际基线，验证结果见下文。验收使用临时 SQLite 和程序生成的良性原件。

## 同一套输入在改动前后的结果

标准答案写在测试中。DOCX 文件由 WordprocessingML 和 ZIP 组装，源值核验会下载原件、重算 SHA-256、重新打开 XML，再按返回的坐标访问原格。PDF 的栅格数字仅由像素绘制。所有端到端检查都走进程内 HTTP 和真实 SQLite 词法索引。没有模型生成参与数值判断。

| 检查 | 干净的 bdee36a | 本分支实测 |
| --- | --- | --- |
| DOCX 阅读顺序和表格归属 | 上传返回 415 | 依序得到开头段、表头、华东行、华西行、结尾段。检索“华东 FY25”首条引用指向表 1 第 2 行第 3 列的 21.4 万元；“华西 FY25”指向第 3 行第 3 列的 8.6 万元。第 3 行第 2 列另有 21.4，用于发现错列。 |
| 版本与原件 | DOCX 上传返回 415 | 同来源的 v2 只把华东 FY25 改为 21.9。保存的 v1 引用仍能下载 v1 原件并回到 21.4；另一个来源的相似文件有独立 ID、版本标签和原件。 |
| 同字节改名上传 | DOCX 上传返回 415 | 普通上传保留两条独立记录，源摘要相同、修订 ID 不同；各显示另有一份同字节原件。删除一份后，剩余记录计数回到 0。持久上传使用同一请求 ID 重放时只生成一份记录、一份索引任务。 |
| 混合 PDF，文字页与图像页分开 | 文字页可查，图像页缺少质量状态 | 文字引文回到物理第 1 页，物理第 2 页保留原件并标记 `needs_ocr`。 |
| 全扫描 PDF | 返回 422 / NO_TEXT，失败路径清理原件 | 返回 `needs_review`，原件可逐字节下载，可按状态查找，索引请求返回 409。持久上传重放不派发任务。 |
| 同一 PDF 页上既有数字文字又有栅格图 | 缺少复核状态 | 数字文字可查，栅格内容仍需复核，整页标记 `review`。 |
| 真正的 PDF 双栏阅读顺序 | 左一、右一、左二、右二 | 仍按绘制次序交错。标准答案为左一、左二、右一、右二，保留可重放的预期失败用例。 |

对应文件为 [HTTP 金标](../tests/test_multiformat_ingestion.py)、[Word 结构检查](../tests/test_word_structure.py)、[PDF 质量检查](../tests/test_pdf_page_quality.py)、[原件分发](../tests/test_multiformat_originals.py)、[存储回归](../tests/test_multiformat_storage.py)和[复核回执](../tests/test_review_upload_receipts.py)。

## 证据、检索和质量的边界

- 原件按文档 ID 保存。SQLite 的 `source_units` 保存格式原生的位置、质量状态与已提取结构，`pages.text` 保存对应的检索文本。切块和引文偏移只针对这一份确定的文本。原件摘要、解析规范和单元文本哈希参与修订身份。展示可使用 HTML 或 Markdown。
- Word 对可核对的表行生成带表头的行文本，原值与列位置保留在结构中。嵌套、合并、未声明或含糊的表头，以及显式隐藏文字、自动编号、修订或域结果会使相关内容进入复核。段落/行号属于源 XML。引用视图提供人可读位置并支持下载对应文件，尚无在桌面 Word 中自动选中单元格的功能。
- PDF 检查实际绘制的图像，可区分仅登记的资源、Form 内图像与内联图像。图文混排、仅矢量绘图及替换字符都有复核信号。空白页保留原物理页号；整份真正空白的 PDF 沿用 `NO_TEXT`。质量标签 `ready` 仅说明规则未触发复核，不能证明阅读顺序或 OCR 准确。图像的识别文字、词框与置信度需待 OCR 接入。
- 同字节提示可辅助人工查重。此次没有按相似度合并、自动推断业务版次或建立版本继承图，也没有全局压缩存储。旧 PDF 库初始化后仍使用原证据和原索引，历史页的质量标为 `unassessed`。
- 局限包括 PDF 的页眉页脚降噪、跨页/嵌套表格重建、PDF 格位及坐标框；DOCX 的页眉页脚、脚注、批注、样式继承和最终排版；独立图片、PPT/PPTX、Excel 和旧式 Word。本轮未测真实企业资料、中文 OCR 识别率、真实浏览器排版或生产性能。

## 解析器选型依据

| 方向 | 官方资料与本次取舍 |
| --- | --- |
| Word 原生结构 | Microsoft 给出 WordprocessingML 正文、表、行、单元格和重复表头的定义。本分支用 Python 标准库读取受限 Transitional 主部件，只在可核对时赋予列语义，未新增运行依赖。[表格结构](https://learn.microsoft.com/en-us/office/open-xml/word/how-to-change-text-in-a-table-in-a-word-processing-document) · [表头属性](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.wordprocessing.tableheader) |
| PDF | pypdf 能从数字页抽取文字；复杂版式和栅格 OCR 需要单独处理。下一轮可用同一双栏负例比较 PyMuPDF 词框、表格接口与布局模型。[pypdf 抽取说明](https://pypdf.readthedocs.io/en/stable/user/extract-text.html) · [PyMuPDF 阅读顺序](https://pymupdf.readthedocs.io/en/latest/recipes-text.html) · [表格接口](https://pymupdf.readthedocs.io/en/latest/page.html#Page.find_tables) |
| 扫描与混合页 | 有页眉文字的扫描页仍可能缺失正文。应保留原件、已有文字和识别来源，再验证词框、数字、单位以及误差。OCRmyPDF 和 Tesseract 为候选，本次只实现分流。[OCRmyPDF 页面处理](https://ocrmypdf.readthedocs.io/en/stable/errors.html#page-already-has-text) · [Tesseract TSV](https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html#tsv-output) |
| PPTX、XLSX | PowerPoint 的 shape 顺序反映叠放次序，后续需单独验证阅读顺序。Excel 后续可按工作表与 A1 地址引用单元格，分别保留公式、已有缓存和数字格式，缓存缺失不能补零。[python-pptx 形状](https://python-pptx.readthedocs.io/en/latest/api/shapes.html) · [openpyxl 工作簿读取](https://openpyxl.readthedocs.io/en/stable/tutorial.html#loading-from-a-file) · [单元格格式](https://openpyxl.readthedocs.io/en/stable/styles.html) |
| 结构化中间层 | DoclingDocument 的来源、组、表格与版面框可供扩展时参照，本轮采用本地 SQLite 单元结构。[Docling 文档模型](https://docling-project.github.io/docling/concepts/docling_document/) |

## 原功能分支的离线回归

2026-11-24（UTC）在上述克隆运行完整后端套件，退出码为 0。729 项中有 726 项通过，2 项可选 tokenizer 切块测试按默认配置跳过，1 项 PDF 双栏阅读顺序用例按预期失败。耗时 183.845 秒，离线网络访问尝试为 0。7 个前端套件退出码均为 0，其中 6 个套件共报告 156 项通过，另一个套件通过 11 条断言。前端使用受控 DOM 和请求响应。

## 主分支整合验证

以 GitHub `main` 的 `957edad` 建立独立克隆，单独移植 `d32cded`。原提交的 35 个文件逐一比对，产品代码和测试的增删行相同。原功能分支上另有回执类型注解和 Agent 回答策略两个提交，主分支继续使用基线版本的这些行为。

主分支候选的完整离线套件运行 724 项，721 项通过，2 项可选切块测试跳过，双栏 PDF 阅读顺序保留为 1 项预期失败。退出码为 0，记录到的网络尝试为 0。7 个前端套件全部通过。

使用全新 Chrome 158 配置和仅监听回环地址的临时服务，从网页上传合成 DOCX、建立词法索引并检索“华东 FY25”。打开首条引用后，界面定位到表 1 第 2 行，显示华东、FY25（万元）及 21.4。通过界面下载的原件与输入的 SHA-256 一致。纯扫描 PDF 上传后显示 1 页待 OCR，打开物理第 1 页后可沿原件链接取回相同字节。该扫描文档没有触发索引请求。此次验证覆盖浏览器功能链路，未测 OCR 识别准确率、真实企业资料或生产部署。

## 复现

在独立克隆根目录运行，可复用已有依赖环境。金标不读取日用 `data`。

```bash
PYTHONDONTWRITEBYTECODE=1 python -m unittest -v tests.test_multiformat_ingestion
PYTHONDONTWRITEBYTECODE=1 python -m tests.run_offline
for suite in tests/frontend/*.mjs; do node "$suite" || exit 1; done
```

复现旧基线时，在另一个临时目录解包 `git archive bdee36a`，仅复制当前的 `tests/test_multiformat_ingestion.py` 到该目录，再运行第一条命令。产品启动、既有服务数据库迁移、真实 OCR、GitHub 推送和汇入日用分支均不属于本次验证操作。
