"""Phase 3 / T3：会话服务（`app/services/session_service.py`）的行为测试。

本文件全部跑在**真实的 `sessions` 表**上（`db_session` 夹具：外层事务 + 统一
rollback），不用 `pg_temp` 临时表 —— 临时表会让"列名写错 / 类型不对 / 约束没满足"
这类错误在测试里照样绿，而那正是最需要在 T3 抓住的东西。

## 这里证明了什么、没证明什么

- 证明：令牌形态、摘要形态、四判据（含边界）、撤销的幂等与用户范围、清理判据、
  解析不写库（不续期）。
- **不证明并发安全**。所有断言都是单连接上的顺序调用；唯一约束/条件 UPDATE 在
  并发下的行为没有在这里被测到（Q4 裁决 / 设计 §16.5 的同一口径）。把单连接测试
  说成"并发已验证"是错的，所以写在这里。

## 时间为什么能用 `now() ± interval` 精确断言

`db_session` 把整个用例放在**一个**事务里，PostgreSQL 的 `now()` 是
`transaction_timestamp()`，在同一事务内恒定。因此"把 `last_seen_at` 设成
`now() - interval '7 days'`"与服务端判据里的 `now() - interval '7 days'`
是**同一个时刻**，边界用例（恰好 7 天）不会因为两条语句相隔几毫秒而抖动。
"""

from __future__ import annotations

import base64
import logging
import re

import pytest
from app.models import Session
from app.services.session_renewal import renew_last_seen
from app.services.session_service import (
    ABSOLUTE_TIMEOUT_DAYS,
    ACTIVE_SESSION_LIMIT,
    IDLE_TIMEOUT_DAYS,
    REJECTION_ABSOLUTE_EXPIRED,
    REJECTION_IDLE_EXPIRED,
    REJECTION_NOT_REJECTED,
    REJECTION_REVOKED,
    REJECTION_UNKNOWN,
    TOKEN_LENGTH,
    describe_rejection,
    hash_session_token,
    is_well_formed_token,
    issue,
    list_active_sessions,
    new_session_token,
    purge_expired,
    resolve,
    revoke,
    revoke_others,
)
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError

from tests.factories import make_user

#: base64url 无填充的精确形态（§7.1 第 2 行：43 字符，字符集 `A-Za-z0-9-_`）
_TOKEN_PATTERN = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------


def _backdate(
    db,
    session_id: int,
    *,
    last_seen_days_ago: int | None = None,
    absolute_days_ago: int | None = None,
    absolute_is_now: bool = False,
) -> None:
    """把时间列挪到过去，用于构造"空闲过期 / 绝对过期"的会话。

    用原生 SQL 而不是改 ORM 对象：`now()` 是事务时间，直接写 `now() - interval`
    才能与判据里的表达式落在**同一个时刻**上（见模块 docstring）。
    """
    if last_seen_days_ago is not None:
        db.execute(
            text(
                "UPDATE sessions"
                "   SET last_seen_at = now() - make_interval(days => :d)"
                " WHERE id = :sid"
            ),
            {"d": last_seen_days_ago, "sid": session_id},
        )
    if absolute_days_ago is not None:
        db.execute(
            text(
                "UPDATE sessions"
                "   SET absolute_expires_at = now() - make_interval(days => :d)"
                " WHERE id = :sid"
            ),
            {"d": absolute_days_ago, "sid": session_id},
        )
    if absolute_is_now:
        db.execute(
            text("UPDATE sessions SET absolute_expires_at = now() WHERE id = :sid"),
            {"sid": session_id},
        )


def _row(db, session_id: int) -> Session:
    db.expire_all()
    return db.execute(select(Session).where(Session.id == session_id)).scalar_one()


# ---------------------------------------------------------------------------
# 1–3 签发：令牌形态与存储形态
# ---------------------------------------------------------------------------


def test_issue_persists_a_session_for_the_user(db_session) -> None:
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id, user_agent="Mozilla/5.0 (pytest)")

    row = _row(db_session, issued.session_id)
    assert row.user_id == user.id
    assert row.user_agent == "Mozilla/5.0 (pytest)"
    assert row.revoked_at is None
    assert row.revoked_reason is None


