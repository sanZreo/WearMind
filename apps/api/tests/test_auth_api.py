"""认证路由（T4）与 `auth_service` 的测试。

覆盖四类边界：

1. **成功路径的形状**：201/200 + `HttpOnly` Cookie + 响应体**只有** `user`；
2. **输入边界**：`extra="forbid"`、邮箱粗筛、口令策略 422 且不回显输入；
3. **防枚举**：登录两条失败路径除 `request_id` 外逐字段相等，且都恰好做一次 Argon2 运算；
4. **事务与来源**：重复注册不留孤儿行、每次登录签发新会话、缺 `Origin` 一律 403。

关于"不留孤儿行"的**两层证据**（`test_duplicate_registration_*`）：

- API 层验证 409 的映射与"失败响应不带 `Set-Cookie`"；
- **真提交层**（`commit_session` 夹具）验证 `users` / `sessions` 行数在失败前后不变。
  第二层不可省：`db_session` 绑在一个最终 rollback 的外层事务上，而
  `auth_service` 的 `db.rollback()` 会把整个外层事务一起撤掉 —— 于是
  "失败前后行数不变"会退化成恒真（本来就被清空了）。
"""

from __future__ import annotations

import io
import json
import logging
import re
import sys
import uuid
from types import SimpleNamespace

import pytest
from app.api.cookies import session_cookie_name
from app.core import security as security_module
from app.core.errors import AppError
from app.core.logging import setup_logging
from app.models import AuthIdentity, User
from app.models.auth_session import Session as AuthSession
from app.services import auth_service
from app.services.session_service import hash_session_token
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.pool import NullPool

from tests.factories import make_user

BASE = "/api/v1/auth"
#: `Settings.cors_origins` 的默认值；白名单与 CORS 配置同源（§9.6）
ORIGIN = "http://localhost:3000"
ORIGIN_HEADERS = {"Origin": ORIGIN}
#: 长度 22、不在弱口令黑名单里
PASSWORD = "correct horse battery"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _email(prefix: str = "alice") -> str:
    """每次用随机地址，避免与开发库里已有数据 / 其他用例互相干扰。"""
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str, password: str = PASSWORD, **extra):
    payload = {"email": email, "password": password}
    payload.update(extra)
    return client.post(f"{BASE}/register", json=payload, headers=ORIGIN_HEADERS)


def _login(client, email: str, password: str = PASSWORD):
    return client.post(
        f"{BASE}/login", json={"email": email, "password": password}, headers=ORIGIN_HEADERS
    )


def _cookie(resp) -> tuple[str, dict[str, str | bool]]:
    """把 `Set-Cookie` 拆成 (name=value, 属性字典)。按**属性名**断言，不做子串匹配 ——
    令牌是随机串，`"secure" not in header` 这种写法理论上会随机误报。"""
    parts = [item.strip() for item in resp.headers["set-cookie"].split(";")]
    attributes: dict[str, str | bool] = {}
    for item in parts[1:]:
        key, _, value = item.partition("=")
        attributes[key.lower()] = value or True
    return parts[0], attributes


def _error(resp) -> dict:
    return resp.json()["error"]


