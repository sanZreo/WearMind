# Phase 7 模型服务抽象（最小闭环）

状态：实现完成，未提交。本轮不提供公开的模型代理端点，也未接前端。

## 接口

```python
from app.llm import get_llm_client, TextRequest

client = get_llm_client()
result = client.generate_text(TextRequest(prompt="..."))
result.text          # 文本
result.info.fake     # 是否 Fake
result.attempts      # 实际尝试次数
result.usage         # TokenUsage 或 None
```

| 能力 | 方法 | 前置检查 |
|---|---|---|
| 文本 | `generate_text(request) -> TextResult` | `Capability.text` |
| 结构化 | `generate_structured(request, schema) -> StructuredResult[T]` | `Capability.structured_output`；JSON 经 `json.loads` + Pydantic 校验 |

- `Capability`：`text` / `structured_output` / `tool_calling` / `vision`。**只实现前两个**，从 `ModelInfo.capabilities` 判定，不看模型名。
- 适配器：`FakeProvider`（确定性，`fake=True`）、`OpenAiCompatibleProvider`（唯一真实适配器）、`UnconfiguredProvider`（未配置占位）。
- 无公开 HTTP 端点；不接受客户端传入的地址、密钥或模型配置。

## 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_PROVIDER` | `fake` | `fake` / `online` / `ollama`（后者本阶段未实现） |
| `ONLINE_MODEL_BASE_URL` | 空 | OpenAI 兼容根地址；三项齐全才算已配置 |
| `ONLINE_MODEL_NAME` / `ONLINE_MODEL_API_KEY` | 空 | 只从服务端环境读取 |
| `LLM_CONNECT_TIMEOUT_S` / `LLM_READ_TIMEOUT_S` / `LLM_TOTAL_TIMEOUT_S` | 3 / 20 / 30 | 总耗时是**所有重试共享**的预算；见下文「总截止时间」 |
| `LLM_MAX_RETRIES` | 1 | 0 = 不重试 |
| `LLM_MAX_CONCURRENCY` | 2 | 进程内并发闸门 |
| `LLM_MAX_INPUT_CHARS` / `LLM_MAX_OUTPUT_TOKENS` | 8000 / 512 | 输入超限在发请求前拒绝；输出取两者较小值 |
| `LLM_MAX_RESPONSE_BYTES` | 256 KiB | 读取过程中生效，不把超大 body 读进内存 |
| `LLM_CALLS_PER_MINUTE` | 30 | 进程内粗粒度预算（多进程不共享） |

未配置时：`online` → `LlmNotConfigured`；`ollama` → `LlmNotConfigured`（明确"未实现"）。**不会**用 Fake 顶替。

## 错误分类

| 异常 | 类别 | 可重试 |
|---|---|---|
| `LlmNotConfigured` | `not_configured` | 否 |
| `LlmUnsupportedCapability` | `unsupported_capability` | 否 |
| `LlmInputTooLong` | `input_too_long` | 否 |
| `LlmTimeout` | `timeout` | **否**（时间已花掉，重试会放大预算） |
| `LlmRateLimited` | `rate_limited` | 是（尊重 `Retry-After`，上限 1s） |
| `LlmUnavailable` | `unavailable` | 是（5xx / 连接失败） |
| `LlmRejected` | `unavailable` | 否（4xx，除 401/403/429） |
| `LlmAuthError` | `auth_failed` | 否 |
| `LlmInvalidOutput` | `invalid_output` | 否 |
| `LlmBudgetExceeded` | `budget_exceeded` | 否 |

重试前先比较退避时间与剩余预算；不够就立刻抛真实错误。日志只记 provider / model / fake / 结果 / 类别 / 尝试次数 / 延迟 / token 用量。

## 总截止时间（2026-10-30 修正）

**connect / read 超时不是整次调用的 deadline。** `httpx` 的 `read` 超时按**单次读取**
计：服务器只要在超时前吐出哪怕一个字节，计时器就重置。于是一个"每 0.9×read 秒吐
1 字节"的慢滴响应可以无限期拖住一次调用，而每一次读取都不算超时 —— 预算形同虚设。