def test_issue_writes_times_from_the_database_clock(db_session) -> None:
    """三个时间都由 `now()` 算出，且返回值与库里的行逐字段相同。

    `absolute_expires_at - issued_at` 必须**恰好**是 30 天：若签发时用应用进程时钟
    加 `timedelta`，这个差值会随事务时钟漂移而多出几毫秒 —— 这里就是在钉死
    "时间是数据库算的"（§7.1 的数据库时间权威）。
    """
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id)
    row = _row(db_session, issued.session_id)
    db_now = db_session.execute(select(func.now())).scalar_one()

    assert issued.issued_at == row.issued_at
    assert issued.last_seen_at == row.last_seen_at
    assert issued.absolute_expires_at == row.absolute_expires_at
    # 关键断言：签发时间**等于数据库的 now()**（同一事务内恒定）。
    # 若签发改用应用进程时钟（`datetime.now(UTC)`），这里会差几毫秒而红 ——
    # 这正是"数据库时间权威"能被测出来的地方。
    assert issued.issued_at == db_now
    # 同一事务内 now() 恒定，因此签发的两个时间戳完全相等
    assert issued.issued_at == issued.last_seen_at
    delta = issued.absolute_expires_at - issued.issued_at
    assert delta.days == ABSOLUTE_TIMEOUT_DAYS
    assert delta.seconds == 0
    assert delta.microseconds == 0


def test_raw_token_is_43_characters_of_unpadded_base64url(db_session) -> None:
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id)

    assert len(issued.raw_token) == TOKEN_LENGTH
    assert _TOKEN_PATTERN.match(issued.raw_token), "必须是 A-Za-z0-9-_ 的 43 字符"
    assert "=" not in issued.raw_token
    # 反向验证"43 字符 = 32 字节"：补回填充后必须解码成 32 字节
    padded = issued.raw_token + "=" * (-len(issued.raw_token) % 4)
    assert len(base64.urlsafe_b64decode(padded)) == 32


def test_database_stores_only_the_sha256_digest(db_session) -> None:
    """库里是 32 字节二进制摘要，不是原始令牌、不是 hex 文本（§7.1 / §6.3）。"""
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id)
    stored = db_session.execute(
        select(Session.token_hash, func.octet_length(Session.token_hash)).where(
            Session.id == issued.session_id
        )
    ).one()

    hash_bytes, octet_length = stored
    assert isinstance(hash_bytes, bytes)
    assert octet_length == 32
    assert hash_bytes == hash_session_token(issued.raw_token)
    # 存的不是原文：43 字符 vs 32 字节，长度已经不同，这里再显式钉一次
    assert hash_bytes != issued.raw_token.encode("ascii")
    # 也不是 hex 文本（64 字符）
    assert hash_bytes != hash_session_token(issued.raw_token).hex().encode("ascii")


def test_token_bytes_are_unique_across_issues(db_session) -> None:
    """同一毫秒内连续签发也不能撞车：随机源不是时间/计数器。"""
    user = make_user(db_session, "Alice")

    tokens = {issue(db_session, user_id=user.id).raw_token for _ in range(200)}

    assert len(tokens) == 200


def test_issued_session_repr_does_not_contain_the_token(db_session) -> None:
    """`repr` 会进日志、进调试器、进异常消息，因此必须不含令牌（§12.1）。"""
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id)

    assert issued.raw_token not in repr(issued)
    assert issued.raw_token not in str(issued)


def test_issue_requires_an_existing_user(db_session) -> None:
    """外键兜底：给不存在的 `user_id` 签发会真的失败，而不是建出孤儿会话。"""
    with pytest.raises(IntegrityError), db_session.begin_nested():
        issue(db_session, user_id=987_654_321)


# ---------------------------------------------------------------------------
# 4–8 解析：四判据
# ---------------------------------------------------------------------------


def test_resolve_returns_the_owning_user(db_session) -> None:
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)

    resolved = resolve(db_session, issued.raw_token)

    assert resolved is not None
    assert resolved.session_id == issued.session_id
    assert resolved.user_id == user.id
    assert resolved.absolute_expires_at == issued.absolute_expires_at
    # 解析结果刻意不带摘要与 UA（见模块 docstring 的「日志」段）
    assert not hasattr(resolved, "token_hash")


@pytest.mark.parametrize(
    "raw_token",
    [
        None,
        "",
        "A" * 42,  # 少一位
        "A" * 44,  # 多一位
        "A" * 42 + "=",  # 有填充
        "A" * 42 + " ",  # 首尾空白不 trim（§7.1 禁止宽容处理）
        " " + "A" * 42,
        "A" * 42 + "/",  # 标准 base64 字符，不在 urlsafe 字母表内
        "A" * 42 + "+",
        "é" * 43,  # 非 ASCII
        "A" * 42 + "\n",
    ],
)
def test_malformed_token_is_rejected_without_touching_the_database(
    db_session, raw_token: str | None
) -> None:
    user = make_user(db_session, "Alice")
    issue(db_session, user_id=user.id)

    assert resolve(db_session, raw_token) is None


