# 当前 SQLite 数据库与离线索引

维护核对：2026-11-13。本文主要维护单活动知识库的表与事务；总览见[架构](architecture.md)。本项目是本地开发和展示项目，可以停服后重建索引，不维护在线多代发布。

## 从哪里读代码

| 责任 | 当前文件与入口 |
| --- | --- |
| 文档导入、物理页、删除 | `rag_app/documents/records.py`：`Store.initialize/ingest/page/delete` |
| PDF 解析与默认切块 | `rag_app/documents/processing.py` |
| 来源身份与引用核对 | `rag_app/documents/evidence.py` |
| 连接关闭、提交和回滚 | `rag_app/db.py`：`connect` |
| 单活动索引转换、重建、状态 | `rag_app/retrieval/index.py`：`initialize/rebuild/status` |
| 词法、向量、混合查询 | `rag_app/retrieval/search.py`：`search` |
| 离线命令 | `rag_app/cli.py` |
| trace 记录与清理 | `rag_app/tracing.py`；不负责检索业务身份判断 |

主链：导入 → 保存物理页 → 构建索引 → 查询 → 核对页引用。原 `core.py`、多代 build/verify/publish 入口已移除。

## 应用中的其他存储

下方 SQL 是核心知识库表的说明，**不是整个应用的完整 schema 导出**。可选 `upload_requests` 位于主知识库，索引任务位于独立 `jobs.sqlite3`，契约见[索引任务](indexing-jobs.md)。查询诊断使用独立轨迹库；已提交聊天使用 `conversations.sqlite3` 与官方 LangGraph saver，见[连续对话](local-conversations.md)。各库不在一个跨库原子事务中；既有知识库快照工具不自动纳入会话库。

## 保存什么

默认主库是 `data/knowledge.sqlite3`，原件是 `data/originals/<UUID>.pdf`。`--root` 指定的是整个数据目录，不是数据库文件。原件和 trace 清理不属于主库的一次 SQLite 事务。

- `documents`：一次上传的 UUID、文件名、解析正文和状态、来源元数据。重复上传仍是不同 UUID。
- `pages`：按文档保存 1 基物理页，空页也保留；不是 PDF 印刷页码。
- `document_evidence`：原件摘要、真实解析配置、页清单及 revision。没有此记录的历史文档仍为未记录历史身份，不能用当前配置伪造。
- `document_deletions`：永久删除墓碑及 `pending/complete` 清理状态；没有指向 documents 的外键，以便删除主记录后保留墓碑。
- `chunks`：当前活动片段、页内范围、词项、分块配置和可选向量。
- `chunks_fts`：FTS5 词法检索；`rowid = chunks.chunk_id`。SQLite 自动生成的 FTS 影子表不直接维护。
- `index_metadata`：唯一一行当前索引身份与配置。`index_id` 用于识别当前内容，不是历史代目录或发布指针。

`chunks` 到文档有外键；它到 pages 的同页关系、原文切片一致性，以及 chunks 与 FTS 的对应关系由应用校验和事务维护，不能说 SQL 已强制执行全部关系。

## 当前完成初始化后的建表结构

以下是供**空的临时库**核对的最终结构，不是对已有数据执行的迁移脚本。实际初始化先在 `records.py` 建基础表，再由 `retrieval/index.py` 补索引列和元数据；首次初始化还会插入唯一元数据行。`IF NOT EXISTS` 本身不迁移旧列。

```sql
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    status TEXT NOT NULL,
    page_count INTEGER,
    text TEXT,
    metadata_json TEXT,
    source_url TEXT,
    document_version TEXT,
    error_code TEXT,
    error_message TEXT,
    index_status TEXT NOT NULL DEFAULT 'not_indexed',
    index_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    page_number INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (document_id, page_number)
);
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id INTEGER PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    page_number INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    text TEXT NOT NULL,
    search_terms TEXT NOT NULL DEFAULT '',
    chunking_spec_json TEXT,
    vector BLOB,
    vector_sha256 TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(search_terms);
CREATE INDEX IF NOT EXISTS idx_documents_created
    ON documents(created_at DESC, document_id ASC);
CREATE INDEX IF NOT EXISTS idx_documents_status_created
    ON documents(status, created_at DESC, document_id ASC);
CREATE INDEX IF NOT EXISTS idx_chunks_document_page
    ON chunks(document_id, page_number);
CREATE TABLE IF NOT EXISTS document_deletions (
    document_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK(state IN ('pending','complete')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS document_evidence (
    document_id TEXT PRIMARY KEY NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    identity_version INTEGER NOT NULL CHECK(identity_version = 1),
    source_sha256 TEXT NOT NULL,
    parser_spec_json TEXT NOT NULL,
    page_manifest_json TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    chunking_spec_json TEXT
);
CREATE TABLE index_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    index_id TEXT,
    lexical TEXT NOT NULL,
    chunking_spec_json TEXT NOT NULL,
    embedding_spec_json TEXT
);
```

