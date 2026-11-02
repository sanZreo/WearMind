# Phase 10 · 受控穿搭工作流

一个**确定性**的六步流水线，把已有的规则推荐与可选的模型增强串起来，并把每一步
的状态、耗时与终态如实交付给前端与日志。没有 planner、没有多轮循环、没有让模型
决定下一步调什么 —— 那些只有在"步骤由模型决定"时才有价值，而这里步骤是固定的。

## 1. 状态图

```
POST /api/v1/recommendations   （身份 + Origin + CSRF + 每用户 20 次/分钟，全在 HTTP 层）

        │  live_runs.start(user, execution_id)   ← 同一用户的上一次运行会在此被取消
        ▼
┌──────────────────┐  未通过边界复核
│ validate_input   │──────────────▶ failed(input_invalid)
└────────┬─────────┘
         ▼   tool: wardrobe.read   {limit}
┌──────────────────┐
│ read_wardrobe    │
└────────┬─────────┘
         ▼   tool: preferences.read  {}
┌──────────────────┐
│ read_preferences │
└────────┬─────────┘
         ▼
┌──────────────────┐  衣柜空/缺类别 ──▶ completed（空态，message 说明缺什么）
│ build_candidates │
└────────┬─────────┘
         ▼
┌──────────────────┐  未请求 ────────▶ skipped(not_requested)
│  model_enhance   │  未配置/隐私/Fake ─▶ skipped(<reason>)  → completed_degraded
└────────┬─────────┘  调用失败 ───────▶ degraded(timeout…)   → completed_degraded
         ▼  成功
┌──────────────────┐  幻觉编号/越权衣物 ─▶ degraded(invalid_output) → completed_degraded
│ validate_output  │
└────────┬─────────┘
         ▼
    completed / completed_degraded
```

**旁路终态**（任何一步之前都会检查）：

| 触发 | 终态 | HTTP |
|---|---|---|
| 同一用户又发起一次生成 | `cancelled`（`reason=superseded`） | 409 `workflow_cancelled` |
| 超过 `WORKFLOW_DEADLINE_S` | `expired`（`reason=deadline`） | 504 `workflow_timeout` |
| 步数超过 `MAX_STEPS`（8） | `failed`（`reason=step_limit`） | 500 `workflow_failed` |
| 未预期异常 | `failed`（`reason=internal_error`） | 500 `workflow_failed` |

取消 / 超时 / 失败**一律不返回候选**：半份结果比没有结果更危险。

## 2. 输入输出 Schema

请求（未变，`extra="forbid"`）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `worn_on` | `date?` | 省略 = 服务端今天 |
| `occasion` | enum | 场合 |
| `note` | `str?` ≤200 | 作为**数据**传给模型，不是指令 |
| `variant` | `int` 0–20 | 「换一批」的轮换位 |
| `use_model` | `bool` = false | 是否允许把本次候选发给已配置的在线模型 |

响应新增 `execution`（其余字段与 Phase 8 一致）：

```json
{
  "execution": {
    "id": "9f3c1a77b0d24e51",
    "outcome": "completed_degraded",
    "duration_ms": 42,
    "reason": "not_configured",
    "steps": [
      {"name": "validate_input",  "status": "succeeded", "latency_ms": 0},
      {"name": "read_wardrobe",   "status": "succeeded", "latency_ms": 3},
      {"name": "read_preferences","status": "succeeded", "latency_ms": 1},
      {"name": "build_candidates","status": "succeeded", "latency_ms": 4},
      {"name": "model_enhance",   "status": "skipped",   "latency_ms": 0},
      {"name": "validate_output", "status": "skipped",   "latency_ms": 0}
    ]
  }
}
```

- `outcome ∈ {completed, completed_degraded, failed, cancelled, expired}`
- `status ∈ {succeeded, skipped, degraded, aborted, failed}`
- `latency_ms` 是**相邻步骤事件的时间差**（实测），不是估算；
- **不下发** `detail`（`candidates=3`、`fallback=timeout` 这类机器标记只进日志）：
  界面需要的"为什么降级"由外层 `fallback_reason` 回答。
- `id` 是 16 位十六进制随机串，只用于把响应与日志对上；**不是凭据**，没有端点能用它换数据。

## 3. 工具白名单