def test_well_formed_but_unknown_token_resolves_to_nothing(db_session) -> None:
    assert is_well_formed_token("A" * 43)
    assert resolve(db_session, "A" * 43) is None


@pytest.mark.parametrize(
    "raw_token",
    [None, "", "A" * 42, "A" * 44, "A" * 42 + "=", "A" * 42 + " ", "A" * 42 + "/", "é" * 43],
)
def test_token_shape_guard_has_no_false_positives(raw_token: str | None) -> None:
    """形态判据本身也要被钉住。

    只断言 `resolve() is None` 抓不住"判据被删掉"：删掉长度/字符集检查之后，
    这些输入仍然查不到行、仍然返回 `None`，测试照样绿。所以这里直接断言判据。
    """
    assert is_well_formed_token(raw_token) is False


def test_malformed_token_is_rejected_before_any_query(db_session) -> None:
    """§7.1 解码步骤的顺序：先判形态（②），再算摘要并查库（③④）。

    形态不合法的输入**一条 SQL 都不该发** —— 否则每个拿垃圾 Cookie 来的请求
    都会换一次唯一索引查询，等于把一个免费的放大面送出去。
    """
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    connection = db_session.connection()
    event.listen(connection, "before_cursor_execute", _record)
    try:
        assert resolve(db_session, "A" * 42) is None
        assert resolve(db_session, "A" * 43 + "/") is None
        assert resolve(db_session, None) is None
    finally:
        event.remove(connection, "before_cursor_execute", _record)

    assert statements == [], f"形态校验之前就发起了查询：{statements}"


def test_revoked_session_cannot_be_resolved(db_session) -> None:
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    revoke(db_session, session_id=issued.session_id, user_id=user.id, reason="logout")

    assert resolve(db_session, issued.raw_token) is None


def test_idle_expired_session_cannot_be_resolved(db_session) -> None:
    """`last_seen_at` 早于 7 天 → 无效（§7.1 第三条判据）。"""
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    _backdate(db_session, issued.session_id, last_seen_days_ago=IDLE_TIMEOUT_DAYS + 1)

    assert resolve(db_session, issued.raw_token) is None


def test_idle_boundary_is_exclusive_on_the_valid_side(db_session) -> None:
    """边界语义：**恰好** 7 天即无效（`>=` 命中过期），6 天仍有效。

    写成 `>` 还是 `>=` 差一秒就会让"最后一秒到底算不算"变得不可测。
    这里把两种取值都钉住，将来谁改动边界就会红。
    """
    user = make_user(db_session, "Alice")
    exactly = issue(db_session, user_id=user.id)
    inside = issue(db_session, user_id=user.id)
    _backdate(db_session, exactly.session_id, last_seen_days_ago=IDLE_TIMEOUT_DAYS)
    _backdate(db_session, inside.session_id, last_seen_days_ago=IDLE_TIMEOUT_DAYS - 1)

    assert resolve(db_session, exactly.raw_token) is None, "恰好 7 天应当已过期"
    assert resolve(db_session, inside.raw_token) is not None, "6 天应当仍然有效"


def test_absolute_expired_session_cannot_be_resolved(db_session) -> None:
    """`absolute_expires_at` 已过 → 无效，即使刚刚还在活跃（§7.1 第二条判据）。

    这一条最容易漏：`last_seen_at` 是新的、`revoked_at` 为空，
    只有绝对期这一条能挡住它。
    """
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    _backdate(db_session, issued.session_id, absolute_days_ago=1)

    row = _row(db_session, issued.session_id)
    assert row.revoked_at is None, "前置条件：它没有被人为撤销"
    assert resolve(db_session, issued.raw_token) is None


def test_absolute_boundary_is_exclusive_on_the_valid_side(db_session) -> None:
    """`absolute_expires_at == now()` 即无效（判据是 `>`，不是 `>=`）。"""
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    _backdate(db_session, issued.session_id, absolute_is_now=True)

    assert resolve(db_session, issued.raw_token) is None


