# Phase 3 收尾：D23 文档同步 + 证据补齐（T1 / T2 / T3 集中汇报）

日期：2026-10-29　基线：`main` @ `b82d6a1836e4600b1d9c5f1ceda0031216065ccf`（未变，未回退）

> **快照边界**：下表数字均为 **2026-10-29 当次执行**结果。其中 `test_auth_api.py -k "e1 or e2 or a4 or a5" → 6 passed` 的**选择口径已被 2026-10-30 改写**（A5 改为比较响应头的「名称 + 值」并保留重复头；A4 改走 `setup_logging()` 的生产格式化输出、覆盖两条失败路径 × 两种格式），同一 `-k` 选择现在应为 **9 项**。本报告保留当时的 6，不追改。

## 1. 完成内容

| 阶段 | 内容 |
|---|---|
| **T2（先做）** | 补齐 9 项证据：E1 ×2、E2 ×2、A4、A5、401 不续期 ×3。**只加测试，不改业务代码** |
| **T1** | 设计文档 6 处同步：§6.4 / §16.1 / §16.5 / §18.8 / §20 / §16.3 |
| **T3** | 整体同步：T4–T10 状态由"已实现、未提交"改为"已提交（`35a5100` / `2c32ef3` / `b82d6a1`）"；末尾「Phase 3 最终状态」重写（A 已提交 / B 已提交但验收未闭合 / C 工作区未提交 / D 待办）；新增第十二轮修订说明 |

**执行顺序说明**：任务书把 T1 放在 T2 前，但 T1 要写的数字（基线、证据是否已补）取决于 T2 的结果，因此先做 T2、再一次性写文档 —— 避免"文档先宣布已完成、测试后补"的自证循环。这一点在报告里显式记录。

## 2. 修改文件

| 文件 | 差异 | 性质 |
|---|---|---|
| `apps/api/tests/test_auth_api.py` | +161 | 新增 `test_e1_exactly_one_argon2_verification_per_attempt`（2 参数）、`test_e2_both_failure_paths_build_the_401_in_the_same_function`（2 参数）、`test_a5_failure_paths_expose_the_same_response_headers`、`test_a4_request_id_agrees_across_body_header_and_every_log_line` + `_RecordCollector` 夹具 |
| `apps/api/tests/test_auth_sessions.py` | +55 | 新增 `test_a_401_does_not_advance_last_seen_at`（3 参数：revoked / absolute_expired / idle_expired）+ `_last_seen()` |
| `docs/design/phase3-auth-design.md` | +126 / −55 行级 | §6.4 失败点表、§18.8 D23、§16.1 注册行、§16.5 基线、§16.3 401 行与结论、§15/§17/§20 状态、末尾状态章节 + 第十二轮修订说明 |

**未修改**：任何业务代码（`login()` 未动）、路由、模型、迁移、依赖、`.env`、`state.txt` 之外的手写文件。

### 三处新增断言的关键设计（为什么不是"绿了就行"）

1. **E1 必须 spy 到 `PasswordHasher.verify`**：`dummy_verify()` 直接调 `_hasher.verify(_DUMMY_PHC, ...)`，**不经过** `verify_password`。只 spy `verify_password`（既有两条用例的做法）会得到"不存在路径 0 次哈希"的假象。`argon2.PasswordHasher` 用 `__slots__`，无法 patch 实例属性，因此替换模块级 `_hasher` 为计数代理。
2. **A4 自己挂 handler**：`record.request_id` 由挂在 handler 上的 `RequestIdFilter` 写入；`caplog` 的 handler 没有该 filter，能否读到取决于 handler 执行顺序。测试显式挂一个带 filter 的采集器，并先做阳性对照（"本次请求必须产生日志"），否则"所有日志的 id 都等于它"在空集合上恒真。
3. **401 不续期必须先拨时间戳**：续期有 5 分钟节流。若 `last_seen_at` 是"现在"，"不续期"与"续期了但被节流"结果相同 → 断言恒真。前两种形态把时间戳拨到 30 分钟前，此时若代码走了续期分支，值一定前进。

## 3. 测试结果与执行范围

| 命令 | 结果 |
|---|---|
| `pytest apps/api/tests/test_register_transaction.py` | 6 passed（上一轮已有，本轮未改） |
| `pytest apps/api/tests/test_auth_api.py -k "e1 or e2 or a4 or a5"` | 6 passed |
| `pytest apps/api/tests/test_auth_sessions.py -k "401_does_not_advance"` | 3 passed |
| **`pytest`（全量）** | **535 passed**（526 + 9），56.48s，exit 0 |
| `ruff check` / `ruff format --check`（触及文件） | All checks passed / already formatted |
| `git diff --check` | exit 0 |

**变异实验（T2 五组，逐字节还原 + sha256 校验）：5/5 KILLED**

| 变异 | 结果 |
|---|---|
| M1 不存在路径不再做等时哈希 | KILLED（E1） |
| M2 不存在路径自己构造 401（形状不变、路径分叉） | KILLED（E2） |
| M3 响应体 `request_id` 不再取自中间件 | KILLED（A4） |
| M4 只在"账号不存在"路径多带一个响应头 | KILLED（A5） |
| M5 解析阶段偷偷写 `last_seen_at` | KILLED（401 ×3 全红） |

## 4. 未解决问题与风险（记录不阻塞）

1. **`login()` 未包异常边界**（`issue()` → `commit()` 裸奔）。与已修的 `register()` 同类，但任务书明确排除，属**独立事项**，需单独授权。
2. **`get_db_session` 的 `finally: close()` 兜底仍无直接测试**：`api_client` 的依赖覆盖（`lambda: db_session`）绕开了它。`test_register_transaction.py` 用独立连接绕开该夹具，但兜底路径本身依旧只有框架语义支持。
3. **提交结果未知不可能有"未落库"证据**：`test_a_lost_commit_ack_...` 只断言"不翻译成业务错误"，文档 §6.4 已写明该边界。
4. **A5 只比头名字、不比头值**：`Content-Type` 等值相同且由框架产出，比名字已能抓住"某条路径多带一个头"的真实泄漏形态。
5. **T4 的 3 项低严重度偏离、T7 的"有条件接受"仍无人工复核结论** —— 文档已按"已提交 ≠ 已验收"分开记。
6. **D30 分层债务、D20 的"①+"、`user.deleted` 无生产者**：维持原状，未触碰。
7. 文档行数级改动较多（126 行），已逐条用唯一锚点断言替换，`git diff --check` 为 0；未做整篇重写。

## 5. Git 状态

```
HEAD      b82d6a1836e4600b1d9c5f1ceda0031216065ccf（未变）
暂存区    0 个文件
已跟踪    M apps/api/app/services/auth_service.py      （上一轮的事务修复，仍未提交）
          M apps/api/tests/test_auth_api.py
          M apps/api/tests/test_auth_sessions.py
          M docs/design/phase3-auth-design.md
未跟踪    apps/api/tests/test_register_transaction.py（上一轮新增）
          docs/reports/*（含本轮报告）—— 按约定不提交
ahead/behind  0 / 19
```

**未执行**：`git add` / commit / push / reset / rebase / amend / clean。

## 6. 下一阶段动作

1. **待授权**：提交上述 4 个已跟踪改动 + 1 个新增测试文件（需用户给清单与授权）。
2. **推送前审核**：提交后再做一次（含 `docs/reports/` 是否入库的决定）。
3. 若继续收敛：`login()` 事务边界（需授权）、`get_db_session` 兜底测试。
