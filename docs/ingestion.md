# 文档摄取与来源核对

<a id="current-ingestion"></a>

## 当前服务支持的资料

每次可上传一份 PDF 或 `.docx`，最大 10 MiB。解析器保留原件，将来源单元与检索文本写入同一 SQLite 事务。索引器在每个单元内切块，引用携带文档 ID 和单元序号。管理页可以下载原件，API 的 `/documents/{id}/pages/{n}` 可查看单元的结构和检索文本。

| 输入 | 来源位置 | 复核方式 |
| --- | --- | --- |
| PDF | 从 1 开始的物理页 | `source_unit.locator.page` 对应 PDF 阅读器中的页。纯图片页标 `needs_ocr`。图文同页、替换字符、只有矢量图形等情况标 `review`。已有文字仍可检索，页数含空白页。 |
| Word 正文段落 | `word/document.xml` 中的正文块和段落号 | 顺着文档正文阅读。`source_unit.value` 保留段落提取值，引用视图给出段落标签。 |
| Word 的规则表格 | 正文表号、行号和单元格列号，均从 1 开始 | `cells` 保留原值、列、列跨度，以及显式标注且网格可核验的表头和表头行。原表头里的单位随数值进入检索文本，例如 `FY25（万元） = 21.4`。`header_basis` 记录显式首行表头或无法归属。 |

DOCX 首批覆盖常见 Transitional OOXML 的主文档。遇到表格合并、嵌套、行列不齐、表头未显式标注（缺少 `w:tblHeader`）或含义不清，受影响的行保留定位和可读取的值，标记待复核并跳过该行的检索投影。页眉页脚、浮动对象、批注及修订内容仍需打开原件核对。Word 的位置序号随正文顺序排列，排版分页由打开原件的阅读器决定。

当扫描件或待复核文档没有可用于索引的文本时，文档状态为 `needs_review`，原件和来源位置仍可查。管理者可用 `GET /documents?status=needs_review` 找到这些文档。已有文字的混合资料可继续建索引，逐单元质量见 `metadata.quality_counts` 和 `source_unit.quality`。当前尚无 OCR 自动识别、PDF 双栏顺序重建、复杂 PDF 表格归属与跨页拼接。独立图片、旧式 `.doc`、PPT/PPTX 和 Excel 不在本轮上传范围内。