def test_resolve_does_not_write_anything(db_session) -> None:
    """**本轮最重要的一条**：解析是纯读，不续期、不写 `last_seen_at`。

    对应设计文档 §15.1 的验收清单第 2、3 项：解析阶段除续期外不得有第二个写入。
    T3 明确不接线续期，所以这里的正确行为是"一个字节都不写"。

    断言分三层，缺一层都可能漏：
    ① `last_seen_at` 原样不动；
    ② ORM 的 `new` / `dirty` 为空（没有"顺手"挂上去的变更）；
    ③ 解析前后 `xmin` 不变 —— 系统列，任何 UPDATE 都会让它变，比比对字段更难糊弄。
    """
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    _backdate(db_session, issued.session_id, last_seen_days_ago=1)
    before = db_session.execute(
        text("SELECT last_seen_at, xmin::text FROM sessions WHERE id = :sid"),
        {"sid": issued.session_id},
    ).one()
    db_session.expire_all()

    resolved = resolve(db_session, issued.raw_token)

    assert resolved is not None
    assert not db_session.new, "解析不应新增任何对象"
    assert not db_session.dirty, "解析不应修改任何对象"
    after = db_session.execute(
        text("SELECT last_seen_at, xmin::text FROM sessions WHERE id = :sid"),
        {"sid": issued.session_id},
    ).one()
    assert after.last_seen_at == before.last_seen_at
    assert after.xmin == before.xmin, "同一行被 UPDATE 过（xmin 会变），解析不是纯读"


def test_renew_last_seen_works_against_the_real_table(db_session) -> None:
    """§7.2 的续期语句对**真实的** `sessions` 表（9 列、真实约束）也成立。

    `test_session_renewal.py` 用临时表承载会话，是为了区分"真提交"与"SAVEPOINT 释放"；
    本用例补上真实 schema 的那一半：列名、类型、NOT NULL 都对得上。
    （`renew_last_seen` 内部的 `commit()` 在 `db_session` 的外层事务里退化为
    SAVEPOINT 释放，测试结束统一 rollback，不落库。）
    """
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)
    _backdate(db_session, issued.session_id, last_seen_days_ago=1)

    assert renew_last_seen(db_session, issued.session_id) is True
    assert renew_last_seen(db_session, issued.session_id) is False, "5 分钟内不重复写"

    fresh = db_session.execute(
        text("SELECT last_seen_at > now() - interval '1 minute' FROM sessions WHERE id = :sid"),
        {"sid": issued.session_id},
    ).scalar_one()
    assert fresh is True


# ---------------------------------------------------------------------------
# 9–11 撤销
# ---------------------------------------------------------------------------


def test_revoke_marks_the_session_with_reason_and_time(db_session) -> None:
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)

    assert revoke(db_session, session_id=issued.session_id, user_id=user.id, reason="logout")

    row = _row(db_session, issued.session_id)
    assert row.revoked_at is not None
    assert row.revoked_reason == "logout"
    # 一致性 CHECK 的两种取值都合法，这里顺带确认撤销没有把它写坏
    assert (row.revoked_at is None) == (row.revoked_reason is None)


def test_repeated_revoke_is_stable_and_keeps_the_first_reason(db_session) -> None:
    """重复撤销：第二次返回 `False`，且**不覆盖**第一次的原因。

    "不覆盖"是审计要求，不是洁癖：如果第二次能把 `logout` 改成 `admin`，
    事后就无法回答"到底是用户自己退的还是被人踢的"。
    """
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)

    assert revoke(db_session, session_id=issued.session_id, user_id=user.id, reason="logout")
    first = _row(db_session, issued.session_id).revoked_at

    assert not revoke(db_session, session_id=issued.session_id, user_id=user.id, reason="admin")

    row = _row(db_session, issued.session_id)
    assert row.revoked_reason == "logout"
    assert row.revoked_at == first


@pytest.mark.parametrize("reason", ["signout", "LOGOUT", "", "idle_expired "])
def test_revoke_rejects_reasons_outside_the_design_set(db_session, reason: str) -> None:
    """原因码在发 SQL 之前就被挡住 —— 否则报的会是约束名 + 一个已失败的事务。"""
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)

    with pytest.raises(ValueError, match="revoked_reason"):
        revoke(db_session, session_id=issued.session_id, user_id=user.id, reason=reason)

    assert _row(db_session, issued.session_id).revoked_at is None


def test_revoke_cannot_touch_another_users_session(db_session) -> None:
    """`sessions.id` 是自增整数，可枚举；归属进 WHERE 之后越权与不存在无法区分。"""
    alice = make_user(db_session, "Alice")
    bob = make_user(db_session, "Bob")
    bobs = issue(db_session, user_id=bob.id)

    assert not revoke(db_session, session_id=bobs.session_id, user_id=alice.id, reason="logout")

    assert resolve(db_session, bobs.raw_token) is not None, "Bob 的会话必须还活着"
    assert _row(db_session, bobs.session_id).revoked_at is None


