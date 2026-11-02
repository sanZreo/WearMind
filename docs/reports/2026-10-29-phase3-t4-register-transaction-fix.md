# T4 注册事务契约修复（D23）

日期：2026-10-29　基线：`main` @ `b82d6a1836e4600b1d9c5f1ceda0031216065ccf`（未变）
范围：`auth_service.register()` 的异常边界 + 对应注册事务测试。未改路由、会话服务、文档、迁移、依赖。

> **快照边界**：本报告的测试与 Git 数字均为 **2026-10-29 当次执行**的结果。2026-10-30 只对 `test_register_transaction.py` 做过一次定向复跑（仍 **6 passed**，见 2026-10-30 报告），**全量 526 未在 2026-10-30 复验**。

## 1. 修改文件与差异

### `apps/api/app/services/auth_service.py`（+51 / −11）

| 位置 | 改动 |
|---|---|
| `register()` 的 try 边界 | 原先只包两次 `flush()`；现在包住**两次 flush + 取响应字段 + `issue()` + `db.commit()`** |
| `except IntegrityError` | 仍为“先 `rollback()` 再按约束名映射” —— 只是 `db.rollback()` 换成 `_safe_rollback(db)`；`is_email_taken` / `EmailTaken` 逻辑与顺序未动 |
| `except Exception`（新增） | 其余失败（`issue()` 的 INSERT、`commit()` 本身、连接中断）一律先尽力回滚，再 `raise` **原始异常**；不翻译成任何业务错误 |
| 新增 `_safe_rollback(db)` | `try: db.rollback() except Exception: logger.warning(..., exc_info=True)` —— 回滚失败不得覆盖原始异常 |
| 注释修正 | 原文“commit 之后 SQLAlchemy 会默认让实例过期”与事实不符（`app/db/session.py` 的 sessionmaker 是 `expire_on_commit=False`）。改为“提交前取值，不依赖该配置” |
| 模块 docstring | 补一段：异常边界现在覆盖整段写入；**回滚只对“确实没提交”有效**；`commit()` 抛错 = 结果未知，对外仍是 500，客户端重试会得到 409 |

`session_service` 零改动（D17 保持）；路由零改动；响应状态码 / 错误码 / 响应字段 / Cookie 契约零改动。

### `apps/api/tests/test_register_transaction.py`（新增，6 用例）

夹具：`db` = `Session(bind=db_engine)` + `NullPool`（与生产 sessionmaker 同为“Session 独占事务”）；
`probe` = **另一条独立连接**；清理按每次唯一的 `display_name` / 邮箱删 `users`（两表 FK `ON DELETE CASCADE`）。

## 2. 每个失败路径的回滚行为

| 路径 | 改动前 | 改动后 |
|---|---|---|
| 第 1 次 `flush`（users）IntegrityError | rollback → 非邮箱约束则上抛 | 同（`_safe_rollback`） |
| 第 2 次 `flush`（identities）IntegrityError | rollback → 409 或上抛 | 同 |
| 上述 flush 的**其它** `SQLAlchemyError` | ❌ 无 rollback，靠 `close()` | ✅ 回滚后上抛原件 |
| `issue()` 失败 | ❌ 无 rollback，靠 `close()` | ✅ 回滚后上抛原件 |
| `commit()` 失败 | ❌ 无 rollback、无处理 | ✅ 尽力回滚后上抛原件（**结果仍未知**，不作保证） |
| `rollback()` 自身失败 | 直接覆盖原始异常 | ✅ 只记 warning，原始异常照常抛出 |

## 3. 新增 / 通过的测试

| 用例 | 断言要点 |
|---|---|
| `test_register_really_commits_user_identity_and_session` | 独立连接看到 users/identities/sessions 各 1 行且指向同一用户；返回值 `session_id` 与库内一致 |
| `test_a_non_email_integrity_error_is_not_email_taken_and_leaves_nothing` | 触发 `ck_auth_identities_secret_required` → 上抛 `IntegrityError` 而非 `AppError`；失败后 `in_transaction()` 为 False；再 `commit()` 也不落库 |
| `test_an_issue_failure_leaves_no_registration_data` | `issue()` 抛错 → 回滚；之后再 `commit()`，users/identities 均 0 行 |
| `test_a_commit_failure_rolls_back_and_keeps_the_original_exception` | 恰好回滚 1 次；上抛的是**同一个** `OperationalError` 对象；`in_transaction()` False |
| `test_a_failing_rollback_does_not_replace_the_original_error` | 回滚抛错时上抛的仍是原始 `RuntimeError`；`caplog` 里有 “rollback failed” 警告 |
| `test_a_lost_commit_ack_is_not_turned_into_a_definitive_failure` | **只**断言异常原样上抛、未被翻译成业务错误；**不断言库状态**（提交结果未知） |

邮箱冲突 409 的既有覆盖仍有效并已回归：`test_duplicate_registration_returns_409_without_cookie`、
`test_duplicate_registration_leaves_no_orphan_user_row`（真提交层）。

- 新增文件：**6 passed**
- 全量：**526 passed**（520 + 6），53.35s，exit 0
- `ruff check` All checks passed；`ruff format --check` 2 files already formatted；`git diff --check` exit 0

## 4. 变异实验（5/5 KILLED，逐字节还原并校验 sha256）

| 变异 | 结果 |
|---|---|
| M1 删掉 `register` 的 `db.commit()` | KILLED（`..._really_commits...` 1 failed） |
| M2 通用 `except` 不回滚 | KILLED（2 failed） |
| M3 `_safe_rollback` 去掉 try/except | KILLED（回滚异常覆盖原始异常） |
| M4 `IntegrityError` 分支不回滚 | KILLED（2 failed，含既有孤儿行用例） |
| M5 所有完整性错误都当邮箱冲突 | KILLED |

## 5. 未能验证 / 明确不声称的场景

1. **`commit()` 抛错但服务端已提交**（应答丢失）：无法在测试里确定性构造，也不作任何“未落库”断言。
2. **真实断网/连接被杀**：只覆盖了“commit 抛 `OperationalError`”这一形态，没有真的拔连接。
3. `get_db_session` 的 `finally: session.close()` 兜底仍是**未测试**路径（`api_client` 的依赖覆盖绕开了它）；本轮没有补测，因为它不属于注册事务边界。
4. 生产并发下 `register` 的竞态（两个请求同邮箱）仍只由既有的唯一约束用例覆盖，本轮未加压测。

## 6. 契约保持

- 409 `email_taken` / 422 `validation_error` / 500 `internal_error` 三条对外形态逐字未变；
- 响应字段（`user.public_id` / `display_name` / `csrf_token`）与 `Set-Cookie` 属性未变；
- 路由与 `session_service` 未改动，事务所有权仍只在 `auth_service`。

## 7. 最终 Git 状态

```
HEAD            b82d6a1836e4600b1d9c5f1ceda0031216065ccf（未变）
暂存区          0 个文件（未 git add）
已跟踪改动       M apps/api/app/services/auth_service.py
未跟踪          24 个（23 个 docs/reports/* + 新增 tests/test_register_transaction.py）
提交/推送       未执行
```
