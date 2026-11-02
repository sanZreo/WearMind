"""注册事务边界（D23）的证据：**真实提交**与**真实回滚**。

## 为什么这些用例不能挂在 `api_client` 上

`conftest.api_client` 把 `get_db_session` 覆盖成 `db_session`，而后者绑在一条
**已经开着事务**的连接上。SQLAlchemy 默认 `join_transaction_mode="conditional_savepoint"`，
在这种连接上（且没有嵌套事务时）会降级成 `rollback_only`：`commit()` **不提交**
（只 flush），`rollback()` 撤掉**整个测试外层事务**。于是那里既证明不了"提交发生了"，
也证明不了"回滚只撤掉注册这一次写入"。

另外 `api_client` 的覆盖是 `lambda: db_session`，绕开了 `get_db_session` 的
`finally: session.close()` —— "请求结束时兜底回滚"这条保护在那里也测不到。

## 本文件的连接与事务控制

- `db`：`Session(bind=db_engine)` + `NullPool`，与生产 `sessionmaker(bind=engine)`
  同为"Session 独占事务"：`commit()` 是真提交、`rollback()` 是真回滚；
- `probe`：**另一条独立连接**读取结果。断言的是"库里真的有什么"，而不是
  同一个事务内的可见性 —— 这也是能杀掉"删掉 `db.commit()`"的唯一写法；
- 清理：每次用唯一的 `display_name` / 邮箱，按它们删 `users`
  （两张认证表的 FK 都是 `ON DELETE CASCADE`）。真提交的用例必须自己收拾干净。

## 明确不做的断言

`commit()` 抛错时**提交结果可能已经落库**（COMMIT 已送达服务端、应答在回程丢失）。
因此这里没有任何"提交失败 ⇒ 库里一定没有记录"的断言；能断言的只有
"原始异常原样上抛"与"尽力回滚被执行过"。
"""

from __future__ import annotations

import io
import logging
import sys
import uuid

import pytest
from app.core.errors import AppError
from app.services import auth_service
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

PASSWORD = "correct horse battery"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------