def test_revoke_unknown_session_is_not_an_error(db_session) -> None:
    user = make_user(db_session, "Alice")

    assert not revoke(db_session, session_id=987_654_321, user_id=user.id, reason="logout")


# ---------------------------------------------------------------------------
# 12–14 批量撤销
# ---------------------------------------------------------------------------


def test_revoke_others_keeps_the_named_session(db_session) -> None:
    user = make_user(db_session, "Alice")
    keep = issue(db_session, user_id=user.id)
    others = [issue(db_session, user_id=user.id) for _ in range(3)]

    assert (
        revoke_others(
            db_session, user_id=user.id, keep_session_id=keep.session_id, reason="password_change"
        )
        == 3
    )

    assert resolve(db_session, keep.raw_token) is not None, "当前会话必须保留"
    for issued in others:
        assert resolve(db_session, issued.raw_token) is None
        assert _row(db_session, issued.session_id).revoked_reason == "password_change"


def test_revoke_others_does_not_cross_users(db_session) -> None:
    """改密只踢自己的其他设备；跨用户的会话一条都不能动。"""
    alice = make_user(db_session, "Alice")
    bob = make_user(db_session, "Bob")
    alice_keep = issue(db_session, user_id=alice.id)
    alice_other = issue(db_session, user_id=alice.id)
    bob_first = issue(db_session, user_id=bob.id)
    bob_second = issue(db_session, user_id=bob.id)

    revoke_others(
        db_session,
        user_id=alice.id,
        keep_session_id=alice_keep.session_id,
        reason="password_change",
    )

    assert resolve(db_session, alice_other.raw_token) is None
    assert resolve(db_session, bob_first.raw_token) is not None
    assert resolve(db_session, bob_second.raw_token) is not None


def test_revoke_others_skips_already_revoked_and_keeps_their_reason(db_session) -> None:
    """返回的是**本次真的撤销了**的条数；已有的撤销原因不被覆盖。"""
    user = make_user(db_session, "Alice")
    keep = issue(db_session, user_id=user.id)
    already = issue(db_session, user_id=user.id)
    pending = issue(db_session, user_id=user.id)
    revoke(db_session, session_id=already.session_id, user_id=user.id, reason="admin")

    count = revoke_others(
        db_session, user_id=user.id, keep_session_id=keep.session_id, reason="password_change"
    )

    assert count == 1, "只应计入本次真正撤销的那一条"
    assert _row(db_session, already.session_id).revoked_reason == "admin"
    assert _row(db_session, pending.session_id).revoked_reason == "password_change"


def test_revoke_others_with_no_other_sessions_returns_zero(db_session) -> None:
    user = make_user(db_session, "Alice")
    only = issue(db_session, user_id=user.id)

    assert (
        revoke_others(
            db_session, user_id=user.id, keep_session_id=only.session_id, reason="password_change"
        )
        == 0
    )


def test_revoke_others_rejects_reasons_outside_the_design_set(db_session) -> None:
    user = make_user(db_session, "Alice")
    keep = issue(db_session, user_id=user.id)

    with pytest.raises(ValueError, match="revoked_reason"):
        revoke_others(
            db_session, user_id=user.id, keep_session_id=keep.session_id, reason="logout_all"
        )


# ---------------------------------------------------------------------------
# 15–17 清理
# ---------------------------------------------------------------------------


def test_purge_expired_deletes_only_rows_past_absolute_expiry_plus_retention(
    db_session,
) -> None:
    """清理判据只有一条：绝对到期再往后推 N 天。

    四种行同时摆好，只允许最老的那一条被删 —— 尤其是"空闲过期"和"已撤销但未到
    绝对期"这两类，它们看起来都"没用了"，但都不是删除理由（见模块 docstring）。
    """
    user = make_user(db_session, "Alice")
    live = issue(db_session, user_id=user.id)
    idle_only = issue(db_session, user_id=user.id)
    revoked_only = issue(db_session, user_id=user.id)
    past_cutoff = issue(db_session, user_id=user.id)
    inside_cutoff = issue(db_session, user_id=user.id)

    _backdate(db_session, idle_only.session_id, last_seen_days_ago=IDLE_TIMEOUT_DAYS + 5)
    revoke(db_session, session_id=revoked_only.session_id, user_id=user.id, reason="logout")
    _backdate(db_session, past_cutoff.session_id, absolute_days_ago=20)
    _backdate(db_session, inside_cutoff.session_id, absolute_days_ago=5)

    deleted = purge_expired(db_session, retention_days=10)

    assert deleted == 1
    remaining = set(
        db_session.execute(select(Session.id).where(Session.user_id == user.id)).scalars().all()
    )
    assert remaining == {
        live.session_id,
        idle_only.session_id,
        revoked_only.session_id,
        inside_cutoff.session_id,
    }
    assert past_cutoff.session_id not in remaining