def _comparable(resp) -> dict:
    """§10.5 A2：删掉 `request_id` 后可直接比对的部分。"""
    body = _error(resp)
    return {key: value for key, value in body.items() if key != "request_id"}


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def commit_session(database_url: str):
    """**真提交**的 Session，用于证明事务边界。

    与 `db_session` 的区别只有一个但很关键：它不加入任何外层事务，
    因此 `db.rollback()` 撤掉的是它自己那一次事务，而不是把测试的隔离事务一起带走。
    结束不自动清理（清理责任在用例里，见 `test_duplicate_registration_…`），
    所以每个用例都必须用随机邮箱并在 `finally` 里删掉自己造的行。
    """
    engine = create_engine(database_url, poolclass=NullPool)
    session = OrmSession(bind=engine, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 注册：成功路径
# ---------------------------------------------------------------------------


def test_register_returns_201_with_user_and_httponly_cookie(api_client, db_session):
    email = _email()
    resp = _register(api_client, email, display_name="Alice")

    assert resp.status_code == 201, resp.text
    body = resp.json()
    # D21：T8a 起响应体多一个 csrf_token，其余结构不变（`user` 不动）
    assert set(body) == {"user", "csrf_token"}
    assert set(body["user"]) == {"public_id", "display_name"}
    assert body["user"]["display_name"] == "Alice"
    assert body["csrf_token"], "T8a 起注册成功必须带 CSRF 令牌"

    name_value, attributes = _cookie(resp)
    raw_token = name_value.split("=", 1)[1]
    rendered = json.dumps(body).lower()
    # 原始会话令牌绝不出现在响应体里（凭据泄漏的经典位置）。用**值**断言而不是
    # `"token" not in body`：字段名 `csrf_token` 本身就含 token 子串，那种写法必误报。
    assert raw_token.lower() not in rendered
    assert email.lower() not in rendered, "成功响应不得回显邮箱（D27）"
    assert "secret_hash" not in rendered
    assert "argon2" not in rendered
    assert len(name_value) == len("wm_session=") + 43
    assert "httponly" in attributes
    assert attributes["path"] == "/"
    assert attributes["samesite"] == "lax"
    assert attributes["max-age"] == "604800"  # min(7 天, 30 天) = 7 天（§9.1）
    assert "secure" not in attributes, "开发环境（http://localhost）不发 Secure"
    assert "domain" not in attributes, "必须是 host-only"
    assert "expires" not in attributes, "只发 Max-Age，两个一起发会互相打架"

    # 三张表：users / auth_identities / sessions 同一个事务写入
    user = db_session.execute(
        select(User).where(User.public_id == uuid.UUID(body["user"]["public_id"]))
    ).scalar_one()
    identity = db_session.execute(
        select(AuthIdentity).where(AuthIdentity.user_id == user.id)
    ).scalar_one()
    assert identity.provider == "password"
    assert identity.subject == email.lower()
    assert identity.secret_hash is not None and identity.secret_hash.startswith("$argon2id$")
    assert PASSWORD not in identity.secret_hash

    session_row = db_session.execute(
        select(AuthSession).where(AuthSession.user_id == user.id)
    ).scalar_one()
    assert session_row.revoked_at is None
    assert len(session_row.token_hash) == 32
    # Cookie 里的正是这条会话的令牌：摘要相等，且库里没有明文
    raw_token = name_value.split("=", 1)[1]
    assert session_row.token_hash == hash_session_token(raw_token)
    assert raw_token.encode("ascii") not in session_row.token_hash
    assert session_row.user_agent is not None


def test_register_normalizes_email_before_persisting(api_client, db_session):
    email = _email("MixedCase")
    resp = _register(api_client, f"  {email.upper()}  ")
    assert resp.status_code == 201, resp.text

    subjects = (
        db_session.execute(
            select(AuthIdentity.subject).where(AuthIdentity.subject == email.lower())
        )
        .scalars()
        .all()
    )
    assert subjects == [email.lower()]


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        (None, None),  # 未提供
        ("", None),  # 空串
        ("   ", None),  # 全空白
        ("  张三  ", "张三"),  # 首尾空白被去掉
        ("x" * 64, "x" * 64),  # 恰好 64：允许
    ],
)
def test_register_display_name_normalization(api_client, sent, expected):
    payload: dict[str, object] = {}
    if sent is not None:
        payload["display_name"] = sent
    resp = _register(api_client, _email("name"), **payload)
    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["display_name"] == expected


def test_register_accepts_explicit_null_display_name(api_client):
    resp = _register(api_client, _email("nullname"), display_name=None)
    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["display_name"] is None


def test_register_schema_strips_display_name_before_length_check():
    """`display_name` 的空白归一**逐层各有测试**，否则其中一层可以静默坏掉。

    schema 层（`mode="before"`）与 `auth_service.normalize_display_name()` 都做这件事，
    看起来重复，但两者管的不是同一件事：
    - schema 层决定**长度按什么算** —— 若先判 64 再去空白，`"  " + 64 个字符 + "  "`
      会因为首尾空格被算进去而误拒，用户看到的字符数才是他以为的长度；
    - service 层是**兜底** —— 脚本/内部工具直接调 `register()` 时不经过 schema。
    变异实验证实：删掉 schema 那一层，只走 HTTP 的用例仍然全绿（service 兜住了），
    所以这里直接钉住 schema 的行为。
    """
    from app.api.v1.schemas.auth import RegisterRequest

    def parsed(display_name):
        return RegisterRequest(
            email="a@example.com", password="whatever", display_name=display_name
        ).display_name

    assert parsed("  张三  ") == "张三"
    assert parsed("   ") is None
    assert parsed("") is None
    assert parsed(None) is None
    # 66 个字符含首尾空白、去空白后正好 64 → 允许（长度按去空白后算）
    assert parsed("  " + "x" * 64 + "  ") == "x" * 64


# ---------------------------------------------------------------------------
# 注册：输入边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["user_id", "public_id", "csrf_token", "email_verified"])
def test_register_rejects_undeclared_fields(api_client, db_session, field):
    before = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    resp = _register(api_client, _email("extra"), **{field: 1})

    assert resp.status_code == 422, resp.text
    assert _error(resp)["code"] == "validation_error"
    after = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    assert after == before, "422 不得留下任何 users 行"


