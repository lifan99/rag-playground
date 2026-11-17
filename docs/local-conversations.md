# 本地连续对话与框架 Agent

在问答页选择生成回答后，可以继续追问。输入区在页面底部；上方逐条显示用户问题、回答、各自的引用和可展开工具过程。左侧选择已有对话；“新对话”开始独立上下文，“删除对话”清除该对话。

原文证据检索仍独立提交，不自动进入生成历史。更换文档范围或回答方式会新建对话。

首次使用前，页面会说明：生成对话保存在本机，追问会发送有界历史。请只使用允许发给所配置模型的资料。

管理页中的 Key 仍只在服务进程的短期会话内；刷新不丢配置，服务重启会清除配置，需要本机重新填写。恢复对话不会配置模型、发探针、自动重试或继续上次未完成的调用。

## 执行与历史的边界

展示历史最多 40 轮，每个浏览器最多 50 个对话。

模型只收到最近最多 4 对成功且来源有效的用户/助手消息（包括合法澄清问题及其补充回答），总计最多 6000 UTF-8 字节；按完整消息对裁剪，不截断 tool exchange。历史答案去掉旧引用编号，只作追问背景，不作当前证据。

检索将最近最多 2 条已成功用户问题与当前问句组合，帮助理解“那怎样确认成功？”等省略主语的追问，不额外调用模型改写。失败和失效轮次不进入模型历史。

每轮都会重新检索、重新建立引用池；输出校验只接受本轮实际发送给模型的证据。旧答案不会被拼成文档证据。模型调用的总输入预算包含历史、工具 schema、参数、tool_calls 和工具结果；装不下时明确失败，不静默丢引用或加一次模型调用。

固定 RAG 保留默认基线：无 `conversation_id` 的 `/ask` 仍是独立问题；有 ID 时，各回答策略都读取这个对话的已提交历史。调用次数和停止规则见[固定 RAG 补查](fixed-retry.md)和[只读工具与 Agent](read-only-agent.md)。

Agent 可在一个模型轮提出多个独立工具调用：整批先校验参数、范围与剩余预算，再由框架串行执行；遇失败、取消或超时便停止后续读取。批量调用不增加总预算，最后模型轮不执行工具。工具只搜索当前范围、读取该批开始前已发现文档的有界原文页，不写入、不访问任意 URL 或路径。历史不能扩大范围。

`langchain.agents.create_agent`（底层 LangGraph）实际负责模型→工具→模型路由。`BoundedChatModel` 是薄接口适配器，继续使用项目已有 `ModelClient` 的协议、代理、响应上限、完整输入预算和取消逻辑。没有外围手写 Agent for 循环，也没有 SDK 的隐式重试、fallback 或额外收费的摘要器。官方 `ModelCallLimitMiddleware` 保持 `error`；`ToolCallLimitMiddleware` 使用 `continue`，为超额工具返回原调用 ID 对应的预算拒绝，并允许预算内工具执行。每轮告知可信剩余预算，随后仅在原模型上限内收束，真实执行仍不超过原工具上限。

## 已提交会话持久化

独立的 `data/conversations.sqlite3` 使用官方 `AsyncSqliteSaver` 和公开 checkpoint API。每个对话只保留一个可替换的已提交快照，保存用户问题、校验后重建的回答/引用、安全工具动作或固定错误码。图执行状态仅在内存，不保存原始未校验模型正文、reasoning、凭据、客户端、取消事件或待执行任务。

因此这里是**已提交会话恢复**，不是执行断点续跑。

浏览器使用独立 HttpOnly / SameSite cookie 绑定自己的对话，与会过期的模型会话分开。同一对话在读取清理、提交、删除期间互斥；不同对话不共享消息。该服务仍是本机单用户演示，不是多用户账户权限系统。清除浏览器 cookie 后旧对话不会自动关联到新浏览器。

失败只保存安全终态，不把半套工具消息带到下一轮。进程中断可能使最后一轮没有提交；恢复时不自动重发。若模型已返回但本地提交失败，费用可能已发生；页面不自动重试，应先检查已保存记录。取消停止本机等待，上游仍可能计费。

文档删除复用既有独占门禁，在完成删除前清除受影响轮次的问题、回答与引用，保留失效提示。读取和启动时还校验实际 `revision_id`、整页摘要和引用原句；来源变更的轮次同样失效，不再送回模型。对话删除清除该 thread 的 checkpoint / pending writes。不会承诺擦除外部导出、文件系统历史或旧备份。

既有知识库快照工具没有自动纳入会话库。需要迁移聊天历史时，应先停服，单独保留 `data/conversations.sqlite3`；不能把旧知识库快照视作完整聊天恢复点。

## 接口与依赖

- `GET /conversations`：当前浏览器的对话列表，首次建立本机 cookie。
- `POST /conversations`：固定 `document_ids` / `retrieval_mode` / `generation_strategy` 创建对话。
- `GET /conversations/{id}`：读取已提交记录并校验来源。
- `DELETE /conversations/{id}`，JSON `{}`：删除空闲对话。
- `POST /ask` 的可选 `conversation_id`：在对应范围和模式内提交下一轮。

完整页面运行依赖统一在 `requirements-mvp.txt`；`requirements-agent.txt` 保留为引用它的兼容入口。本次固定 `langchain==1.4.2`、`langgraph==1.2.20`、`langgraph-checkpoint-sqlite==3.1.3`，保留已有 `langchain-core==1.7.1`；其余解析出的版本也已钉定。

SQLite 向量包只是官方 saver 的传递依赖，本功能不启用新的向量库或改变文档处理。

本节框架迁移交付当时只做合成资料、模拟模型与本机浏览器验证；此前 DeepSeek 工具结果属于迁移前实现。后续有限公开问答实验及其实现/样本边界统一见[当前状态](current-status.md)，不把不同版本的结果混为一次验收。

官方参考：[create_agent](https://docs.langchain.com/oss/python/langchain/agents)、[短期记忆](https://docs.langchain.com/oss/python/langchain/short-term-memory)、[SQLite saver](https://reference.langchain.com/python/langgraph.checkpoint.sqlite)、[调用限额 middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in)。