def test_purge_expired_returns_zero_when_nothing_is_old_enough(db_session) -> None:
    user = make_user(db_session, "Alice")
    issue(db_session, user_id=user.id)

    assert purge_expired(db_session, retention_days=0) == 0
    assert purge_expired(db_session, retention_days=3650) == 0


def test_purge_expired_rejects_negative_retention(db_session) -> None:
    """负保留期会把**还没到期**的会话也算进删除条件里，必须挡在发 SQL 之前。"""
    with pytest.raises(ValueError, match="retention_days"):
        purge_expired(db_session, retention_days=-1)


# ---------------------------------------------------------------------------
# 18 跨用户隔离
# ---------------------------------------------------------------------------


def test_sessions_of_two_users_stay_separate(db_session) -> None:
    """两个用户各自解析到自己的会话，`user_id` 从不串。"""
    alice = make_user(db_session, "Alice")
    bob = make_user(db_session, "Bob")
    alice_session = issue(db_session, user_id=alice.id)
    bob_session = issue(db_session, user_id=bob.id)

    resolved_alice = resolve(db_session, alice_session.raw_token)
    resolved_bob = resolve(db_session, bob_session.raw_token)

    assert resolved_alice is not None and resolved_alice.user_id == alice.id
    assert resolved_bob is not None and resolved_bob.user_id == bob.id
    assert resolved_alice.session_id != resolved_bob.session_id

    # 撤销 Alice 的会话不影响 Bob
    revoke(db_session, session_id=alice_session.session_id, user_id=alice.id, reason="logout")
    assert resolve(db_session, alice_session.raw_token) is None
    assert resolve(db_session, bob_session.raw_token) is not None


# ---------------------------------------------------------------------------
# 19 事务边界与 UA 归一
# ---------------------------------------------------------------------------


def test_issue_does_not_commit_on_its_own(db_session, db_engine) -> None:
    """`issue` 只写不提交：另一条连接看不到这一行，直到调用方 commit。

    这条不是形式主义 —— 注册要在同一个事务里建 `users` + `auth_identities` + `sessions`，
    若 `issue` 自己提交，就再也回滚不掉前两步（§15.1 的"连坐"）。
    """
    user = make_user(db_session, "Alice")
    issued = issue(db_session, user_id=user.id)

    with db_engine.connect() as other:
        visible = other.execute(
            text("SELECT count(*) FROM sessions WHERE id = :sid"), {"sid": issued.session_id}
        ).scalar_one()

    assert visible == 0, "未提交的行不能被其它连接看到（说明 issue 内部没有 commit）"


def test_user_agent_is_truncated_to_the_column_width(db_session) -> None:
    """UA 是客户端可控元数据：超长按**字符**截断，不拒绝。

    列是 `VARCHAR(255)`，PostgreSQL 按字符计长，所以 300 个汉字应当被截成 255 个，
    而不是在 85 个左右被按字节砍掉（那会白扔掉一半可用空间）。
    """
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id, user_agent="汉" * 300)

    stored = _row(db_session, issued.session_id).user_agent
    assert stored is not None
    assert len(stored) == 255
    assert stored == "汉" * 255


def test_blank_user_agent_becomes_null(db_session) -> None:
    """空串与"没有这个头"在业务上是一回事，只存一种值。"""
    user = make_user(db_session, "Alice")

    issued = issue(db_session, user_id=user.id, user_agent="   ")

    assert _row(db_session, issued.session_id).user_agent is None


# ---------------------------------------------------------------------------
# 20 日志与错误信息里不得出现令牌 / 摘要
# ---------------------------------------------------------------------------


def test_logs_never_contain_the_token_or_its_digest(db_session, caplog) -> None:
    """把五个函数全跑一遍，抓全量日志，按**值**断言不出现敏感串（§12.1）。

    断言基于值而不是"代码里有没有 print"：前者能抓住任何一个新加的日志行，
    后者只能证明某个位置没写。
    """
    user = make_user(db_session, "Alice")

    with caplog.at_level(logging.DEBUG):
        issued = issue(db_session, user_id=user.id, user_agent="pytest/1.0")
        resolve(db_session, issued.raw_token)
        resolve(db_session, "not-a-token")
        revoke(db_session, session_id=issued.session_id, user_id=user.id, reason="logout")
        revoke_others(
            db_session, user_id=user.id, keep_session_id=issued.session_id, reason="password_change"
        )
        _backdate(db_session, issued.session_id, absolute_days_ago=99)
        purge_expired(db_session, retention_days=1)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    digest = hash_session_token(issued.raw_token)

    assert issued.raw_token not in logged
    assert digest.hex() not in logged
    assert digest.decode("latin-1") not in logged
    assert "wm_session" not in logged
    assert "argon2" not in logged.lower()