@pytest.fixture
def db(db_engine):
    """真提交的 Session：不加入任何外层事务，`commit()` 就是 COMMIT。"""
    session = Session(bind=db_engine, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def probe(db_engine):
    """用**另一条连接**读库；返回 `[(...)]`。"""

    def _probe(sql: str, **params):
        with db_engine.connect() as conn:
            return conn.execute(text(sql), params).all()

    return _probe


def _unique(prefix: str) -> tuple[str, str]:
    """每次唯一的 `(邮箱, display_name)`，避免与开发库已有数据互相干扰。"""
    tag = uuid.uuid4().hex[:12]
    return f"{prefix}-{tag}@example.com", f"{prefix}-{tag}"


def _purge(db_engine, *, email: str, display_name: str) -> None:
    """删掉本用例可能留下的用户（`auth_identities` / `sessions` 级联删除）。"""
    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE display_name = :name"), {"name": display_name})
        conn.execute(
            text(
                "DELETE FROM users WHERE id IN "
                "(SELECT user_id FROM auth_identities WHERE subject = :subject)"
            ),
            {"subject": email},
        )


# ---------------------------------------------------------------------------
# 成功路径：确实提交
# ---------------------------------------------------------------------------


def test_register_really_commits_user_identity_and_session(db_engine, db, probe):
    """三张表在一个事务里真提交 —— 由**另一条连接**看到三行来证明。

    这是"删掉 `register()` 里的 `db.commit()`"唯一能杀掉的一条：同在事务内读，
    未提交的行照样可见，断言会假绿。
    """
    email, name = _unique("commit")
    try:
        result = auth_service.register(db, email=email, password=PASSWORD, display_name=name)

        users = probe("SELECT id FROM users WHERE display_name = :name", name=name)
        assert len(users) == 1, f"users 未落库：拿到 {len(users)} 行"

        idents = probe("SELECT user_id, subject FROM auth_identities WHERE subject = :s", s=email)
        assert len(idents) == 1, f"auth_identities 未落库：拿到 {len(idents)} 行"
        assert idents[0].subject == email, "落库的 subject 必须是规范化后的邮箱"
        assert idents[0].user_id == users[0].id, "身份必须挂在同一个用户上"

        sessions = probe("SELECT id FROM sessions WHERE user_id = :uid", uid=users[0].id)
        assert len(sessions) == 1, f"sessions 未落库：拿到 {len(sessions)} 行"
        assert sessions[0].id == result.session.session_id, "返回值必须指向已落库的那一行"
    finally:
        _purge(db_engine, email=email, display_name=name)


# ---------------------------------------------------------------------------
# 第二个 flush 失败：非邮箱约束不得被映射成 409，且不得留下半成品
# ---------------------------------------------------------------------------


def test_a_non_email_integrity_error_is_not_email_taken_and_leaves_nothing(
    db_engine, db, probe, monkeypatch
):
    """让 `password` 身份没有哈希 → 违反 `ck_auth_identities_secret_required`。

    这是一个发生在**第二个 `flush()`** 上的完整性错误，但它**不是**邮箱冲突：
    必须原样上抛（对外 500），不能被翻译成 `409 email_taken`。
    同时验证"失败后调用方再提交一次"也不会把半成品带进去 —— 那正是 D23 要 `rollback()`
    的原因（不回滚的话，已 flush 的 `users` 行会跟着下一次 commit 悄悄落库）。
    """
    email, name = _unique("check")
    monkeypatch.setattr(auth_service, "hash_password", lambda _password: None)
    try:
        with pytest.raises(IntegrityError) as excinfo:
            auth_service.register(db, email=email, password=PASSWORD, display_name=name)

        assert not isinstance(excinfo.value, AppError), "未知完整性错误不得被翻译成业务错误"
        assert (
            auth_service.violated_constraint(excinfo.value) == "ck_auth_identities_secret_required"
        ), "前置：本条命中的必须是 secret_required 约束"
        assert auth_service.is_email_taken(excinfo.value) is False
        assert db.in_transaction() is False, "失败后必须已回滚，否则下一次 commit 会写入半成品"

        db.commit()  # 模拟"调用方随后又提交了一次"
        assert probe("SELECT id FROM users WHERE display_name = :n", n=name) == []
    finally:
        _purge(db_engine, email=email, display_name=name)


# ---------------------------------------------------------------------------
# `issue()` 失败
# ---------------------------------------------------------------------------


def test_an_issue_failure_leaves_no_registration_data(db_engine, db, probe, monkeypatch):
    """`issue()` 在 `commit()` 之前抛错：用户与身份都只 flush 过，必须一并回滚。"""

    def boom(*_args, **_kwargs):
        raise RuntimeError("issue failed")

    email, name = _unique("issue")
    monkeypatch.setattr(auth_service, "issue", boom)
    try:
        with pytest.raises(RuntimeError, match="issue failed"):
            auth_service.register(db, email=email, password=PASSWORD, display_name=name)

        assert db.in_transaction() is False, "`issue()` 失败后必须已回滚"

        db.commit()  # 若没回滚，这一步会把 users + auth_identities 写进去
        assert probe("SELECT id FROM users WHERE display_name = :n", n=name) == []
        assert probe("SELECT id FROM auth_identities WHERE subject = :s", s=email) == []
    finally:
        _purge(db_engine, email=email, display_name=name)


# ---------------------------------------------------------------------------
# `commit()` 失败
# ---------------------------------------------------------------------------


def test_a_commit_failure_rolls_back_and_keeps_the_original_exception(
    db_engine, db, probe, monkeypatch
):
    """`commit()` 抛错 → 尽力回滚一次，原始异常原样上抛（不被回滚异常替换）。

    `calls["rollback"] == 1` 同时排掉两种退步：完全不回滚、以及回滚两次
    （重复回滚会把调用方自己的事务状态搅乱）。
    """
    email, name = _unique("commitfail")
    loss = OperationalError("COMMIT", None, Exception("connection lost"))
    calls = {"rollback": 0}
    real_rollback = Session.rollback

    def failing_commit(_self):
        raise loss

    def counting_rollback(_self):
        calls["rollback"] += 1
        return real_rollback(_self)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, "commit", failing_commit)
            patch.setattr(Session, "rollback", counting_rollback)
            with pytest.raises(OperationalError) as excinfo:
                auth_service.register(db, email=email, password=PASSWORD, display_name=name)

        assert excinfo.value is loss, "必须上抛原始异常"
        assert calls["rollback"] == 1, f"commit 失败后应恰好回滚一次，实际 {calls['rollback']}"
        assert db.in_transaction() is False
        # 只断言"未提交的写入对其它连接不可见"；这不等于"提交没发生过"（见 T6）
        assert probe("SELECT id FROM users WHERE display_name = :n", n=name) == []
    finally:
        _purge(db_engine, email=email, display_name=name)