def test_register_rejects_short_password_without_echoing_it(api_client, db_session):
    weak = "shortpw"
    before = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    resp = _register(api_client, _email("weak"), password=weak)

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"]["reason"] == "too_short"
    assert body["error"]["details"]["min_length"] == 8
    assert weak not in resp.text, "422 响应不得回显口令"

    after = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    assert after == before


def test_register_response_envelope_has_no_input_or_ctx(api_client):
    """全局 422 处理器只输出 `loc` / `msg` / `type`（D22：不再需要认证专用处理器）。

    注意区分两种 422 的 `details` 形状，这是刻意的：
    - **schema 校验失败**（未声明字段、类型不对）→ 标准结构，`details` 是**列表**；
    - **业务校验失败**（口令策略、邮箱形状）→ `details` 是**对象**，只放 `reason`
      与静态策略值，绝不回显用户输入。
    """
    schema_level = _register(api_client, _email("envelope"), user_id=1)
    assert schema_level.status_code == 422
    details = _error(schema_level)["details"]
    assert isinstance(details, list) and details
    for item in details:
        assert set(item) == {"loc", "msg", "type"}
        assert "input" not in item and "ctx" not in item

    business_level = _register(api_client, _email("envelope"), password="short")
    assert business_level.status_code == 422
    assert set(_error(business_level)["details"]) == {"reason", "min_length"}


@pytest.mark.parametrize(
    "bad_email",
    [
        "a b@example.com",  # 本地部分含空格
        "double@@example.com",
        "no-at-sign",
        ".leading@example.com",
        "a@-example.com",  # 标签以连字符开头（G2）
        "a@example..com",  # 连续点（G3）
    ],
)
def test_register_rejects_malformed_email(api_client, bad_email):
    resp = _register(api_client, bad_email)
    assert resp.status_code == 422, resp.text
    assert _error(resp)["details"]["reason"] not in (None, "")


def test_register_rejects_email_over_254_chars(api_client):
    long_email = f"{'a' * 250}@example.com"
    resp = _register(api_client, long_email)
    assert resp.status_code == 422, resp.text
    assert long_email not in resp.text


def test_register_rejects_display_name_over_64_chars(api_client):
    resp = _register(api_client, _email("longname"), display_name="x" * 65)
    assert resp.status_code == 422, resp.text


def test_register_rejects_non_json_body(api_client, db_session):
    before = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    resp = api_client.post(
        f"{BASE}/register",
        content=b'{"email":"a@example.com","password":"correct horse battery"}',
        headers={**ORIGIN_HEADERS, "Content-Type": "text/plain"},
    )
    assert resp.status_code == 422, resp.text
    after = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    assert after == before


# ---------------------------------------------------------------------------
# 注册：Origin（D25：T4 的最小保护，T8a 只抽取不改行为）
# ---------------------------------------------------------------------------


def test_register_without_origin_is_403(api_client, db_session):
    before = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    resp = api_client.post(
        f"{BASE}/register", json={"email": _email("noorigin"), "password": PASSWORD}
    )

    assert resp.status_code == 403, resp.text
    assert _error(resp)["code"] == "origin_not_allowed"
    after = db_session.execute(select(func.count()).select_from(User)).scalar_one()
    assert after == before, "被 Origin 拦下的请求不得产生任何写入"


@pytest.mark.parametrize("origin", ["http://evil.example.com", "http://localhost:3001", "null", ""])
def test_register_with_foreign_origin_is_403(api_client, origin):
    resp = api_client.post(
        f"{BASE}/register",
        json={"email": _email("foreign"), "password": PASSWORD},
        headers={"Origin": origin},
    )
    assert resp.status_code == 403, resp.text
    assert _error(resp)["code"] == "origin_not_allowed"


def test_login_without_origin_is_403(api_client):
    resp = api_client.post(
        f"{BASE}/login", json={"email": _email("noorigin"), "password": PASSWORD}
    )
    assert resp.status_code == 403, resp.text
    assert _error(resp)["code"] == "origin_not_allowed"


# ---------------------------------------------------------------------------
# 注册：重复邮箱（409）
# ---------------------------------------------------------------------------


def test_duplicate_registration_returns_409_without_cookie(api_client):
    email = _email("dup")
    assert _register(api_client, email).status_code == 201

    resp = _register(api_client, email, password=PASSWORD + " (variation)")

    assert resp.status_code == 409, resp.text
    assert _error(resp)["code"] == "email_taken"
    assert _error(resp)["details"] is None
    assert "set-cookie" not in resp.headers, "失败的注册不得签发会话"