def test_new_session_token_is_ascii_and_never_empty() -> None:
    """纯函数侧的兜底：令牌的形态不依赖数据库。"""
    token = new_session_token()

    assert token.isascii()
    assert is_well_formed_token(token)
    assert hash_session_token(token) != hash_session_token(new_session_token())


# ---------------------------------------------------------------------------
# 21 活跃会话列表：上限、同刻稳定排序、`limit` 守卫（2026-10-27 T7 证据补齐）
#
# 这三条在补齐前**完全没有测试**：把 `.limit()` 整行删掉、把 `Session.id.desc()`
# 改成 `asc()`、把 `limit < 1` 的守卫删掉，全量测试都仍然全绿 —— 也就是说
# "最多返回 50 条"与"同一时刻顺序稳定"当时只是文档里的承诺，不是被验证的行为。
#
# 为什么直接调服务函数而不是打 `GET /auth/sessions`：端点进入路由之前会先走
# `resolve_user_context`，当前会话一旦陈旧就会被**先续期**（`last_seen_at` 写成
# `now()`），"两条会话时间戳完全相同"这个前提在 HTTP 层根本构造不出来 ——
# 那样测出来的顺序来自续期的副作用，而不是排序规则本身。
# ---------------------------------------------------------------------------


def test_list_active_sessions_is_capped_at_fifty(db_session) -> None:
    """56 条活跃会话只返回 50 条，且留下的必须是**最新**的 50 条。

    断言分三层，缺一层都会留下假绿：
    ① 数量**恰好 50**（只断言 `<= 50` 时，"函数返回 3 条"也算通过）；
    ② 最新一条在首位、最早一条被截掉（证明截断方向是"保留最新"而不是任意 50 条）；
    ③ 整个列表按 `(last_seen_at, id)` 单调不增（证明排序仍然生效）。

    ⚠️ **①的期望值写死 50，刻意不引用 `ACTIVE_SESSION_LIMIT`**（Round 25 / F3 裁决）。
    引用被测常量会让这条断言**自指**：把常量从 50 改成 100 时它照样绿 ——
    它只证明"函数用了那个常量"，不证明"那个常量是 50"。T10 的 M3 变异实测确认过
    这一点（改常量后本文件全绿，只有端点级的
    `test_sessions_endpoint_returns_exactly_fifty_when_more_are_active` 打红）。
    造数据仍用常量 + 6：那是**夹具规模**，不是被验收的契约。
    """
    user = make_user(db_session, "Alice")
    issued = [issue(db_session, user_id=user.id) for _ in range(ACTIVE_SESSION_LIMIT + 6)]
    oldest, newest = issued[0], issued[-1]
    assert newest.session_id > oldest.session_id, "前置：id 按签发顺序递增"
    assert len(issued) > 50, "前置：必须真的超过 50 条才有截断可测"

    rows = list_active_sessions(db_session, user_id=user.id)

    assert len(rows) == 50, f"上限失效：拿到 {len(rows)} 条"
    returned = [row.session_id for row in rows]
    assert rows[0].session_id == newest.session_id, "最新的一条不在首位"
    assert oldest.session_id not in returned, "最早的一条没有被截掉（截断方向反了？）"
    pairs = [(row.last_seen_at, row.session_id) for row in rows]
    assert pairs == sorted(pairs, reverse=True), "返回顺序不是 (last_seen_at, id) 降序"


