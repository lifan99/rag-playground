<a id="experimental-recovery-snapshot-audit"></a>
# 实验性恢复快照检查

范围补充（2026-11-13）：现有捕获、清单核验和恢复检查不自动包含 `conversations.sqlite3`，不能作为整个应用聊天历史的完整恢复点；迁移会话需停服后另行保留会话库，见[连续对话](local-conversations.md)。本页批次验证数字仍属 2026-11-11 原时点，本次未重跑。

`evaluation.recovery_audit` 检查调用方明确选定、已经隔离的快照副本。它读取知识库、任务回执、原文件及明确指定的轨迹归档副本，报告不一致之处；不会初始化应用，也不改变文档、任务、删除状态、索引或归档。

**检查通过不代表快照是最新的，也不代表可以安全恢复。** 每份报告都会保留这些限制：快照来源、最新删除事实及独立数据库文件的来源未经验证，且缺少共同捕获时间点。

可选的[停服后捕获实验](snapshot-capture.md)可以在调用方明确保证来源静止、且数据库符合独立文件要求的前提下，产生这些隔离副本。恢复检查器不解析捕获工具的清单，因此退出码为 0 不能证明捕获完成，也不能把 incomplete/unconfirmed 捕获升级为完整捕获。

独立的[只读清单核验器](snapshot-verify.md)可核对当前已发布的捕获清单、固定布局和文件字节是否一致，但不认证清单，也不还原原始捕获回执。清单核验与本页的语义检查须分别判断；即使两者都通过，也不证明快照最新或可安全恢复。

<a id="inputs-and-invocation"></a>
## 输入与调用

在代码 checkout 中，使用已有 Linux/WSL Python 环境运行：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m evaluation.recovery_audit \
  --snapshot-root /path/to/already-isolated/document-snapshot \
  --trace-snapshot-root /path/to/already-isolated/trace-snapshot
