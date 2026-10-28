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

import json
import logging
import uuid

import pytest
from app.api.cookies import session_cookie_name
from app.core.errors import AppError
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
    assert body["error"]["details"]["min_length"] == 12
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
    `GET sessions`、T8b 的 `logout` / `DELETE sessions/{id}` / `password`。
    **不在**清单里的 `forgot-password` / `reset-password` / `verify-email`
    （都需要邮件通道）与 `delete-account`（§19）—— 这条断言的作用就是让
    "顺手提前实现"在 CI 里红掉。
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