def test_duplicate_registration_leaves_no_orphan_user_row(commit_session):
    """**真提交**下证明：失败的那次注册既不新增 `users` 也不新增 `sessions`。

    若 `register()` 里漏掉 `db.rollback()`，那条已经 flush 过的 `users` 行会跟着
    下一次 commit 落库 —— 一个"没有登录方式的空账号"。这个用例正是拦它的。
    """
    db = commit_session
    email = _email("orphan")
    try:
        first = auth_service.register(db, email=email, password=PASSWORD)
        users_before = db.execute(select(func.count()).select_from(User)).scalar_one()
        sessions_before = db.execute(select(func.count()).select_from(AuthSession)).scalar_one()

        with pytest.raises(AppError) as excinfo:
            auth_service.register(db, email=email, password=PASSWORD + " (variation)")

        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "email_taken"

        assert db.execute(select(func.count()).select_from(User)).scalar_one() == users_before
        assert (
            db.execute(select(func.count()).select_from(AuthSession)).scalar_one()
            == sessions_before
        )
        assert (
            db.execute(
                select(func.count()).select_from(AuthIdentity).where(AuthIdentity.subject == email)
            ).scalar_one()
            == 1
        )
        assert first.public_id is not None
    finally:
        # 真提交的用例必须自己收拾干净（按邮箱找，而不是依赖上面的局部变量）
        db.rollback()
        user_ids = (
            db.execute(select(AuthIdentity.user_id).where(AuthIdentity.subject == email))
            .scalars()
            .all()
        )
        if user_ids:
            db.execute(delete(User).where(User.id.in_(user_ids)))
            db.commit()


def test_only_the_email_constraint_maps_to_email_taken(db_session):
    """`users.public_id` 也有唯一性 —— 按 SQLSTATE `23505` 判会把它误报成"邮箱已注册"。

    这里真造一个 `public_id` 冲突，证明识别依据是**约束/索引名**而不是错误码。

    实测细节（写下来免得下次踩）：`users.public_id` 是 `unique=True, index=True`，
    因此 Postgres 侧是一个**唯一索引** `ix_users_public_id`（不是 `uq_` 约束），
    `diag.constraint_name` 报的是索引名。`auth_identities` 那边是表级
    `UniqueConstraint`，报 `uq_auth_identities_provider_subject`。两者都能取到名字，
    但**形如 `ix_` 的也是唯一性冲突** —— 所以判据只能是"名字等于哪一个"，
    不能是"名字以 `uq_` 开头"。
    """
    existing = make_user(db_session, "Existing")
    savepoint = db_session.begin_nested()
    db_session.add(User(display_name="Clash", public_id=existing.public_id))
    with pytest.raises(IntegrityError) as excinfo:
        db_session.flush()
    savepoint.rollback()

    error = excinfo.value
    assert auth_service.violated_constraint(error) == "ix_users_public_id"
    assert auth_service.is_email_taken(error) is False


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------


def test_login_returns_200_with_new_session_and_cookie(api_client, db_session):
    email = _email("login")
    assert _register(api_client, email, display_name="Alice").status_code == 201
    register_cookie_value = next(iter(api_client.cookies.jar)).value

    resp = _login(api_client, email)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"user", "csrf_token"}
    assert set(body["user"]) == {"public_id", "display_name"}
    assert body["user"]["display_name"] == "Alice"

    name_value, attributes = _cookie(resp)
    assert "httponly" in attributes
    assert attributes["max-age"] == "604800"

    # 会话固定：登录必须换发新令牌，绝不复用请求带来的那个
    assert name_value.split("=", 1)[1] != register_cookie_value

    user = db_session.execute(
        select(User).where(User.public_id == uuid.UUID(body["user"]["public_id"]))
    ).scalar_one()
    rows = (
        db_session.execute(select(AuthSession).where(AuthSession.user_id == user.id))
        .scalars()
        .all()
    )
    assert len(rows) == 2, "注册一条 + 登录一条，登录不得复用注册的会话"
    assert all(row.revoked_at is None for row in rows)


def test_login_is_case_insensitive_and_trims_email(api_client):
    email = _email("case")
    assert _register(api_client, email).status_code == 201
    assert _login(api_client, f"  {email.upper()}  ").status_code == 200


@pytest.mark.parametrize("field", ["user_id", "public_id", "csrf_token"])
def test_login_rejects_undeclared_fields(api_client, field):
    resp = api_client.post(
        f"{BASE}/login",
        json={"email": _email(), "password": PASSWORD, field: 1},
        headers=ORIGIN_HEADERS,
    )
    assert resp.status_code == 422, resp.text