```

文档快照包含 `knowledge.sqlite3`、`jobs.sqlite3` 和 `originals/` 的直接子项；轨迹快照包含 `query-traces.sqlite3`。若应用配置了外部归档，必须明确提供其副本。命令不会自动发现应用配置、读取环境中的数据根目录兜底值或搜索其他目录。

若有意只做部分检查，可用 `--trace-not-supplied` 替代 `--trace-snapshot-root`。此时轨迹覆盖始终不可用，退出码为 2。任务库或归档文件缺失，可能是功能从未使用，也可能是备份不完整；命令只报告缺失，不推断其历史。

输入必须是指向独立、静止快照副本的绝对路径。数据库须为独立文件：只要存在匹配的 WAL、SHM、回滚日志或超级日志辅助文件，该组件就不受支持。即使辅助文件为空，也会拒绝检查该库。工具不会丢弃辅助文件、执行 checkpoint、重建 WAL 视图或替调用方准备快照。没有辅助文件也不能证明完整性，因为必需的 WAL 可能在检查前就已被遗漏。

这是实验性评测工具，不是生产恢复命令。它没有修复、恢复、删除、清除、重试、schema 迁移或启动服务选项。不得凭检查结果替换活动数据库或对外提供恢复副本的服务。

<a id="what-the-report-means"></a>
## 如何解读报告

标准输出为单份 `rag-recovery-audit/1` 文档，包含各组件覆盖情况、固定发现代码、默认上限、运行时 SQLite 版本和始终保留的限制说明。发现项按确定性顺序排列。报告不含文档文件名或正文、问题或回答文本、轨迹记录、任务载荷、claim token、来源路径、原始异常消息或 SQLite 原始诊断。

受影响记录用经过校验的生成 ID 标识，其他名称或标识符用哈希表示。数据库摘要只标识检查过的文件，不证明真实性或最新性。即使内容已精简，报告仍应作为本地元数据保管；工具不通过网络发送任何内容。

| 退出码 | 含义 |
| --- | --- |
| 0 | 请求的检查已完成，只有信息性发现。不证明恢复安全或最新性。 |
| 1 | 检查已完成，发现警告或错误。 |
| 2 | 检查被拒绝或不完整：组件缺失、辅助文件或 schema 不受支持、权威记录无效、引用覆盖不可用、超出预算、读取失败，或观察到来源变化。此状态优先于退出码 1。 |

支持的 schema 投影会检查普通表身份、必需列的名称/类型/可空性、主键结构及预期外键声明。可选的 `upload_intents` 表另见下节；缺少该表属于受支持的旧快照，不会使覆盖变为部分覆盖。随后，工具在私有副本上执行 SQLite 完整性和外键检查。这不是对每项 schema 约束的认证，也不是完整的 FTS/向量一致性证明。未知 schema 只会被报告，不会被迁移。

主要发现类型：

- `ORIGINAL_MISSING`、`ORIGINAL_SIZE_MISMATCH`、`ORIGINAL_HASH_MISMATCH`：已解析来源缺少原件，或原件与记录中的大小/证据 SHA-256 不符。缺少受支持的证据时报告 `ORIGINAL_HASH_UNVERIFIABLE`；不会重新解析 PDF 来制造替代身份。
- `ORIGINAL_UNREFERENCED`、`FAILED_UPLOAD_RESIDUAL`、`UPLOAD_STATE_REQUIRES_REVIEW`、`ORIGINAL_PART_RESIDUAL`：观察到残留物或未完成的上传状态。这些只是发现项，绝不是删除指令。
- `DELETION_PENDING` 和 `PENDING_DELETION_*_RESIDUAL`：清理未完成。残留 PDF 或轨迹不表示该来源可以进入索引。
- `COMPLETE_DELETION_ORIGINAL_RESIDUAL`、`COMPLETE_DELETION_TRACE_RESIDUAL`、`COMPLETE_DELETION_DOCUMENT_RESIDUAL`、`TOMBSTONE_CONTENT_RESIDUAL`：选定文件中的数据与墓碑不一致。complete 墓碑可能隐藏旧副本中的原件，但文件仍留在磁盘；应用的幂等删除遇到 complete 墓碑会提前返回。本检查器既不修复这种不一致，也不声称已物理擦除。
- `JOB_INDEX_HISTORICAL`：成功回执指向另一个索引 ID。这是信息性发现，可能由正常的后续重建或删除造成，不能单独据此判定备份不匹配。`JOB_INDEX_ID_MATCH` 也只提供信息；两者都不证明当前来源可用。
- `JOB_SUCCESS_WITHOUT_CURRENT_INDEX`、`JOB_SCOPE_NO_LONGER_PRESENT`：历史成功不证明来源/索引仍存在于选定知识库副本中。若权威知识库记录无效，依赖它的比较会标为不可用，不会从过滤后的行推断不存在。
- `JOB_RUNNING_SNAPSHOT`、`JOB_TARGET_DELETED`、`JOB_TARGET_MISSING`：持久化任务需要对照选定知识库复查。检查器不领取、恢复、取消或重试任务；失败任务也不是删除台账。
- `TRACE_RECORD_INVALID`、`JOB_RECORD_INVALID`：格式错误的记录不会被解释为空引用；引用覆盖会标为不完整。
- `SOURCE_CHANGED_DURING_AUDIT`：观察期间，来源目录项、文件身份/元数据或目录绑定发生变化。所有派生观察和发现项均不再输出，结果为不完整。

检查会直接读取复制的原始轨迹行，包括已过期和当前被隐藏的记录。这里刻意不使用普通 `TraceArchive.read()` API，因为其保留/删除过滤可能隐藏物理残留。严格、有界地解码 JSON 后，复用当前纯轨迹 schema/引用校验器。

未知文档引用属于信息性发现，因为失败查询可以合法地引用不存在的来源。存储中存在残留，也不证明当前应用会对外暴露这些记录。

<a id="optional-durable-upload-receipts"></a>
## 可选的持久上传回执

存在 `upload_intents` 时，检查器核对其版本 1 的有序列/类型/可空性/默认值/主键投影、无外键要求，以及请求、文档和任务身份上的完整唯一索引。部分唯一索引不能证明该约束成立。这是受支持的投影检查，不是 SQL DDL 等价性检查。

在行数上限内，工具校验规范身份、策略版本、允许的状态、UTC 时间戳、指纹/revision 格式，以及固定 UUIDv5 任务身份。已解析的回执状态必须有 `rev1:` revision；已删除回执必须清除指纹和 revision。

来源比较使用选定知识库副本中的文档、墓碑和证据 revision；任务比较使用选定任务库副本中的固定任务 ID、HTTP 来源、重试策略及精确重建范围。无效的权威知识库或任务记录会使相关比较不可用；绝不将被排除的无效行当作不存在的证据。可选组件格式错误时，可以单独标为不完整，已独立检查的物理来源清单仍可保持可用。

| 发现类型 | 含义 |
| --- | --- |
| `UPLOAD_INTENT_DOCUMENT_MISSING`、`UPLOAD_INTENT_SOURCE_STATE_MISMATCH`、`UPLOAD_INTENT_TOMBSTONE_MISMATCH`、`UPLOAD_INTENT_DELETED_WITHOUT_TOMBSTONE` | 回执与选定来源/删除事实不一致。 |
| `UPLOAD_INTENT_REVISION_MISMATCH`、`UPLOAD_INTENT_REVISION_UNAVAILABLE` | 回执 revision 与证据不符，或缺少有效证据，无法比较。 |
| `UPLOAD_INTENT_DELETED_UNSCRUBBED`、`UPLOAD_INTENT_JOB_ID_MISMATCH` | 已删除回执仍保留指纹/revision，或任务 ID 不符合确定性契约。 |
| `UPLOAD_INTENT_PUBLISHED_JOB_MISSING`、`UPLOAD_INTENT_JOB_CONFLICT`、`UPLOAD_INTENT_JOB_BEFORE_READY` | 已发布历史缺失、固定任务的范围冲突，或任务在来源就绪前投递。 |
| `UPLOAD_INTENT_DELIVERY_PENDING`、`UPLOAD_INTENT_DELIVERY_PUBLISHING`、`UPLOAD_INTENT_DELIVERY_UNCERTAIN` | 已保存的投递状态需要复查；检查器不派发、确认或重试投递。 |
| `UPLOAD_INTENT_JOB_PRESENT`、`UPLOAD_INTENT_DELIVERY_UNACKNOWLEDGED` | 选定历史中存在匹配任务，不限执行状态。这不会执行任务，也不证明当前索引可用。 |
| `UPLOAD_INTENT_RECEIVING`、`UPLOAD_INTENT_PARSE_FAILED`、`UPLOAD_INTENT_UPLOAD_INTERRUPTED` | 上传/解析清单未完成，不会自动重新解析。 |

指纹只检查格式及删除后是否清除；快照没有规范化的 multipart 请求，因此不会据此重新计算指纹。历史成功任务的索引差异仍只是信息性发现。回执检查不能建立数据库共同时间点、确认最新删除事实或证明快照最新。

可选组件可能违反 CHECK 约束，但核心数据仍可读取。只有全库完整性诊断少于 100 条、且每条都精确为 SQLite 对 `upload_intents` 的 CHECK 失败诊断时，才允许在私有副本上尝试保守隔离：

1. 暂时禁用 CHECK 求值后，第二次全库结构检查必须通过。
2. 恢复 CHECK 求值，再对每张固定核心表分别执行完整性检查，且必须各自通过。

其他错误、混合错误、可能截断的 100 条错误结果，以及预算耗尽，都会拒绝这一隔离尝试。即使出现异常或进度中断，也会恢复 CHECK 配置。此情况报告 `UPLOAD_INTENT_CONSTRAINT_FAILED` 和 `integrity: core_checked_optional_constraints_failed`；总体覆盖仍为不完整，退出码为 2，绝不将整个数据库的完整性报告为正常。

<a id="read-boundary-and-limits"></a>
## 读取边界与上限

打开来源目录的各级组件时不跟随符号链接。文件读取使用固定目录描述符、普通文件检查、`O_NOFOLLOW` 和 `O_NONBLOCK`；拒绝硬链接和特殊文件。只有规范文档 UUID 可用于构造预期原件文件名。用户文件名和持久化路径字符串绝不用作文件系统操作目标。

SQLite 从不连接来源路径。独立数据库字节会复制到以 0600 模式新建的私有文件中。SQLite 只用 `mode=rw` 打开已存在的私有副本（该模式不会创建缺失数据库），随后立即启用 `query_only`、禁用 trusted schema 和扩展加载，并在检查 schema 或记录之前安装严格的诊断 authorizer。DML、DDL、ATTACH 和危险配置变更均被拒绝；FTS5 读取器内部的 `data_version` 读取被允许。原 PDF 仅流式读取以核对哈希/大小，不解析，也不复制到临时空间。

这种私有副本连接模式对已测试的 SQLite 3.45.1 很重要：其 schema 加载器会省略只读 Btree 的 CHECK 表达式，因此 immutable 或 `mode=ro` 连接可能在未计算这些 CHECK 的情况下返回完整性正常。固定版本的 [SQLite 3.45.1 schema 加载器源码](https://raw.githubusercontent.com/sqlite/sqlite/version-3.45.1/src/build.c)在 `sqlite3AddCheckConstraint` 中体现了此条件。这是对早期只读副本实现的修正，不是对所有 SQLite 版本的断言。较早日期的测试回执仍是历史证据，不能证明 CHECK 覆盖。来源只读边界不变。

在任何临时文件探测或创建之前，先校验临时空间的父目录。创建、SQLite 访问和清理都通过 `/proc/self/fd` 下固定的父目录描述符进行，因此父目录路径被替换也不能将操作重定向到输入。普通路径重叠和同目录别名会被拒绝。请使用普通、隔离的本地目录；特殊 bind-mount 别名拓扑和恶意挂载操作不在认证或支持范围内。

工具承诺不主动改写来源内容或来源目录项。普通读取可能更新文件系统访问时间。私有临时空间含有复制的数据库内容，也可能产生 SQLite 辅助文件，不承诺私有副本字节不变。正常退出会删除临时空间，但不是安全擦除；进程突然终止可能留下私有临时文件。工具不会清理来源、修改其权限、创建锁或执行 checkpoint。

返回观察结果前，会复查来源身份、元数据和目录项。这些检查只能发现已观察到的变化，不能证明排除了所有可能的写入者。来源静止由调用方声明，不能由服务锁认证：有些队列写入发生在该锁之外，配置的轨迹归档也可能有独立写入者。

默认预算：每个数据库 256 MiB、每张被检查表 100,000 行、每个被检查目录 10,000 项、参与哈希的原文件合计 1 GiB、每个 JSON 字段 256 KiB、JSON 嵌套 64 层、解码后 JSON 节点 100,000 个，以及每个数据库 500 万条 SQLite 虚拟机指令。JSON 在递归解码前就受限；重复键和非有限常量会被拒绝。SQLite 工作另有进度预算。Python API 可为测试降低这些上限，不能提高；CLI 也不能绕过。触及预算意味着覆盖不完整，而不是输出被截断的正常清单。

完整 PDF 解析、检索质量、FTS 内容等价性、向量、可信的最新墓碑台账、来源备份创建、活动数据库访问和跨资源恢复协调，均不在范围内。

<a id="isolated-verification"></a>
## 隔离验证

`tests/test_recovery_audit.py` 和 `tests/test_upload_intent_audit.py` 构造合成应用夹具，通过 backup API 复制独立 SQLite 文件，并只把这些副本传给检查器。测试禁止来源写入尝试和来源 SQLite 连接，检查文件系统指纹，运行受 guard 保护的真实 CLI 子进程，并覆盖文件不匹配、数据格式错误、不安全路径、资源上限和来源变化。

上传回执矩阵覆盖旧快照缺少该表、投递与失败状态、来源/revision/任务冲突、删除后清除、仅可选组件和混合完整性失败、真实的 100 条错误截断结果，以及异常/进度中断后的 CHECK 配置恢复。真实私有连接验证了 CHECK 违规可以被检测，同时 SQL 写入仍被拒绝；来源指纹和来源写入 guard 仍受检查。截断测试不依赖 SQLite 未规定的错误枚举顺序，也不声称混合错误一定被隐藏。无需真实用户数据或网络。

使用项目实际的离线 guard 运行这两个模块：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python - <<'PY'
import unittest
from unittest.mock import patch
from tests import run_offline

loader = unittest.defaultTestLoader
with patch.object(loader, 'discover', side_effect=lambda *args, **kwargs:
                  unittest.TestSuite(loader.loadTestsFromName(name) for name in
                    ('tests.test_recovery_audit', 'tests.test_upload_intent_audit'))):
    raise SystemExit(run_offline.main())
PY
```

若测试的是没有自带环境的暂存副本，使用已有解释器路径。当前运行应以退出状态、测试失败/错误/跳过项和 `OFFLINE_NETWORK_ATTEMPTS` 判断，不能沿用历史通过数。