def test_a_failing_rollback_does_not_replace_the_original_error(
    db_engine, db, probe, monkeypatch, caplog
):
    """回滚自身失败时：原始异常仍然是抛出去的那一个，且留下一行诊断日志。

    什么都不做（不 try 包一层）的实现会在这里被"回滚异常"顶掉 —— 调用方看到的是
    "rollback also failed"，而不是"issue failed"，排障方向当场跑偏。
    """
    email, name = _unique("rollbackfail")
    original = RuntimeError("issue failed")

    def boom(*_args, **_kwargs):
        raise original

    def broken_rollback(_self):
        raise RuntimeError("rollback also failed")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(auth_service, "issue", boom)
            patch.setattr(Session, "rollback", broken_rollback)
            with (
                caplog.at_level(logging.WARNING),
                pytest.raises(RuntimeError) as excinfo,
            ):
                auth_service.register(db, email=email, password=PASSWORD, display_name=name)

        assert excinfo.value is original, "原始异常被回滚异常覆盖了"
        assert "rollback failed" in caplog.text, "回滚失败必须留下诊断日志"
        # 只说明"未提交 ⇒ 对其它连接不可见"，**不**声称已回滚成功
        assert probe("SELECT id FROM users WHERE display_name = :n", n=name) == []
    finally:
        _purge(db_engine, email=email, display_name=name)


def test_a_lost_commit_ack_is_not_turned_into_a_definitive_failure(db, monkeypatch):
    """提交应答丢失 = 结果未知：只断言"没被翻译成业务错误"，**不断言库状态**。

    `OperationalError` 在 COMMIT 上意味着"服务器可能已经提交、也可能没有"。
    任何"库里一定没有记录"的断言在这里都是无证据的，所以本条刻意不做 ——
    这不是遗漏，是承认能力边界（D23 修复也不改变这一点）。
    """
    email, name = _unique("acklost")
    loss = OperationalError("COMMIT", None, Exception("server closed the connection unexpectedly"))

    def failing_commit(_self):
        raise loss

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", failing_commit)
        with pytest.raises(OperationalError) as excinfo:
            auth_service.register(db, email=email, password=PASSWORD, display_name=name)

    assert excinfo.value is loss
    assert not isinstance(excinfo.value, AppError), "结果未知不得被写成 409 / 400 之类的业务结论"


# ---------------------------------------------------------------------------
# 回滚失败日志：只允许固定文本
# ---------------------------------------------------------------------------

#: 合成"像凭据"的文本。刻意四类都放一份：令牌、PHC、邮箱、带口令的 DSN。
#: 它们如果出现在日志里，就是一次真实的敏感信息泄漏 —— 与 `RedactionFilter`
#: 的规则表同源，所以"没被脱敏"和"没被记录"在这里是两件事，本用例要的是后者。
_FAKE_SECRETS = (
    "A" * 43,
    "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHRzb21lc2FsdA$YWJjZGVmZ2hpamts",
    "victim@example.com",
    "postgresql://appuser:Sup3rSecret@127.0.0.1:5432/wearmind",
)


def test_rollback_failure_log_withholds_the_exception_text():
    """`_safe_rollback` 的日志**不得**包含异常内容（含堆栈）。

    为什么这条要在"生产格式化输出"上断言：`RedactionFilter` 只改写 `record.msg` /
    `args`，而异常堆栈是 formatter 在过滤器**之后**渲染的（已实测：同样的敏感文本
    作为普通消息会被脱敏，作为 `exc_info` 则原样出现在输出里）。所以这里不能只查
    `caplog.text`，要看的正是"落到 stdout 的那一行"。

    用例只调用 `_safe_rollback`，不需要数据库：它是纯粹的"尽力回滚 + 记一行"。
    """
    from app.core.logging import setup_logging
    from app.services.auth_service import _safe_rollback

    sensitive = " ".join(_FAKE_SECRETS)

    class _BrokenSession:
        def rollback(self) -> None:
            raise RuntimeError(f"rollback exploded: {sensitive}")

    buffer = io.StringIO()
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    original_stdout = sys.stdout
    sys.stdout = buffer
    try:
        setup_logging("DEBUG", "text")
        try:
            raise RuntimeError(f"outer failure: {sensitive}")
        except RuntimeError:
            _safe_rollback(_BrokenSession())  # type: ignore[arg-type]
    finally:
        sys.stdout = original_stdout
        root.handlers.clear()
        root.handlers.extend(saved_handlers)
        root.setLevel(saved_level)

    assert sys.stdout is original_stdout, "stdout 必须还原，否则后续用例的日志会丢"

    output = buffer.getvalue()
    # 阳性对照：这一行确实被写出来了 —— 否则"没泄漏"可能只是"没记录"
    assert "register rollback failed" in output

    leaked = [secret for secret in _FAKE_SECRETS if secret in output]
    assert leaked == [], f"回滚失败日志泄漏了 {len(leaked)} 类敏感文本"
    # 连堆栈都不该有：有堆栈就意味着异常内容又被渲染了一次
    assert "Traceback" not in output
