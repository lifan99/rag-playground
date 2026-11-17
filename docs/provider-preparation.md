# Qwen、Kimi、DeepSeek 接入准备

本页记录 **2026-11-11 的接入准备快照**，用于查阅预设来源和离线验证方法，不是实时模型或价格指南。后续验证进展见[当前状态](current-status.md)。

当次工作只准备配置入口、有限参数映射和离线合成评测，不创建账号、不充值、不调用真实供应商、不上传私有文档，也不安装依赖。配置保存成功或离线测试通过，不代表真实 API 兼容、端到端检索通过或回答质量达标。此前的检索诊断、历史报告和成绩保持原有口径。

## 配置与界面

以下配置按 **2026-11-11** 官方资料核对，三个命名供应商均复用项目的 `openai` 协议：

| `provider_id` | 建议模型 ID | API base URL | 必须显式配置的专属字段 |
| --- | --- | --- | --- |
| `qwen` | `qwen3.7-plus-2026-05-26` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `enable_thinking: false` |
| `kimi` | `kimi-k3.1-pro` | `https://api.moonshot.cn/v1` | `reasoning_effort: "low"` |
| `deepseek` | `deepseek-flash` | `https://api.deepseek.com` | `thinking: "disabled"` |

Qwen 使用带日期的模型 ID；Kimi 未提供已核实的日期固定快照；DeepSeek 的 `deepseek-flash` 在该快照中指向 DeepSeek-V4.1-Flash-1017，仍是可能更新的别名。后续验收须记录实际模型、日期和参数，不能把别名当成永久固定权重。[Qwen 模型说明](https://help.aliyun.com/zh/model-studio/qwen3-7-plus)、[Kimi 模型列表](https://platform.kimi.com/docs/models)、[DeepSeek 模型与定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

选择预设只填本地表单；模型和地址可编辑，不自动保存或验证。加载已保存配置时保留原值，不悄悄替换为预设。切换供应商或编辑地址会清空表单 Key；摘要不返回 Key。

缺少可用 Key 不能真实调用；以后如获授权，只在本机输入，不在聊天中发送。连接验证本身可能计费，需要明确确认，当次准备没有执行。

命名供应商缺少专属字段、传 `null`、类型错误或混入其他供应商的字段时拒绝保存；不靠省略字段获得隐式思考默认值。`qwen.enable_thinking` 是严格布尔值；`kimi.reasoning_effort` 允许 `low/high/max`；`deepseek.thinking` 允许 `enabled/disabled`。通用 OpenAI 配置与 Ollama 保留原行为，不附加这三个字段。

三个预设的项目上下文预算为 **32768 tokens**，输出上限 **8192 tokens**；既有生成总时限 **60 秒**、HTTP 超时 **45 秒**不变。这是应用限制，不是供应商宣称的最大上下文。

Kimi 始终思考，`low` 仅降低强度；适配使用 `max_completion_tokens`，预算包括思考与最终答案。Qwen、DeepSeek 使用 `max_tokens`。Kimi 的 `temperature` 固定为 1.0，应省略，不能照搬通用配置的 0 或 0.2。[Kimi 参数约束](https://platform.kimi.com/docs/api/models-overview)、[Chat Completions](https://platform.kimi.com/docs/api/chat)

## 离线统一 fixture

在项目根目录使用现有解释器，输出必须是不存在的新目录：

```bash
.venv/bin/python -m evaluation.provider_preflight \
  --offline-demo --out /tmp/rag-provider-preflight-RUN_ID
```

`--offline-demo` 必填；可用 `--max-attempts 27` 设置尝试上限，范围为 1–39，默认 27。固定计划只有 27 次，提高到 39 不会增加场景；低于 27 时报告 `bounded_incomplete` 并以退出码 1 结束，不能记为通过。命令没有真实调用模式，也不接受供应商账号、Key 或真实资料路径。

三个供应商各用同一组 9 个合成场景：有依据回答、澄清、证据不足、用量未知、无效 JSON、无效引用、输出截断、超时和传输失败。它复用 `ModelClient` 与回答生成/引用校验路径，但提供固定证据和受控传输，不执行检索。模拟耗时与响应不能证明真实延迟、参数接受情况或模型质量；这也不是官方任务评分或人工验收。

### 怎样判断运行结果

输出包括 `manifest.json`、`attempts.jsonl` 和 `summary.json`，报告版本为 `provider-preflight/1`。尝试台账分别记录开始、终态、结果/校验/错误和可获得的用量；只保留开始事件的记录不等于成功，不自动补发。汇总区分计划、已尝试、已完成、符合预期、非预期和未运行数量。

只有全部 27 个场景符合各自预期才退出 0，其中包含预期失败场景，不代表 27 次成功问答；非预期结果退出 1，已有输出目录拒绝运行并退出 2。

调用记录的 `execution_kind` 为 `mock_or_custom_transport`，`latency_ms` 只代表模拟耗时。费用保持 `null/unknown`，没有真实消费，也没有按人民币自动阻断的硬预算。

供应商提供的缓存和推理用量可单独观察；缺失字段保持未知，不补成零。思考输出属于总输出的一部分，不能重复计费；不把原始 `reasoning_content` 写入报告。截断等失败仍可有已发生的 token 用量，不能按“没有有效答案”推断为免费。

## 后续真实调用的预算边界

截至这份准备快照，尚未授权真实调用。下列计划和预算不是后续调用许可。

拟议规模是每家 **12 题加 1 个公共探针**，共最多 **39 次尝试**；这与默认 **27 次离线合成尝试**不是同一批任务。若以后授权，须先核对账号区域、模型权限和实际参数兼容，再由本机输入 Key；不得把私有文档直接当作试调用材料。

按每次全部输入不超过 **6000 tokens**、总输出不超过 **8192 tokens**，不计缓存收益、赠送额度或时段优惠，采用以下人民币费率估算：

| 模型 | 输入 / 百万 tokens | 输出 / 百万 tokens | 每家 13 次估算 |
| --- | ---: | ---: | ---: |
| Qwen 指定版本 | ¥2 | ¥8 | ¥1.007968 |
| Kimi K3.1 Pro 标准版 | ¥13 | ¥68 | ¥8.255728 |
| DeepSeek Flash，峰时口径 | ¥2 | ¥8 | ¥1.007968 |

合计约 **¥10.27**：`13 × [(6000×2 + 8192×8) × 2 + 6000×13 + 8192×68] / 1000000`。这是有条件的模型 token 估算，不是实际消费、充值金额或硬费用上限；额外请求、价格变化、工具与适用税费需另计。**该快照中的拟议 ¥20 预算未获授权**，不能据此开始调用。[Qwen 定价](https://help.aliyun.com/zh/model-studio/model-pricing)、[Kimi 价格表](https://www.kimi.com/resources/kimi-k3-1-pro-pricing)、[DeepSeek 定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

Kimi 默认 5 分钟缓存写入价与普通输入同为 ¥13/百万 tokens；普通输入、缓存写入、缓存命中互斥，不能把写入费再次加在同一 token 的输入费上。上述估算不使用 1 小时缓存，也不假定任何命中。中国站与全球站的账号、余额、Key 和价目独立，不能把 `api.moonshot.ai` 的美元价格混入人民币预算。[缓存计费](https://platform.kimi.com/docs/guide/context-caching)、[区域与账号说明](https://platform.kimi.com/docs/guide/troubleshooting)

真实调用遇到超时或断线，服务端仍可能完成并计费；应按实际尝试次数核算，不能只数成功答案。JSON 格式通过也不证明引用与答案真实正确。后续真实供应商兼容、端到端 RAG 和人工质量验收须分别记录结果，不能由这份快照中的模拟结果替代。