def test_login_failure_paths_are_indistinguishable(api_client):
    """§10.5 的 A1–A4：两次独立请求，除 `request_id` 外逐字段相等。"""
    email = _email("enumerate")
    assert _register(api_client, email).status_code == 201

    wrong_password = _login(api_client, email, PASSWORD + "-wrong")
    unknown_email = _login(api_client, _email("nobody"), PASSWORD + "-wrong")

    # A1
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert _error(wrong_password)["code"] == "invalid_credentials"
    assert _error(unknown_email)["code"] == "invalid_credentials"
    # A2
    assert _comparable(wrong_password) == _comparable(unknown_email)
    # A3：信封结构未被改动
    assert set(_error(wrong_password)) == {"code", "message", "details", "request_id"}
    assert set(_error(unknown_email)) == {"code", "message", "details", "request_id"}
    # A4：一次请求内，响应体与响应头里的 request_id 是同一个值
    for resp in (wrong_password, unknown_email):
        assert _error(resp)["request_id"] == resp.headers["x-request-id"]
    # 失败不得签发会话
    assert "set-cookie" not in wrong_password.headers
    assert "set-cookie" not in unknown_email.headers


def test_login_calls_dummy_verify_exactly_once_for_unknown_email(api_client, monkeypatch):
    """账号不存在时必须走 `dummy_verify()` —— 否则响应会快 ~72ms，成为枚举判据。"""
    calls = {"dummy": 0, "verify": 0}
    real_dummy = auth_service.dummy_verify
    real_verify = auth_service.verify_password

    def spy_dummy() -> None:
        calls["dummy"] += 1
        real_dummy()

    def spy_verify(password: str, phc: str):
        calls["verify"] += 1
        return real_verify(password, phc)

    monkeypatch.setattr(auth_service, "dummy_verify", spy_dummy)
    monkeypatch.setattr(auth_service, "verify_password", spy_verify)

    assert _login(api_client, _email("ghost"), PASSWORD).status_code == 401
    assert calls == {"dummy": 1, "verify": 0}


def test_login_wrong_password_calls_verify_password_exactly_once(api_client, monkeypatch):
    email = _email("wrongpw")
    assert _register(api_client, email).status_code == 201

    calls = {"dummy": 0, "verify": 0}
    real_dummy = auth_service.dummy_verify
    real_verify = auth_service.verify_password

    def spy_dummy() -> None:
        calls["dummy"] += 1
        real_dummy()

    def spy_verify(password: str, phc: str):
        calls["verify"] += 1
        return real_verify(password, phc)

    monkeypatch.setattr(auth_service, "dummy_verify", spy_dummy)
    monkeypatch.setattr(auth_service, "verify_password", spy_verify)

    assert _login(api_client, email, PASSWORD + "-wrong").status_code == 401
    # 两条路径的"哈希运算次数"都是 1，只是函数不同 —— 这就是等时的来源
    assert calls == {"dummy": 0, "verify": 1}


@pytest.mark.parametrize("scenario", ["unknown_email", "wrong_password"])
def test_e1_exactly_one_argon2_verification_per_attempt(api_client, monkeypatch, scenario):
    """§10.3 的 E1：一次登录尝试**恰好一次** Argon2 校验；账号不存在时校验固定 dummy PHC。

    ## 为什么 spy 必须落在 `PasswordHasher.verify` 这一层

    `dummy_verify()` 直接调 `_hasher.verify(_DUMMY_PHC, ...)`，**不经过**
    `verify_password`。只 spy `verify_password`（本文件另两条用例的做法）会得到
    "不存在路径 0 次哈希"的假象 —— 那恰好把"等时"这条保证测成假绿：真正的
    问题是"两条路径各消耗多少 Argon2 运算"，不是"哪个函数被调用"。
    """
    email = _email("e1")
    if scenario == "wrong_password":
        assert _register(api_client, email).status_code == 201

    seen: list[str] = []

    class _CountingHasher:
        """代理 `_hasher`，只记录每次 `verify` 用的 PHC。

        不能直接 patch 实例属性：`argon2.PasswordHasher` 用 `__slots__`，
        `setattr(_hasher, "verify", ...)` 会抛 "read-only"。替换模块级 `_hasher`
        是唯一能同时覆盖 `verify_password` 与 `dummy_verify` 两条调用链的做法
        —— 两者都读同一个模块全局。
        """

        def __init__(self, real):
            self._real = real

        def verify(self, phc: str, password: str):
            seen.append(phc)
            return self._real.verify(phc, password)

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(security_module, "_hasher", _CountingHasher(security_module._hasher))

    login_email = email if scenario == "wrong_password" else _email("ghost")
    assert _login(api_client, login_email, PASSWORD + "-wrong").status_code == 401

    assert len(seen) == 1, f"{scenario}：一次尝试做了 {len(seen)} 次 Argon2 校验"
    if scenario == "unknown_email":
        assert seen[0] == security_module._DUMMY_PHC, "不存在时必须校验固定的 dummy PHC"
    else:
        assert seen[0] != security_module._DUMMY_PHC, "存在时必须校验账号自己的 PHC"
        assert seen[0].startswith("$argon2id$")