每次普通上传分配独立 `document_id`。业务版本由上传者填写 `document_version`，原件 SHA-256 与解析修订分别记录。`provenance.same_bytes_other_documents` 统计当前其他具有相同原件 SHA-256 的文档。文件名或内容相近的资料保持独立，旧引用仍指向当时的文档。可选持久导入使用 `request_id` 重放同一次上传。字段、冲突条件和复核回执见 [HTTP API](api.md#upload-contract)，合成样本及证据见[首批验收记录](multiformat-acceptance.md)。

## 历史解析练习与入库契约

> **以下为历史练习。** 记录范围为 2026-10-29～11-01；下文“当前／后续／未实现”沿用当时语境。个人 `ingest.py` 练习、代码骨架和勾选项未由本次文档整理修改或代验收。提及的教材是另一个本机学习目录中的资料，未随仓库发布，轻量验收 ZIP 也不包含它。

入库契约制定于 2026-10-29，2026-10-31 整合设计并收窄练习范围，解析库约定改为直接使用 `pypdf.PdfReader`。当时只读观察到练习已导入 PdfReader，却仍混用旧 `docs/page_content` 接口，尚未按新契约验收；原文件没有被覆盖。

按学习目的选择入口：

| 要做什么 | 阅读位置 |
| --- | --- |
| 手写 `parse_pdf`、`main` 与入口保护 | [当前实现设计](#current-design)，先理解输入和三个返回字段，再分两轮实现 |
| 理解上传后谁负责存储、状态和失败清理 | [后续上传与 SQLite 契约](#upload-storage-contract)，不是一次全部实现的练习任务 |
| 操作现行服务或核对表结构 | [API](api.md)、[数据库](database.md)、[架构](architecture.md) |

独立的 `rag_app/` 服务与手写练习分开：2026-10-31 的 MVP 已有上传、保存、SQLite、状态查询、页级正文和全文索引，当时尚无向量检索；现行服务另有三种检索模式、模型会话与生成离线工程。服务路径为 `rag_app/documents/records.py`、`documents/processing.py`、`retrieval/index.py`。这些能力和服务测试不代表个人练习完成，也不代替真实调用与正式质量验收。服务现状以 [README](../README.md) 和 [API](api.md) 为准；HTTP 状态码与文档处理状态要分别看。

<a id="current-design"></a>

## 当前实现：ingest.py

### 1. 在系统中的位置

```text
上传预检（大小、扩展名）                  后续
    → SQLite 建立 received 记录          后续
    → 保存原文件                        后续
    → parse_pdf(Path)                   本版
    → 返回 text / page_count / metadata  本版
    → SQLite 提交正文和元数据 → parsed    后续
    → 补页级来源 → 切块 → 向量化          更后阶段
```

本版负责读取已存在的本地 PDF、检查解析结果、返回普通 Python 字典。`main()` 只负责选样本、调用函数和展示结果。

上传、文件大小和扩展名预检、原文件保存、UUID、数据库事务和状态、HTTP 响应、OCR、切块与向量化均不属于本版。解析函数不打印、不写文件、不写数据库。

解析成功不等于状态已经是 `parsed`；后续必须提交 SQLite 成功后才标记成功，见本文件[后续入库契约](#upload-storage-contract)和 [API 契约](api.md)。当前项目采用同步处理，不照搬教材中 worker、队列与异步发布的整套流程。

### 2. 输入和路径：只接收 Path

固定签名：`parse_pdf(file_path: Path) -> dict`。

`-> dict` 只说明预期返回类型，不会自动创建字典或检查字典的键；返回值仍须按下文的字段约定构造。

- `Path` 是标准库 `pathlib` 的路径对象，是本版工程约定，不是 Python 强制要求。
- 调用方构造路径，例如 `parse_pdf(Path("data/dummy.pdf"))`；本版不接收字符串、文件字节、文件流或 URL。
- 注解不会自动校验或转换类型。当前由调用方按约定传入 `Path`，不要求另写 `isinstance` 和完整主动校验。
- 相对路径以调用时的当前工作目录为基准，不自动相对于脚本目录。调用 PdfReader 前用 `file_path.resolve()` 统一为绝对路径；这一步不是文件存在性校验。
- 输入应指向已存在的本地 PDF。创建 `Path` 对象不会读取文件；缺文件、目录、权限或解析失败由库自然报错，保留异常，不预先保证某个具体异常类型。
- 不修改当前工作目录，不隐式下载文件，不承诺展开 `~`。扩展名预检留在上传入口；能否解析由 PDF 库判断。

`main()` 用 `Path(__file__).resolve().parent / "data" / "dummy.pdf"` 构造样本路径，因此从其他工作目录启动脚本也能找到项目样本。函数本身不写死这个路径。

只接收 `Path` 的理由：路径构造放在调用方，解析函数的输入保持一种类型，路径基准也可以明确解释。

### 3. 解析库与读取顺序

默认使用已有的 `pypdf.PdfReader`。`langchain-community` 的[官方退役公告](https://github.com/langchain-ai/langchain-community/issues/674)针对该集合包，不表示整个 LangChain 或独立集成包停止维护。本次只改文档约定，不安装、卸载或升级环境，也不改写已有代码。

1. 用 `file_path.resolve()` 得到统一的绝对路径，再构造 `PdfReader(path)`。当前已核验 pypdf 6.21.4 支持 `Path`；沿用 `strict=False`、`password=None`。
2. `reader.pages` 是页面序列，`len(reader.pages)` 给出物理总页数；空白页和仅图片页也计入。
3. 逐页调用 `page.extract_text()`，把无文字结果作为空字符串，每页去除首尾空白；保留每页条目，再由应用用 `"\n\n".join(...)` 拼接并去掉整体首尾空白。
4. 从 `reader.metadata` 选择下表约定的字段，整理返回结果；不直接复制底层元数据对象。

`mode="single"`、`mode="page"`、`pages_delimiter`、`extract_images` 是旧包装器的参数，不属于 `PdfReader`；没有 `load()` 或 `page_content`。`extract_text()` 是页面的方法，不是 Reader 构造参数。本版不做 OCR。

### 4. 返回字段及来源

外层继续返回 `text`、`page_count`、`metadata` 三个键的普通 `dict`，不是 JSON 字符串。

| 字段 | 类型和含义 | 来源 |
| --- | --- | --- |
| `text` | 整份非空正文 `str` | 逐页提取、用两个换行拼接，再 `.strip()` |
| `page_count` | PDF 物理总页数 `int` | `len(reader.pages)`，不按有文字的页数计算 |
| `metadata` | 下列四个键组成的新 `dict` | 由应用显式整理，不是 `dict(reader.metadata)` |

metadata 固定选择四项：

| 键 | 类型 | 取值与旧约定映射 |
| --- | --- | --- |
| `source` | `str` | `str(已 resolve 的 Path)`；保留旧键名，由应用补回 |
| `total_pages` | `int` | 与 `page_count` 相同；保留旧键名，不再由包装器添加 |
| `title` | `str` 或 `None` | `reader.metadata.title` 是字符串时转成普通 `str`，否则为 `None` |
| `author` | `str` 或 `None` | `reader.metadata.author` 按同样规则处理 |

`reader.metadata` 本身可能为 `None`，此时 title/author 都填 `None`。PDF 底层值可能是专用对象、字节或日期对象，不能假设整份字典均可 JSON 序列化；本版不复制 producer、creator、日期或任意额外 PDF 字段，也不编造章节和版本。上述四项可经 `json.dumps`，序列化和保存仍属于后续职责。

当前只主动检查整份 `text` 是否为空，为空抛 `ValueError`；不额外实现页数类型、结果数量等完整主动校验。metadata 的四字段归一化是返回契约的一部分。

`metadata["source"]` 是内部绝对路径。后续保存层生成项目相对 `source_path`，API 用它替换对外 metadata 的 source；保留 total_pages/title/author，不能把绝对路径直接暴露到响应。

### 5. 当前只增加空正文检查

成功返回三个字段，失败抛异常。当前唯一主动检查是：正文 `.strip()` 后为空，抛 `ValueError("PDF 未提取到正文")`；不定义自定义异常类。

缺文件、不可读路径、损坏 PDF、零字节文件、无法解密等错误让库自然上抛；`main()` 暂不捕获，直接看 traceback。无需逐项手写 `try/except`，也不用 `except Exception` 返回空字典、`None` 或报错文字伪装成功。零字节文件属于解析失败，不等于有效 PDF 的空正文。

后续核对：输入类型、普通文件、结果数量、页数结构和加密限制，在需要稳定外部接口时再完善。已核实 `password=None` 时库会尝试空密码，因此这里接受无需提供密码即可读取的文件；不是拒绝所有带加密标记的 PDF。

接 API 时再确定业务异常、错误码与 HTTP 映射；需要区分空正文时可以引入专门异常，但不能把所有 `ValueError` 一律当成空正文。只有能恢复、转换或补充业务上下文的层才捕获异常；转换时保留原始原因。文件清理、事务回滚与失败状态都由外层流程负责，当前不实现。

### 6. 合并正文的边界

本版只得到文档级正文与元数据，不提供逐页文本、页码到正文的映射或精确 PDF 引用。页间空行用于避免文字黏连，不能当作可靠的页码定位协议。

整份文件提取为空时抛 `ValueError`；空提取可能来自扫描件、空白页或解析限制，不能单凭空字符串确定原因。一页有文字、另一页只有图片时，整体仍可能成功；这不表示图片页内容已经提取完整。

进入切块与引用阶段前，需要从原文件补逐页来源信息。以后切块的字符偏移应明确基于哪份规范化文本，不能直接当作原 PDF 页码。当前返回的三个字段和解析、保存分工可以继续沿用，页级结构在下一阶段补充。

### 7. 文件骨架与调用顺序

以下只有接口和占位，不是完成的实现，也不能据此通过验收。不引入额外服务类、数据模型框架或新模块。

```python
from pathlib import Path

from pypdf import PdfReader


def parse_pdf(file_path: Path) -> dict:
    # 待实现：统一绝对路径、逐页提取与拼接、整理四项 metadata、检查空正文、返回。
    raise NotImplementedError("待实现")


def main() -> None:
    sample_path = Path(__file__).resolve().parent / "data" / "dummy.pdf"
    # 待实现：调用 parse_pdf，展示正文、页数和 metadata 以便核对。


if __name__ == "__main__":
    main()
```

调用顺序：直接运行脚本 → `main()` → `parse_pdf(sample_path)` → `PdfReader(path)` → 遍历 `reader.pages` → `page.extract_text()` → 自行拼接与整理字段。

其他模块 `import ingest` 时，只导入依赖、定义函数，不调用 `main()`、不解析样本、不打印解析结果、不创建数据库。第三方库自己的导入警告与项目的解析副作用分别判断。

### 8. 两轮实现与验收

第一轮完成正常路径：接收 `Path`、加载 PDF、提取并返回三个字段，写好 `main()` 与入口保护。第二轮只补空正文的 `ValueError` 检查并复核结果。两轮都不写上传、SQL、自定义异常或整套主动校验。

当前必做，以下均待执行：

- [ ] `data/dummy.pdf` 返回正文 `Dummy PDF file`、页数 1 和来源 metadata；该预期来自历史记录，不是新函数测试结果。
- [ ] 用 `Path` 调用，能说明函数相对路径基准与 `main()` 的脚本目录基准；导入 `ingest` 不自动解析、打印或写入业务数据。
- [ ] 有效但整份无可提取正文的 PDF 抛 `ValueError`；缺少对应样本时明确记为未测。
- [ ] 能说明页数来自 `len(reader.pages)`，空提取页仍计数；metadata 只含四项可 JSON 序列化字段，返回 `dict` 不等于已保存数据库。

后续查阅，不作为本轮完成门槛：用教材两页 document-probe.pdf（本地资料未发布） 核对页数；分别观察缺文件、坏 PDF、不可读与需密码文件的库异常；接 API 时再补输入/页数检查、错误映射和来源路径处理。没有逐一验收这些情况时，不宣称覆盖全部错误。

阅读入口：教材分期阅读（本地资料未发布）。当前只需 Path、PdfReader 页面与字段和模块职责；不懂 dict 时再读 JSON 基础，存储和 HTTP 在对应阶段阅读。

只在实际执行后记录命令、输入、结果和剩余问题；课程实验、文档存在或骨架可读均不等于本项目验收通过。

### 9. 核实依据与项目状态

- 本机只读核实：Python 3.12.3、pypdf 6.21.4；[该版本 PdfReader 接口](https://pypdf.readthedocs.io/en/6.21.4/modules/PdfReader.html)支持 Path，[metadata 文档](https://pypdf.readthedocs.io/en/6.21.4/user/metadata.html)说明字段可缺失。官方 community 退役公告与独立集成包方向已核对。
- 历史 PyPDFLoader 脚本曾读取 dummy.pdf 得到 `Dummy PDF file`、1页。本次另用已安装 PdfReader 直接读取样本确认同样正文与页数；这不是执行或验收项目函数。
- 当前磁盘 `ingest.py` 只读观察：已导入 `PdfReader`，但仍调用 `docs[0].page_content.strip()` 一类旧接口。迁移尚未完成；本次没有执行、修改或验收练习，服务测试不代替练习完成。
- 手写练习仍未运行或改写，编辑器草稿保留。后续授权的独立服务已实现上传、保存、SQLite 与状态查询，并在项目虚拟环境补装 Web 服务依赖；其隔离测试不等于手写练习已验收。

<a id="upload-storage-contract"></a>

## 后续：上传与 SQLite 入库契约

以下保留入库分工契约供学习；独立本地服务已实施并完成隔离验收，具体证据见 `PROJECT_STATUS.md`（项目根目录历史记录）。文末勾选项保留为个人练习的验收记录，不以服务测试代填。这里的输入是上传文件字节及原始文件名，与上面的 `Path` 函数参数属于不同层次。

### 范围与输入

接收一个可提取文字、无需密码的 PDF，保存原文件，解析正文，并将内容、来源元数据和处理记录持久化到本地 SQLite，重启后可按 document_id 查询。初版按请求同步处理。

输入为文件字节及原始文件名；大小上限初版设计为可配置的 10 MiB（10 × 1024 × 1024 字节），恰好等于上限可接收。读取上传内容时累计检查大小，不仅依赖声明长度。检查 .pdf 扩展名，但不能以扩展名代替实际解析校验。

本轮不实现 OCR、切块、向量化、后台队列。扫描件没有可提取文字时按失败处理。

### 输出与状态

返回 document_id、status，以及成功摘要或错误。成功摘要包含 original_filename、byte_size、page_count、text_length；失败包含 error.code 和简短 error.message，不返回内部堆栈。

- received：预检通过并已建立 SQLite 记录，保存或解析尚未完成。
- parsed：原文件已保存，非空正文和元数据已提交到 SQLite；不等于已经切块或向量入库。
- failed：处理失败，保留错误原因，不得作为可检索的成功内容。

正常同步请求最终返回 parsed 或 failed；按 ID 查询可以看到 received。预检拒绝时返回 document_id=null、status=failed，不建处理记录；通过预检后分配 UUID，后续失败返回该 ID；ID 已分配不代表记录一定创建成功，首次 SQLite 写入失败时查询可能返回 404。

### 保存和处理规则

1. 使用 UUID 作为内部 ID；原文件保存为 data/originals/<document_id>.pdf，原始文件名只作元数据，不拼入存储路径。同名上传分配不同 ID，不覆盖；初版不去重。
2. 预检通过后先提交 received 记录，再将文件写入同目录 <document_id>.part；写完后以不覆盖已有文件的原子硬链接建立 .pdf 并移除 .part，才开始解析。
3. 提取正文，去除首尾空白后必须非空。SQLite 同一条记录保存 document_id、original_filename、source_path（项目相对路径）、byte_size、page_count、text、metadata_json、status、error_code、error_message、created_at、updated_at。metadata_json 是 TEXT 列：保存层用 json.dumps 将 metadata 字典变为字符串，读回后再用 json.loads 还原，不先创建 .json 文件。解析 metadata 采用本版四字段白名单；业务版本、章节另按后续契约管理，不从 PDF 元数据猜测。
4. 正文、元数据和 parsed 状态在同一个 SQLite 事务中提交，提交成功后才返回成功。重启后只通过 SQLite 查询结果，不依赖内存；成功内容读取仅选择 parsed。

### 失败、残留和重试

- 超过大小上限或扩展名不符：分别返回 FILE_TOO_LARGE / UNSUPPORTED_FILE，不留文件或处理记录。
- 坏 PDF、密码保护或解析异常：PARSE_FAILED；解析后无文字：NO_TEXT；原文件保存失败：SAVE_FAILED；SQLite 失败：PERSIST_FAILED。
- SQLite 回滚不会自动删除已写出的 PDF；文件清理由流程显式执行。处理失败时回滚未提交内容，尽力将记录置为 failed，正文和解析元数据不作为成功内容保留；删除该 ID 的 .part 和原文件。清理失败须在错误信息中注明，保留 ID 便于定位，不得返回 parsed。
- 文件保存后无法读取、缺少解密依赖或程序缺陷，需要按服务器失败处理，不一律归为坏 PDF；稳定分类与异常转换在接 API 时补充。
- SQLite 不可写时可能无法记录 failed：仍返回失败。重启时将遗留 received 标为 failed（INTERRUPTED），清空其未完成内容并清理对应文件；若数据库仍不可用则暂停接收。未关联记录的孤立文件不自动扫描删除，留待维护者核对；只清理明确属于未完成处理记录的文件，不影响已成功文件。
- 重试采用重新上传并分配新 ID，不复用失败 ID、不自动重试；已有失败记录保留。重启恢复与清理在接收新上传前同步完成，不另建后台队列。

### 待执行验收

- [ ] 上传 dummy.pdf：返回 parsed、1 页，正文可读到 Dummy PDF file，原文件存在。
- [ ] 重启后按 ID 能查到相同正文、来源元数据和 parsed 状态。
- [ ] 两次上传同名文件得到不同 ID，两个原文件都存在且互不覆盖。
- [ ] 检查恰好等于上限与超出上限的输入，确认边界行为及无残留。
- [ ] 损坏、密码保护、无文字 PDF 分别返回预期错误，查询无成功内容。
- [ ] 模拟原文件保存失败和 SQLite 提交失败：返回失败，不产生可查询的 parsed 内容。
- [ ] 中断 received 处理并重启：记录变为 failed，对应残留按规则清理；再次上传能独立处理。


## 阶段一职责与身份记录

`processing.parse_pdf` 只返回页文本、整文和元数据，不处理文件保存、状态或 SQL；`Store` 保留编排和兼容入口，`errors.ServiceError` 提供一致错误，`config` 提供执行与轨迹共用的公开配置。手写 `ingest.py` 仍是独立练习，没有自动代修。

新上传使用本次 content 摘要、实际 pypdf 配置和含空页的页哈希生成解析 revision，在保存 pages/parsed 的同一事务记录。显式首次索引才在 chunks/FTS/ready 的同一事务记录实际切分规则。旧资料不读取原件、不后台回填；没有档案仍可原样检索，但不宣称知道其原件或解析历史。
