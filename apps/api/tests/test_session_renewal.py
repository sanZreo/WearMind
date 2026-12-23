"""S1（裁决 A：依赖层条件式 commit）的事务语义测试。

## 为什么这些测试必须存在

续期的两种错误都**不会报错**，只会安静地错：

1. **不提交**（原来的缺陷）：`last_seen_at` 永远不前进，用户在空闲 7 天后被踢，
   日志里只有一条 `idle_expired`，看起来像"用户确实很久没来"；
2. **无条件提交**：解析阶段挂着的任何待提交写入都会被一起提交，其中可能包括
   路由写到一半就抛异常的半成品数据 —— 用户收到 500，数据却变了。

所以这里断言的不是"函数返回 True"，而是**事务边界**：什么时候必须提交、
什么时候**绝不能**提交。为此测试不用 `db_session` 夹具（它把 Session 绑在
永不提交的外层事务上，`commit()` 退化成 SAVEPOINT 释放，两种错误都无法区分），
而是自建一条**独立连接**，让 `commit()` 是货真价实的提交。

## 关于 `sessions` 表（T3 更新）

上一轮（T2 之前）这里手工建了一张 **2 列**的临时表承载会话，注释写的是"数据模型还没
建迁移"。T2 已建表，`pg_temp.sessions` 却会因为 `search_path` 优先而继续**遮蔽**真实表 ——
于是列名写错、类型不对、NOT NULL 没满足都不会红，测试照样绿。这正是临时表最坏的用法。

现在改成 `LIKE public.sessions INCLUDING ALL`：列名、类型、NOT NULL、CHECK、唯一约束
从真实表**照抄**，临时表与真实 schema 在结构上不可能脱节，同时仍保留临时表的关键好处
（只存在于本连接、连接关闭即消失、不向开发库写任何数据）。

但它**仍然不是**"覆盖真实表"：真实表上那条 `UPDATE` 的端到端验证在
`tests/test_session_service.py::test_renew_last_seen_works_against_the_real_table`。
两者分工明确 —— 这里测**事务边界**（必须是真提交，故不能挂在永不提交的外层事务上），
那里测**真实 schema**。
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from app.core.errors import AppError, register_exception_handlers
from app.services.session_renewal import renew_last_seen
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session


def _ddl(schema: str) -> tuple[str, ...]:
    """`schema` 是真实 sessions 表所在 schema（本地通常是 public，CI 是独立 schema）。"""
    return (
        # 不再手写列：`LIKE ... INCLUDING ALL` 把真实 sessions 的列、类型、NOT NULL、
        # CHECK、唯一约束全部照抄过来，临时表因此不可能与真实 schema 脱节。
        f"CREATE TEMPORARY TABLE sessions (LIKE {schema}.sessions INCLUDING ALL)",
        "CREATE TEMPORARY TABLE probe_writes (note TEXT NOT NULL)",
    )


@dataclass
class _Harness:
    """一条独立连接 + 一个"commit 即真提交"的 Session。"""

    conn: Connection
    session: Session


@pytest.fixture
def harness(db_engine: Engine) -> _Harness:
    conn = db_engine.connect()
    schema = conn.execute(text("SELECT current_schema()")).scalar_one()
    for ddl in _ddl(schema):
        conn.execute(text(ddl))
    conn.commit()
    # `join_transaction_mode="control_fully"` 不是随手写的：默认的
    # `conditional_savepoint` 在"连接上已经有一个隐式事务"时会把 `commit()`
    # 降级成 SAVEPOINT 释放（只要测试里先用 conn 读了一次就会触发），
    # 于是"续期提交了"与"路由写入没提交"又变得无法区分。
    # `control_fully` 让 Session 独占事务，与生产里 sessionmaker 的语义一致。
    session = Session(bind=conn, expire_on_commit=False, join_transaction_mode="control_fully")
    h = _Harness(conn=conn, session=session)
    try:
        yield h
    finally:
        session.close()
        conn.rollback()
        conn.close()


def _seed(h: _Harness, session_id: int, minutes_ago: int) -> None:
    """插一条会话。真实表有 6 个 NOT NULL 列（`token_hash` 还带 UNIQUE），必须全给。"""
    h.session.execute(
        text(
            "INSERT INTO sessions"
            "  (id, user_id, token_hash, issued_at, last_seen_at, absolute_expires_at)"
            " VALUES (:sid, 1, :hash,"
            "         now() - (:m * interval '1 minute'),"
            "         now() - (:m * interval '1 minute'),"
            "         now() + interval '30 days')"
        ),
        {
            "sid": session_id,
            "m": minutes_ago,
            # 用 id 派生一个互不相同的 32 字节摘要，满足 UNIQUE 且不掺随机性
            "hash": session_id.to_bytes(32, "big"),
        },
    )
    h.session.commit()


def _is_fresh(h: _Harness, session_id: int) -> bool:
    """`last_seen_at` 是否在最近一分钟内（= 续期发生过）。"""
    return bool(
        h.conn.execute(
            text("SELECT last_seen_at > now() - interval '1 minute' FROM sessions WHERE id = :sid"),
            {"sid": session_id},
        ).scalar_one()
    )


def _probe_count(h: _Harness) -> int:
    return int(h.conn.execute(text("SELECT count(*) FROM probe_writes")).scalar_one())


# ---------------------------------------------------------------------------
# 基本语义
# ---------------------------------------------------------------------------


def test_renews_and_commits_when_stale(harness: _Harness) -> None:
    """超过阈值 → 命中 → **真的提交了**（rollback 之后仍然有效）。"""
    _seed(harness, 1, minutes_ago=10)
    assert _is_fresh(harness, 1) is False, "前置条件：这条会话应当已经陈旧"

    assert renew_last_seen(harness.session, 1) is True

    # 关键一步：回滚掉之后仍未失效，说明续期走的是真提交而不是"SAMEPOINT 释放"
    harness.conn.rollback()
    assert _is_fresh(harness, 1) is True


def test_skips_within_threshold(harness: _Harness) -> None:
    """阈值内 → 不命中 → 不写、不提交（否则每个请求都是一次写放大）。"""
    _seed(harness, 1, minutes_ago=0)
    harness.session.execute(
        text("UPDATE sessions SET last_seen_at = now() - interval '10 seconds' WHERE id = 1")
    )
    harness.session.commit()
    before = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()

    assert renew_last_seen(harness.session, 1) is False

    after = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()
    assert after == before


def test_unknown_session_is_not_an_error(harness: _Harness) -> None:
    """会话不存在/已撤销 → 返回 False，不抛异常（对客户端而言与"还没到阈值"无区别）。"""
    assert renew_last_seen(harness.session, 999) is False


# ---------------------------------------------------------------------------
# 2026-10-26（T7）补的两个判据：撤销与绝对过期都不得续命
#
# 这两条在补齐之前是**假的**：旧 SQL 只有 `id` 与 `last_seen_at` 两个条件，
# 只要会话足够陈旧（远早于 5 分钟阈值），已撤销或已过绝对期的会话照样会被 UPDATE。
# 鉴权上无害（`resolve` 早已拒绝），但审计上会出现"已撤销却仍活跃"的行，
# 且绝对过期被无条件续命，与 §7.2 的写入语句不一致。
# ---------------------------------------------------------------------------


def test_revoked_session_is_never_renewed(harness: _Harness) -> None:
    _seed(harness, 1, minutes_ago=30)
    harness.session.execute(
        text("UPDATE sessions SET revoked_at = now(), revoked_reason = 'logout' WHERE id = 1")
    )
    harness.session.commit()
    before = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()

    assert renew_last_seen(harness.session, 1) is False

    after = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()
    assert after == before, "已撤销会话的 last_seen_at 不得前进"


def test_absolutely_expired_session_is_never_renewed(harness: _Harness) -> None:
    _seed(harness, 1, minutes_ago=30)
    harness.session.execute(
        text("UPDATE sessions SET absolute_expires_at = now() - interval '1 second' WHERE id = 1")
    )
    harness.session.commit()
    before = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()

    assert renew_last_seen(harness.session, 1) is False

    after = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()
    assert after == before, "绝对已过期的会话不得被续命"


# ---------------------------------------------------------------------------
# 5 分钟续期窗口的边界（§7.2 / §16.3；2026-10-27 T7 证据补齐）
#
# 判据是 `last_seen_at < now() - 5min`（**严格**小于），所以"刚好落在阈值上"
# 属于**不续期**一侧。这里不构造"恰好 5 分整"：`now()` 在 UPDATE 与断言之间会
# 漂移几毫秒，那样测的是时钟抖动而不是边界语义。两侧各留 1 秒，性质相同且结果稳定。
# ---------------------------------------------------------------------------


def _set_last_seen(h: _Harness, session_id: int, offset: str) -> None:
    """把 `last_seen_at` 设成 `now() - interval '<offset>'`（秒级精度）。"""
    h.session.execute(
        text(f"UPDATE sessions SET last_seen_at = now() - interval '{offset}' WHERE id = :sid"),
        {"sid": session_id},
    )
    h.session.commit()


def test_just_inside_the_window_is_not_renewed(harness: _Harness) -> None:
    """4 分 59 秒 → 不续期（还没越过 5 分钟）。

    与 `test_skips_within_threshold`（刚写过、差 10 秒）不同：这一格贴着阈值，
    把阈值改成 4 分钟、或把条件写成 `<=` 之外的任何偏移，都会让它红。
    """
    _seed(harness, 1, minutes_ago=10)
    _set_last_seen(harness, 1, "4 minutes 59 seconds")
    before = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()

    assert renew_last_seen(harness.session, 1) is False

    after = harness.conn.execute(
        text("SELECT last_seen_at FROM sessions WHERE id = 1")
    ).scalar_one()
    assert after == before, "阈值内不得写 last_seen_at"


def test_just_outside_the_window_is_renewed(harness: _Harness) -> None:
    """5 分 01 秒 → 续期（越过阈值 1 秒就该写）。

    这一条与上一条配对存在：只有"两侧都断言"，才能证明阈值不是被整体挪动过。
    单独测任意一侧时，把 `IDLE_RENEWAL_MINUTES` 从 5 改成 3 仍然全绿。
    """
    _seed(harness, 1, minutes_ago=10)
    _set_last_seen(harness, 1, "5 minutes 1 second")
    assert _is_fresh(harness, 1) is False, "前置：这一行还不算新鲜"

    assert renew_last_seen(harness.session, 1) is True
    assert _is_fresh(harness, 1) is True, "越过阈值却没有写 last_seen_at"


# ---------------------------------------------------------------------------
# 事务边界（本方案的核心价值）
# ---------------------------------------------------------------------------


def test_unrelated_pending_write_survives_only_if_we_commit(harness: _Harness) -> None:
    """**没命中时绝不能提交**：否则解析阶段的第二个写入会被顺带提交。

    这条用一个"待提交的无关写入"当探针：不命中却提交 → 探针落库 → 红灯。
    这正是 A 方案失效条件的守门测试（设计文档 T3 验收项）。
    """
    _seed(harness, 1, minutes_ago=0)
    harness.session.execute(text("INSERT INTO probe_writes (note) VALUES ('解析期第二个写入')"))

    assert renew_last_seen(harness.session, 1) is False

    harness.conn.rollback()  # 请求结束时丢弃未提交内容
    assert _probe_count(harness) == 0


def test_route_failure_keeps_renewal_but_discards_route_writes(harness: _Harness) -> None:
    """**核心用例**：路由抛异常时，续期仍在、路由写入没了。

    顺序：依赖（解析阶段）续期并提交 → 路由写库 → 路由抛异常 → 请求结束丢弃未提交内容。
    若续期没有真的提交，`_is_fresh` 会是 False；若续期把路由写入一起提交了，
    `_probe_count` 会是 1 —— 两种错误各被一条断言钉住。
    """
    _seed(harness, 1, minutes_ago=30)

    app = _probe_app(harness.session, session_id=1)
    with TestClient(app) as client:
        response = client.post("/probe")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "probe_failure"

    # 等价于 get_db_session 的 finally: session.close() —— 未提交的路由写入被丢弃
    harness.conn.rollback()

    assert _probe_count(harness) == 0, "路由写入必须被丢弃"
    assert _is_fresh(harness, 1) is True, "解析阶段的续期必须已经落库"


def _probe_app(session: Session, session_id: int) -> FastAPI:
    """最小应用：依赖里续期，路由先写库再抛异常（顺序与真实请求一致）。"""
    app = FastAPI()
    register_exception_handlers(app)

    def renew_identity() -> None:
        # 真实的调用点在 T7 的 resolve_user_context；这里复刻"解析阶段续期"的时序
        renew_last_seen(session, session_id)

    @app.post("/probe", dependencies=[Depends(renew_identity)])
    def probe() -> dict[str, str]:
        session.execute(text("INSERT INTO probe_writes (note) VALUES ('路由写入')"))
        raise AppError("路由失败", status_code=400, code="probe_failure")

    return app


# ---------------------------------------------------------------------------
# 顺序纪律："commit 成功"是"可以发 Set-Cookie"的前置条件
# ---------------------------------------------------------------------------


def test_set_cookie_is_emitted_only_when_renewal_hit(harness: _Harness) -> None:
    """连续两次请求：第一次命中 → 有 `Set-Cookie`；第二次未命中 → **必须没有**。

    这条是设计文档 §7.2 "两个时钟同步"的守门测试：
    如果"未命中"也发 `Set-Cookie`，浏览器的过期时间会一直往后推，
    而服务端的 `last_seen_at` 不动 —— 用户最终在看似"刚用过"的状态下被踢。
    """
    _seed(harness, 1, minutes_ago=30)
    app = _session_probe_app(harness.session)

    with TestClient(app) as client:
        first = client.get("/probe/session/1")
        second = client.get("/probe/session/1")

    # 第一次：陈旧 → 命中 → 续期 + 下发 Cookie
    assert first.json() == {"renewed": True}
    assert "set-cookie" in first.headers
    assert "wm_session=" in first.headers["set-cookie"]

    # 第二次：5 分钟内 → 未命中 → 不下发 Cookie（否则就是"永远续期"）
    assert second.json() == {"renewed": False}
    assert "set-cookie" not in second.headers


def _session_probe_app(session: Session) -> FastAPI:
    """最小应用：把 `renew_last_seen` 的返回值接到 `Set-Cookie` 上。

    真实的接线（T7）会由 `resolve_user_context` 返回"是否续期"，路由层据此写 Cookie
    或把清除指令交给 `AppError(headers=...)`。这里用 20 行复刻同一条纪律，
    以便在**没有认证路由**的今天就能把"未命中不许发 Cookie"钉死。
    """
    app = FastAPI()

    @app.get("/probe/session/{sid}")
    def read_with_session(sid: int, response: Response) -> dict[str, bool]:
        renewed = renew_last_seen(session, sid)
        if renewed:
            response.set_cookie("wm_session", "rotated", max_age=604800, httponly=True)
        return {"renewed": renewed}

    return app