@pytest.mark.parametrize("scenario", ["unknown_email", "wrong_password"])
def test_e2_both_failure_paths_build_the_401_in_the_same_function(
    api_client, monkeypatch, scenario
):
    """§10.3 的 E2：两条路径都收敛到 `_invalid_credentials()`，各**一次**。

    这直接排除"存在则查库、不存在则提前 return"的分叉：如果两条路径各写一份
    401 构造，这个计数器会有一边是 0，或者两边构造出的对象不再同源
    —— 而"同形"正是靠"同一个函数"保证的，不是靠两处各写一遍相同参数。
    """
    email = _email("e2")
    if scenario == "wrong_password":
        assert _register(api_client, email).status_code == 201

    calls = {"n": 0}
    real_builder = auth_service._invalid_credentials

    def spy_builder():
        calls["n"] += 1
        return real_builder()

    monkeypatch.setattr(auth_service, "_invalid_credentials", spy_builder)

    login_email = email if scenario == "wrong_password" else _email("ghost")
    assert _login(api_client, login_email, PASSWORD + "-wrong").status_code == 401
    assert calls["n"] == 1, f"{scenario}：401 由 {calls['n']} 处构造（应为同一处、恰好一次）"


#: A5 的排除项（§10.5）：`Date` / `Content-Length` / `X-Request-ID` 天然不同；
#: `Set-Cookie` 的差异在 §13.3 已认定合法，因此不参与比对。
_A5_EXCLUDED_HEADERS = {"date", "content-length", "x-request-id", "set-cookie"}


class _HeaderPairs:
    """最小头对象：**只**提供 `multi_items()` —— 被测函数唯一依赖的接口。

    刻意不用 `starlette.datastructures.Headers`：它没有 `multi_items()`，
    而 `httpx2.Headers.items()` 会把同名多值**合并**成 `"1, 2"`（已实测，
    见 `_comparable_headers` 的说明）。用真类造样本会掩盖这个陷阱。
    """

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._pairs = pairs

    def multi_items(self) -> list[tuple[str, str]]:
        return list(self._pairs)


def _comparable_headers(resp) -> list[tuple[str, str]]:
    """排除项之外的**全部**（名称, 值）对照项；**同名多值各占一项**。

    三个刻意的选择，各对应一种会退化成假绿的写法：

    - 用 `multi_items()`，而不是 `{name.lower() for name in resp.headers}` 或
      `dict(resp.headers)`：后两者会把同名的多个头**塌成一项**。更隐蔽的是
      `httpx2.Headers.items()` —— 它明确按"`key: 1, 2`"把重复头**合并**（本仓库
      实测），所以"某条路径多塞一个 `WWW-Authenticate`、或第二个 `Set-Cookie`"
      用 `items()` 永远测不出来，而那正是 A5 要抓的形态。
    - **比到值**：只比名字时，"同名但值不同"（`Content-Type: application/json`
      vs `text/plain`）不会红。
    - 排序后再比较：头顺序由框架决定、与安全语义无关，按原始顺序比会变成
      "升一次 Starlette 就红"的脆弱断言。
    """
    return sorted(
        (name.lower(), value)
        for name, value in resp.headers.multi_items()
        if name.lower() not in _A5_EXCLUDED_HEADERS
    )