def test_list_active_sessions_breaks_ties_by_id_desc(db_session) -> None:
    """`last_seen_at` **完全相同**时按 `id DESC` 定序。

    用两个**不同**的时间戳是测不出 tie-breaker 的 —— 那时 `id` 根本不参与比较，
    把 `Session.id.desc()` 删掉照样绿。这里把两条钉死在同一时刻：同一事务里
    `now()` 恒定，一次 UPDATE 就能让两行的 `last_seen_at` 逐微秒相同。

    顺序不稳定的后果不是"错"，而是"抖"：同一秒内的多次续期会让设备列表在两次
    刷新之间自己换位，而这种抖动在生产里几乎无法复现。
    """
    user = make_user(db_session, "Alice")
    older = issue(db_session, user_id=user.id)
    newer = issue(db_session, user_id=user.id)
    assert newer.session_id > older.session_id, "前置：id 必须不同"
    db_session.execute(
        text("UPDATE sessions SET last_seen_at = now() - interval '1 hour' WHERE user_id = :uid"),
        {"uid": user.id},
    )
    db_session.flush()

    rows = list_active_sessions(db_session, user_id=user.id)

    assert len(rows) == 2
    assert rows[0].last_seen_at == rows[1].last_seen_at, "前置：两条时间戳必须完全相同"
    assert [row.session_id for row in rows] == [newer.session_id, older.session_id], (
        "同一时间戳下没有按 id 降序：tie-breaker 失效"
    )


@pytest.mark.parametrize("bad_limit", [0, -1, -50])
def test_list_active_sessions_rejects_a_non_positive_limit(db_session, bad_limit: int) -> None:
    """`limit < 1` 必须立刻失败，而不是"悄悄返回空列表"。

    空列表是这里最坏的失败模式：调用方会把"我传错了参数"读成"这个账号没有活跃设备"。
    本用例同时钉住"守卫存在"与"守卫在查询之前"（抛异常即证明没有发出 SQL）。

    ⚠️ **契约差异（2026-10-27 实测，未改业务代码）**：设计文档没有约定这个守卫的
    异常类型；实现抛内建 `ValueError`，而 T5 里同形状的闸门守卫
    （`security.py` 的 `limit < 1`）抛 `ConfigurationError`。本轮只补测试，
    因此断言**实际**契约。若人工裁决应统一为 `ConfigurationError`，需要改实现
    （一行）并把这里的期望类型同步改掉 —— 两者必须同时改，否则测试会红。
    """
    user = make_user(db_session, "Alice")

    with pytest.raises(ValueError) as excinfo:
        list_active_sessions(db_session, user_id=user.id, limit=bad_limit)

    assert "limit" in str(excinfo.value), "失败信息没有指出是哪个参数"


# ---------------------------------------------------------------------------
# 拒绝成因（T9）：只进日志，且必须与 resolve 互为补集
# ---------------------------------------------------------------------------


def test_describe_rejection_agrees_with_resolve(db_session) -> None:
    """两份判据必须**互为补集**，一次对四种状态逐一验证。

    这是本函数的唯一防漂移手段：`resolve` 与 `describe_rejection` 各写了一遍
    判据（前者 `>`、后者 `<=`），任何一边改了方向或常量，都会出现
    "resolve 拒绝了 A，而成因说 A 还活跃"（或反过来：401 的日志里写着 `not_rejected`）。
    那种错误不会让任何行为测试红掉 —— 它只会让日志说谎。
    """
    user = make_user(db_session, "成因对照")

    active = issue(db_session, user_id=user.id)

    revoked = issue(db_session, user_id=user.id)
    assert revoke(db_session, session_id=revoked.session_id, user_id=user.id, reason="logout")

    expired_absolutely = issue(db_session, user_id=user.id)
    _backdate(db_session, expired_absolutely.session_id, absolute_is_now=True)

    expired_idle = issue(db_session, user_id=user.id)
    _backdate(db_session, expired_idle.session_id, last_seen_days_ago=IDLE_TIMEOUT_DAYS + 1)

    cases = [
        (active.raw_token, REJECTION_NOT_REJECTED, False),
        (revoked.raw_token, REJECTION_REVOKED, True),
        (expired_absolutely.raw_token, REJECTION_ABSOLUTE_EXPIRED, True),
        (expired_idle.raw_token, REJECTION_IDLE_EXPIRED, True),
    ]

    for raw_token, expected_reason, should_be_rejected in cases:
        resolved = resolve(db_session, raw_token)
        reason = describe_rejection(db_session, raw_token)

        assert reason == expected_reason
        assert (resolved is None) is should_be_rejected
        # 补集关系：resolve 拒绝 ⟺ 成因不是"未拒绝"
        assert (resolved is None) == (reason != REJECTION_NOT_REJECTED)


def test_describe_rejection_treats_malformed_and_unknown_alike(db_session) -> None:
    """格式不对与查不到合并成 `unknown`：这个区分对排障没价值，对探测有价值。"""
    assert describe_rejection(db_session, None) == REJECTION_UNKNOWN
    assert describe_rejection(db_session, "short") == REJECTION_UNKNOWN
    assert describe_rejection(db_session, new_session_token()) == REJECTION_UNKNOWN