| 工具 | 参数（`extra="forbid"`, `strict=True`） | 权限 |
|---|---|---|
| `wardrobe.read` | `{limit: int 1–500}`（默认 60） | 只读 |
| `preferences.read` | `{}` | 只读 |

- 名字必须命中 `ToolName` 枚举，否则 `UnknownTool`；**没有** `getattr(module, name)`。
- 参数里**没有** `user_id`：仓储在构造时就绑定了 `UserContext`，传 `user_id` 只会
  让请求失败（`ToolParamsInvalid`，消息只报字段名，不回显值）。
- 参数里没有任何字符串能当 URL / SQL / 路径用；本轮模型**不调用工具**（模型只能对
  已算好的候选排序与写理由）。

## 4. 有界执行

| 维度 | 上限 | 说明 |
|---|---|---|
| 步数 | 8（`MAX_STEPS`） | 固定流水线 6 步，留 2 步余量；超了是代码错误 |
| 模型调用 | 1（结构上限） | 单一调用点；transport 级重试受 `LLM_MAX_RETRIES` 与同一预算约束 |
| 候选数 | 3（`MAX_CANDIDATES`） | 规则层已限 |
| 总耗时 | `WORKFLOW_DEADLINE_S`（默认 15s） | 步骤边界检查；模型调用取 `min(增强预算, 剩余)` |
| 并发 | 每用户 1 次在跑 | 新的取代旧的 |

**取消是协作式的**：只在步骤边界生效。已经在进行的模型调用不会被强行打断（Python
线程无法安全中断），但它的结果不会被采用 —— 因此"取消后不再调用模型"在取消发生在
模型调用之前时是**硬保证**（有用例：`test_a_cancelled_run_never_calls_the_model`）。

## 5. 日志

一次运行一条 INFO/WARNING：

```
workflow.finished execution=<id> outcome=<...> steps=6 ok=4 skipped=2 degraded=0
                  aborted=0 failed=0 duration_ms=42 reason=-
workflow.step     execution=<id> name=model_enhance status=skipped latency_ms=0 detail=not_configured
```

- 只写：执行 ID、步骤名、状态、耗时、错误类别、计数；
- **不写**：提示词、备注、衣物名称、偏好全文、模型输出正文、异常消息、堆栈；
- 失败一律映射成固定字符串（`internal_error` / `step_limit` / `input_invalid` /
  模型错误类别），所以不会新增"原始异常链"日志。这一条没有改变 Phase 3 遗留的
  **异常链脱敏缺口** —— 那仍然是上线前风险，本轮只保证**工作流边界不新增泄漏**。

## 6. 与业务层的关系

工作流**不复制**任何算法：

- 读取：`RecommendationService.load_wardrobe()` / `load_preferences()`（经工具层调用）；
- 排序与降级：`RecommendationService.rank()`（原 `recommend()` 的后半段，`recommend()`
  仍然存在且等于"读 + rank"）；
- 保存：仍由用户点按钮走 `POST /outfits`，工作流里没有任何写操作。

## 7. 测试

| 文件 | 覆盖 |
|---|---|
| `tests/test_workflow.py`（19） | 状态流转、降级终态、取消（进入前/步骤间）、超时、步数上限、失败分类、日志不泄漏、`LiveRuns` 取代语义 |
| `tests/test_recommendation_tools.py`（21） | 白名单、未知工具、`user_id` 被拒、参数边界与严格模式、错误不回显值 |
| `tests/test_recommendation_workflow.py`（10） | 六步顺序、模型成功/降级、取消后不调用模型、输入越界、空衣柜诚实空态 |
| `tests/test_recommendations_api.py`（+10） | 执行块结构、步骤不含内部字段、409/504/500 映射、注入无效、不写库 |

## 8. 已知限制

1. **取消不是硬中断**：模型调用一旦发出，本次调用的成本与延迟仍然发生（结果被丢弃）。
2. **`LiveRuns` 是进程内的**：多 worker 部署时同一用户可能同时跑两次（前端仍按请求
   序号丢弃旧结果，正确性不受影响，只是省不下那一次开销）。
3. **`execution` 不落库**：刷新页面就没了，没有跨请求的运行历史（本轮明确不做）。
4. **步骤名是契约**：前端有一张展示映射表，未知名字会原样显示（不隐藏、不编造），
   这样契约变更在界面上是可见的。
5. **模型仍然只做排序与解释**：工具调用能力没有实现，`use_model` 也不改变这一点。