def test_a5_failure_paths_expose_the_same_response_headers(api_client):
    """§10.5 的 A5：两条失败路径的响应头**名称与值逐对相同**（排除项之外）。

    先做三层自检，再做真实比对 —— 否则这条用例很容易是一个"永远绿"的空断言：

    ① 提取器**保留同名多值**：造两个 `X-Dup`。若有人把实现改回 `set` / `dict` /
       `items()`，这一层立刻红；
    ② 提取器**真的比较值**：同名不同值必须判为不等，否则"只比名字"的退化实现
       也能通过；
    ③ 真实响应的对照项**非空**，且响应头对象确实提供 `multi_items()`
       （否则接口变了以后会静默退化成"比合并后的值"）。
    """
    duplicated = SimpleNamespace(headers=_HeaderPairs([("x-dup", "1"), ("x-dup", "2")]))
    assert len(_comparable_headers(duplicated)) == 2, "同名多值被塌成一项：应使用 multi_items()"

    same_names_different_values = SimpleNamespace(
        headers=_HeaderPairs([("content-type", "application/json"), ("x-a", "1")])
    )
    other_value = SimpleNamespace(
        headers=_HeaderPairs([("content-type", "text/plain"), ("x-a", "1")])
    )
    assert _comparable_headers(same_names_different_values) != _comparable_headers(other_value), (
        "比较必须包含值，不能只比名称"
    )

    email = _email("a5")
    assert _register(api_client, email).status_code == 201

    wrong_password = _login(api_client, email, PASSWORD + "-wrong")
    unknown_email = _login(api_client, _email("nobody"), PASSWORD + "-wrong")

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert hasattr(wrong_password.headers, "multi_items"), (
        "响应头对象必须提供 multi_items()：items() 会把同名多值合并成 '1, 2'"
    )
    observed = _comparable_headers(wrong_password)
    assert observed, "排除项之外一个头都没剩下，这条断言会失去区分力"
    assert observed == _comparable_headers(unknown_email)
    assert "set-cookie" not in wrong_password.headers
    assert "set-cookie" not in unknown_email.headers


#: 文本格式里 `request_id` 的位置 —— 对应 `app/core/logging.py` 的
#: `TEXT_FORMAT = "%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s"`
_TEXT_REQUEST_ID = re.compile(r"^\d{2}:\d{2}:\d{2} \w+\s+\[([^\]]+)\]")


def _request_ids_in(lines: list[str], fmt: str) -> list[str]:
    """从**生产格式**的实际输出行里取 `request_id`；解析不了的行（异常堆栈续行等）跳过。"""
    ids: list[str] = []
    for line in lines:
        if fmt == "json":
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and "request_id" in payload:
                ids.append(str(payload["request_id"]))
            continue
        match = _TEXT_REQUEST_ID.match(line)
        if match:
            ids.append(match.group(1))
    return ids


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("scenario", ["unknown_email", "wrong_password"])
def test_a4_request_id_agrees_across_body_header_and_production_log_output(
    api_client, monkeypatch, scenario, fmt
):
    """§10.5 的 A4：响应体、响应头、**生产日志的实际格式化输出**三处同一个 `request_id`。

    ## 为什么不再自己挂 handler（上一版的做法已废弃）

    上一版用测试自建的 `logging.Handler` + 手工 `addFilter(RequestIdFilter())` 取证，
    那证明的是"我自己挂的过滤器能写出 `request_id`"，**不是**"生产链路会输出它"：
    `setup_logging()` 哪天漏挂 `RequestIdFilter`、或改了格式串，那条用例照样绿。

    这里直接调用**生产函数** `setup_logging()` —— `create_app()` 用的就是它 ——
    只把 `sys.stdout` 换成 `StringIO`（`StreamHandler` 在构造时绑定该流）。
    于是被解析的文本就是生产环境会写出去的那一行：过滤器顺序（先脱敏、再补
    `request_id`）、formatter、格式串全部是生产的那套。

    ## 两条失败路径 × 两种格式

    未知账号与错密码走不同分支（`dummy_verify` vs `verify_password`，前者不查库），
    只测一条时"另一条路径没带 `request_id`"测不出来；`log_format` 是配置项
    （`text` / `json`），只测一种等于只验一半配置。
    """
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level

    email = _email("a4")
    assert _register(api_client, email).status_code == 201

    try:
        setup_logging("DEBUG", fmt)
        login_email = email if scenario == "wrong_password" else _email("ghost")
        resp = _login(api_client, login_email, PASSWORD + "-wrong")
    finally:
        root.handlers.clear()
        root.handlers.extend(saved_handlers)
        root.setLevel(saved_level)

    assert resp.status_code == 401
    request_id = _error(resp)["request_id"]
    assert request_id and request_id != "-", "响应体里的 request_id 不能是占位值"
    assert resp.headers["x-request-id"] == request_id

    output = buffer.getvalue()
    lines = [line for line in output.splitlines() if line.strip()]
    assert lines, "阳性对照：生产 handler 必须真的写出日志（否则下面的断言在空集上恒真）"
    assert "auth.login.failure" in output, "阳性对照：这段输出必须来自本次失败的登录请求"

    # `-` 是"不在请求上下文里"（例如 httpx 自己那条 `HTTP Request:`），它不是竞争值；
    # 但除了它之外，出现的每一个 id 都必须是本次请求的 id —— 不放过"别的请求的 id"。
    logged = [value for value in _request_ids_in(lines, fmt) if value != "-"]
    assert logged, f"没从 {fmt} 输出里解析出任何 request_id：{lines[:3]}"
    assert set(logged) == {request_id}, f"{fmt} 输出里混入了别的 request_id：{sorted(set(logged))}"