基础表的状态枚举、UUID、非负大小、JSON 和页号范围主要由服务校验，DDL 没有全部对应 CHECK。普通 rowid 表的 `documents.document_id TEXT PRIMARY KEY` 也不等于显式 NOT NULL。除了 evidence 的明确 CASCADE，其余外键不能代替删除流程。

## 片段和向量的实际布局

`start_offset/end_offset` 是保存页文本上的 Python Unicode 字符半开区间；必须满足 `chunk.text == page.text[start:end]`。默认分块为 900 字符、重叠 120 字符，不跨页。`chunk_id` 是内部整数，重建时重新编号，不作为稳定文档身份。

`search_terms` 保存实际词项；默认 `tf` 保留词频，并同时写入 FTS。`chunking_spec_json` 记录各块的分块规范；单次部分重建可能保留其他文档的不同规范，元数据会明确记录混合配置。

向量直接位于每个 chunk 的 `vector` BLOB：当前固定 512 个 NumPy `float32`，共 2048 字节，由 `vector.tobytes()` 写入，按 `np.float32` 读取。当前不是独立向量文件，也不是另一个向量数据库。`vector_sha256` 是该 BLOB 的 SHA-256；读取时核对字节长度、摘要和向量数值契约。

`index_metadata.embedding_spec_json` 保存编码器 `fingerprint` 与 `contract`。查询编码规范须匹配；没有向量时配置及向量列为 NULL。模型可用不代表索引已有向量。向量配置或数据损坏会明确报错，不静默退回词法；TF 查询不需要解析可选向量配置。

## 重建与失败边界

`rebuild` 先读取保存的页和现有块，在内存构建、验证候选及可选向量，再以一个 `BEGIN IMMEDIATE` 事务复核来源并替换 chunks、FTS、索引配置，同时提交相关文档的 ready 状态和分块档案。没有 staging/verified/published 多代状态，也没有兼容双表投影。

指定单文档时仍保留其他已索引文档的块；不是删掉整个库只留下目标文档。显式向量构建会编码最终活动快照的全部块。**不带编码器的重建会形成词法快照，清空该快照的向量和编码配置**，需再次显式准备才能使用 dense/hybrid。

构建或提交失败保留上次已提交索引及文档状态，修复原因后手动重试；不先持久化新 indexing 状态，不要求为这类失败重启。初始化仍处理历史遗留的 indexing 标记以及中断的 received 上传。SQL 事务回滚不等于回滚原件或 trace 文件。

迁移旧本地索引时只转换已保存的活动派生数据并去掉旧 generation 表，不重新解析 PDF，不编码真实文本。检测到旧 ready 向量文件时明确报 `LEGACY_VECTOR_CONVERSION_REQUIRED`，不静默丢弃。已完成迁移的库用 `index_metadata` 识别，不重复转换。

## 删除与引用

删除的第一事务提交墓碑并撤下该文档的页、正文、证据、块及 FTS，更新当前 `index_id`；即使后续清理失败也不能继续查询该内容。随后清理原件和关联 trace，最后移除 documents 记录并置 `complete`。失败保留 `pending`，使用同一 UUID 重试；晚到 trace 写入检查墓碑，不能恢复已删内容。

引用使用真实文档 UUID、1 基物理页和已保存页的精确片段。不能通过恢复旧数据库做自动索引回退，这会一并回滚删除事实。灾备恢复与日常重建是两件事。

## 离线操作入口

在 WSL 的项目根 `/path/to/rag-playground` 操作。以下只是命令说明，本次文档更新没有运行这些命令或启动服务。

```bash
# 服务关闭后查看状态，或显式重建词法索引
.venv/bin/python -m rag_app.cli --root data status
.venv/bin/python -m rag_app.cli --root data rebuild

# 可选：只重新切分指定文档，仍保留其他文档的索引
.venv/bin/python -m rag_app.cli --root data rebuild --document <UUID>
```

向量构建需使用已安装向量依赖的解释器，并同时提供 `--vectors --model-dir <已核验的本地模型目录>`；它不下载模型。`--token-split` 是显式的 256-token 候选，默认仍为 900/120。CLI 与 `run_local.py` 共用 `data/.local-service.lock`；服务占用时返回 `LOCAL_SERVICE_RUNNING`。失败输出明确 `error_code` 并退出 1，先处理原因再重试，不删数据库。

CLI 的 `status` 也会调用初始化；它不是针对任意旧库的纯只读检查工具。需要保留旧版本时先备份，勿将诊断命令当作绕过迁移的方式。

## 文档核验范围

`tests/test_database.py` 使用临时库和合成 PDF，覆盖文档/页约束、查询索引、页内引用以及块和 FTS 的事务回滚。该测试只比较部分文档 DDL；本次另外逐表核对上述最终结构的列、外键和索引与当前初始化结果一致。没有对真实数据库执行建表或重建。