现在的做法（三处，缺一不可）：

1. **发请求前**看预算，已耗尽就不再建立连接（不花一次注定失败的往返）；
2. **读取循环里按块检查** `budget.exhausted()`，超了立刻抛 `LlmTimeout`。异常在
   `with client.stream(...)` 内部抛出 → 响应被关闭 → 连接释放 → client 的
   `finally` 释放并发槽位。**不是**"线程超时返回、后台继续读"；
3. **拿到结果后再复核一次**：provider 自己没守住（例如单次阻塞读取跨过 deadline），
   client 仍把这次调用判为超时。

实际保证（不夸大）：

| 情形 | 保证 |
|---|---|
| 分块响应（慢滴 / 流式网关） | 在块边界截止，误差是一次调度延迟 |
| 单次阻塞读取（服务器完全不出数据） | `read` 超时兜底，最多比 deadline 晚 `min(read_s, 起始剩余预算)` |
| 重试 | 共享同一个 deadline，退避超过剩余预算就立刻抛错 |

单次调用还可以**收紧**预算（`generate_*` 的 `total_timeout_s`），但**不能放大**：
实际生效的是 `min(传入值, LLM_TOTAL_TIMEOUT_S)`。推荐接口的在线增强正是靠这一点
把预算压到 8 秒（见 `phase8-recommendation.md`）。

测试：`test_llm_openai_compat.py::test_slow_drip_stream_is_cut_off_at_the_total_deadline`
（200 块 × 20ms，`read_s=2.0` 而总预算 0.4s，必须在 1.5s 内中止且响应流被关闭）、
`test_drip_stream_that_finishes_in_time_is_accepted`（反向对照：同样分块、按时读完要成功）、
`test_llm_client.py::test_concurrency_slot_is_released_after_a_timeout`（超时后槽位必须还回去）。

## 隐私与降级

- 不发送任何用户数据；本轮没有调用方，也没有自动发送衣物图片、偏好或历史。
- 不把模型输出写入显式偏好、不持久化推断记忆（Phase 6 的 `source` 字段仍只写 `user_explicit`）。
- 不可用时由业务层决定提示或规则替代；本层只抛类型化异常。
- 响应体视为不可信数据：只做 JSON 解析与 Schema 校验，不 `eval`、不执行任何生成代码、不触发文件/数据库/工具操作。

## 测试

- `tests/test_llm_client.py`（31）：确定性、结构化校验、非法 JSON/Schema、输入与输出上限、未配置、能力声明、重试上限、认证不重试、超时不重试、429 退避、预算、并发上限与排队超时、日志不含提示词。
- `tests/test_llm_openai_compat.py`（25）：MockTransport，覆盖正常解析、请求体、401/403/429/5xx/4xx、非 JSON、缺字段、响应体上限、URL 校验（协议 / userinfo / 缺主机）、Key 不出现在异常消息。
- 变异实验 3/3 KILLED（能力检查、retryable、响应体上限），文件逐字节还原。
- 全量回归见交付说明。

## 剩余风险

1. **`llm_calls_per_minute` 与并发闸门都是进程内的**，多 worker / 多实例不共享；也没有跨进程的成本配额。
2. **没有真实联网验证**：`OpenAiCompatibleProvider` 只在 `MockTransport` 下测过，真实端点、真实网关的分块行为未验证（按要求未调用付费服务）。慢滴场景是用 MockTransport 的生成器模拟的。
3. **结构化输出靠"解析 + 校验"而非供应商强制 JSON Schema**，模型有时会输出解释性文字，此时得到 `LlmInvalidOutput` 而非自动重试修复。
4. **适配器只有 OpenAI 兼容一种**；`ollama` 配置位存在但未实现，任何调用都会失败（明确的失败，不是静默降级）。
5. **异常链日志脱敏仍未实施**（Phase 3 遗留），保持为上线前风险。
6. **`docs/planning/WearMind-Project-Roadmap.md` 中 Phase 7 的"成本/速率限制说明"只覆盖进程内维度**，真正的成本核算需要账单侧数据，本轮没有。