def test_failed_login_creates_no_session(api_client, db_session):
    email = _email("nosession")
    assert _register(api_client, email).status_code == 201
    before = db_session.execute(select(func.count()).select_from(AuthSession)).scalar_one()

    assert _login(api_client, email, PASSWORD + "-wrong").status_code == 401
    assert _login(api_client, _email("nobody"), PASSWORD).status_code == 401

    after = db_session.execute(select(func.count()).select_from(AuthSession)).scalar_one()
    assert after == before


# ---------------------------------------------------------------------------
# 日志与脱敏
# ---------------------------------------------------------------------------


def test_logs_never_contain_password_raw_token_or_full_email(api_client, caplog):
    """按**值**断言，并且先做阳性对照 —— 否则"抓不到日志"会伪装成"没有泄漏"。"""
    caplog.set_level(logging.DEBUG)
    email = _email("logcheck")

    with caplog.at_level(logging.DEBUG):
        resp = _register(api_client, email)
        assert resp.status_code == 201
        raw_token = _cookie(resp)[0].split("=", 1)[1]
        assert _login(api_client, email).status_code == 200
        assert _login(api_client, email, PASSWORD + "-wrong").status_code == 401

    text = caplog.text
    # 阳性对照：确认确实抓到了本模块的日志。
    # 2026-10-28（T9）起，登录成功/失败改为结构化事件（§12），
    # 因此这里断言事件名而不是旧的自然语言句子 —— 对照的意义不变：
    # 先证明"日志抓到了"，再证明"抓到的日志里没有秘密"。
    assert "account registered" in text
    assert "auth.login.failure" in text

    assert PASSWORD not in text
    assert raw_token not in text
    assert email not in text, "日志不得出现完整邮箱（§12.1：只允许哈希指纹）"
    assert email.split("@")[0] not in text


# ---------------------------------------------------------------------------
# 路由形状 / 范围
# ---------------------------------------------------------------------------


def test_session_cookie_name_derives_from_cookie_secure():
    """名字与 `Secure` 由同一个布尔量派生，二者不可能不一致（§9.1 / D24）。"""
    assert session_cookie_name(secure=False) == "wm_session"
    assert session_cookie_name(secure=True) == "__Host-wm_session"


def test_openapi_exposes_only_the_endpoints_of_landed_stages(api_client):
    """端点清单是阶段边界的硬证据。

    已落地：T4 的 `register` / `login`、T8a 的 `csrf`、T7 的 `me` /
    `GET sessions`、T8b 的 `logout` / `DELETE sessions/{id}` / `password`，
    以及 Phase 19 的 `capabilities` 与找回密码 / 邮箱验证四个端点。
    删号与导出挂在 `/me`，不在这里。这条断言的作用是让任何"顺手新增的端点"
    在 CI 里红掉 —— 端点清单必须是显式决定，而不是自然增长。
    """
    paths = api_client.get("/openapi.json").json()["paths"]
    auth_paths = {path: sorted(item) for path, item in paths.items() if "/auth/" in path}

    assert auth_paths == {
        "/api/v1/auth/register": ["post"],
        "/api/v1/auth/login": ["post"],
        "/api/v1/auth/csrf": ["get"],
        "/api/v1/auth/logout": ["post"],
        "/api/v1/auth/me": ["get"],
        "/api/v1/auth/password": ["post"],
        "/api/v1/auth/sessions": ["get"],
        "/api/v1/auth/sessions/{session_id}": ["delete"],
        # Phase 19：找回密码 / 邮箱验证（Fake 邮件闭环；真实发信另行授权）
        "/api/v1/auth/capabilities": ["get"],
        "/api/v1/auth/password-reset/request": ["post"],
        "/api/v1/auth/password-reset/confirm": ["post"],
        "/api/v1/auth/email/verify/request": ["post"],
        "/api/v1/auth/email/verify/confirm": ["post"],
    }


def test_auth_routes_do_not_statuscode_500_when_database_is_unconfigured():
    """未配置数据库时认证路由应是 503（`DatabaseUnavailable`），而不是 500。"""
    from app.main import create_app
    from fastapi.testclient import TestClient

    with TestClient(create_app()) as client:
        resp = client.post(
            f"{BASE}/register",
            json={"email": "a@example.com", "password": PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 503, resp.text
    assert _error(resp)["code"] == "database_unavailable"
