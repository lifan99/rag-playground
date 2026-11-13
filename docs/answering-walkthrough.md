# 顺着 answering.py 读一次问答

本文按 2026-11-13 代码说明默认固定 RAG 的 [answering.py](../rag_app/answering.py) 阅读路径；HTTP 入口在 [api.py](../rag_app/api.py)。主入口现有策略分支：只有 `generation_strategy='fixed'` 进入 `_generate_answer`，Tools/Agent 则进入 `tool_loop.generate_with_tools`。工具执行见[只读 Agent](read-only-agent.md)，历史与持久化见[连续对话](local-conversations.md)。下文 v13 验证数字保持为原时点记录。

## 先读主流程，再看细节

| 阅读位置 | 负责什么 | 不在这里处理什么 |
| --- | --- | --- |
| `answer_question` | 检索、无证据早返回、占用会话、生成、释放、记录最终结果 | HTTP 参数校验、供应商协议 |
| `retrieve_evidence` | `/search` 只返回检索证据 | 模型会话和回答生成 |
| `_generate_answer` | 证据预算 → 模型调用 → JSON 和引用校验 → 回答与耗时 | 会话占用/释放 |
| `_retrieve_before_deadline` | `/ask` 有截止时间的线程等待、迟到结果隔离、线程门禁释放 | 取消底层线程计算 |

`answer_question` 从上到下分为四段。第一遍阅读时，把两个私有辅助函数先当成有明确输入输出的一步，不必立即跳进去。

1. **先找证据。** 总时限从检索前开始。没有证据就返回检索结果，不要求配置模型，也不发送请求。
2. **有证据才占用模型会话。** 先检查生成总开关，再由 `sessions.acquire` 原子比较配置版本并取得固定配置和取消信号。
3. **完成生成和校验。** 默认 fixed 分支的 `_generate_answer` 使用这份配置。`ServiceError` 只在这里补充失败 trace，然后继续抛出；`finally` 负责释放本次会话占用。
4. **记录正常返回。** 只有生成步骤正常返回，才记录业务响应和评测标志。“正常返回”也可能是需要澄清或证据不足，不等于模型一定回答了问题。

当前连续追问会把最近最多两条已成功用户问题与当前问题组合用于检索；固定生成分支再将有界历史经 `convert_to_openai_messages` 纳入完整输入预算。历史不是本轮证据，输出只接受本轮发送的引用。Tools/Agent 的框架循环不由下面的一次 `ModelClient.call` 片段概括。

## 读懂最容易混淆的几行

以下是文件中实际代码：

```python
call_deadline = min(deadline, started + config.timeout_seconds)
operation = model_client.call(messages, "json", config, call_deadline, attempt=generation_trace)
# operation 此时只是 coroutine；cancellable_call 会先检查取消/断连，再调度发送。
call_result = await cancellable_call(operation, cancel_event, is_disconnected)
generation_trace.update(call_result.metadata)
```

- 第一行取两个绝对截止时间中较早的那个。检索已经消耗的时间不能被重新赠送给模型。
- 第二行调用 `async def` 得到尚未执行的协程对象，并没有立即发送请求。`attempt=generation_trace` 让真正发送的那一层记录是否尝试过调用。
- 第四行先检查是否已经取消/断连，再等待调用；返回的 `call_result` 同时包含文本和调用元数据。
- 最后一行把实际调用信息写入诊断记录。调用失败时也必须保留“已经尝试”，不能误记成“未调用”。这项责任在 `ModelClient` 的发送边界。

随后 `json.loads` 把模型文本转成 Python 数据；`grounded_response` 再验证结构和引用。**能解析成 JSON，不代表内容有效。** 引用编号只能指向实际送入模型的证据，页码和原文从本地证据构造。

## 两个清理动作为什么不能合并

**模型会话占用**由 `answer_question` 的 `finally` 释放。预算失败、调用失败和取消都会经过这里；版本检查由会话对象负责，旧请求不能释放后来替换的配置。

**读取线程的门禁**由线程函数 `read_snapshot` 的 `finally` 释放。HTTP 等待超时不意味着线程已停止，因此不能在外层等待的 `finally` 提前释放。提交线程失败时，线程还没接管，才由提交方释放。

检索线程写独立的 `snapshot_trace`。只有按时完成，主流程才把它放回请求 trace；超时或取消后只记录迟到异常，不再发布迟到结果。这保护的是删除/重建与读取的一致性，不是为了零停机。

`retrieve_evidence` 保留 `/search` 原来的等待方式，不强行套用 `/ask` 的模型总时限；两种入口的契约不同。

## v13 整理与历史验证

把主入口放到前面；只抽出一个完整的生成与校验步骤，没有拆成通用流水线。展开嵌套调用和回调中的赋值表达式，变量名说明它是配置、取消信号、trace 还是调用结果。中文注释集中解释顺序、资源责任和数据来源。

以下为 v13 的历史验证结果，不代表 v16 或当前版本的复验结果。整理前 74 项相关测试通过；整理后加上两项生命周期边界共 76 项通过，0 失败、0 跳过、0 真实网络尝试。12 种合成 HTTP 场景前后响应、发送内容及所检查的 trace 一致；比较时排除了随机文档 ID、配置版本值和耗时测量，配置版本行为另有专门测试。

v13 当时新增的两项测试可在项目根目录运行：

```bash
.venv/bin/python -m unittest tests.test_answering_lifecycle -v
```

它们验证：外部取消后，线程实际结束前门禁仍占用，迟到 trace 不回写；线程提交失败时门禁释放，原异常向上传播。现有测试继续覆盖截止时间、调用前取消零发送、会话清除/版本、失败 attempted trace、三种检索模式和引用预算。v13 当时没有重跑全项目、浏览器或真实模型效果评测；该次整理没有改动这些界面或效果参数。

理解本文件需要的基础是：字典更新、`async/await`、`try/finally`、协程与线程的区别。最费理解的设计是“请求已结束，线程可能还在运行”；现在这部分集中在一个辅助函数中，第一遍读主流程可以先跳过。
