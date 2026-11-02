# 独立审核报告索引

本目录存放**独立审核 Agent** 对 WearMind 各轮次产出的审核报告。

## 与传统验收报告的区别

| 类型 | 位置 | 作者 | 用途 |
|---|---|---|---|
| 验收报告 | `docs/reports/*.md` | **WorkBuddy**（执行方）| 声明"我做了什么、测试结果如何" |
| **审核报告** | `docs/reports/audit/` | **审核 Agent**（独立方）| 独立复核：结论 + 问题分级 + 证据 |

审核报告的立场是**质疑**：不因执行方自称通过而采信，必须自行实测。

## 报告索引

| 轮次 | 日期 | 审核对象 | 结论 | 报告 |
|---|---|---|---|---|
| ROUND 1–5 汇总 | 2026-10-26（补录） | `c52efed` → `de86e7f` | Approve with changes | [2026-10-26-round-1-to-5-summary.md](2026-10-26-round-1-to-5-summary.md) |
| ROUND 8 / T2 | 2026-10-26 | `95c4edf` | Approve with changes | [2026-10-26-round-8-t2-models-and-migration.md](2026-10-26-round-8-t2-models-and-migration.md) |

> ROUND 6 / 7 未产出独立报告：ROUND 6 未触发审核；ROUND 7 因状态不一致被 Block。

## 格式规范

文件名：`YYYY-MM-DD-round-N-<slug>.md`

必含章节：

1. **审核元信息** —— 时间、HEAD、审核对象 SHA、上一轮状态
2. **结论摘要** —— 一句话结论 + 严重度计数
3. **通过项** —— 逐条带实测证据
4. **问题清单** —— Blocker / High / Medium / Low，每条含现象、证据（文件:行号）、影响、最小修复
5. **实测命令清单** —— 实际命令与结果；不可复现项显式标注
6. **审核方自身的错误更正**（如有）
7. **进度与下一轮**
8. **审核边界声明**

## 硬性纪律

- 不采信执行方自述，必须自己实跑测试
- 无法验证的项显式标注「未验证」，不用推测填充
- 绝不回显任何 `.env` / 密码 / 令牌 / 密钥的真实值，只报路径与类别
- 审核 Agent **从不修改项目文件**；审核结论同时写入 `.workbuddy/handoff/review.md` 供执行方读取

## 工作流

```
WorkBuddy 完成一轮 → 写 .workbuddy/handoff/state.txt
        ↓
审核 Agent 只读取证 → 产出本目录下的报告
        ↓
同时更新 .workbuddy/handoff/review.md（结论 + 下一轮提示词）
        ↓
WorkBuddy 读取 review.md → 开始下一轮
```
