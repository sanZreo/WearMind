"""BYOK 启用前安全收口的针对性测试。

## 这组测试在钉什么

1. **地址锁**：已被个人配置引用的供应商不能原地改 `base_url`（409）；
   解除引用后恢复可改；错误消息里**不出现**新地址。
2. **HTTPS 闸门**：HTTP 端点登记时就必须标记 `is_local_service`；
   绕过登记规则的历史数据（库里直接是 HTTP 且未标记）在绑 Key 时同样被拒。
3. **重定向不泄漏**：307 不会产生第二个请求，Authorization 只到配置地址。
4. **目录审计**：create/update 写 `model_provider.*` 审计（操作者/slug/结果），
   不含 base_url；错误密码落 `denied`。

不触网：重定向测试用本机回环 HTTP 服务器，不出站。
"""

from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest
from app.llm import LlmError, TextRequest, TimeBudget
from app.llm.providers.openai_compat import OpenAiCompatibleProvider
from sqlalchemy import text
from sqlalchemy.orm import Session as DbSession

ADMIN = "/api/v1/admin"
AUTH = "/api/v1/auth"
MODELS = "/api/v1/models"
ORIGIN = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
SECRET = "sk-target-lock-probe-key"


# ---------------------------------------------------------------------------
# 基建（与 test_user_models 同一套形状）
# ---------------------------------------------------------------------------


@pytest.fixture
def clients(db_session: DbSession, monkeypatch: pytest.MonkeyPatch):
    from app.api.deps import get_db_session
    from app.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")

    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session
    with TestClient(app) as first, TestClient(app) as second:
        yield first, second
    app.dependency_overrides.clear()


@pytest.fixture
def master_key(monkeypatch: pytest.MonkeyPatch) -> str:
    import base64
    import os

    value = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("MODEL_KEY_MASTER_SECRET", value)
    return value


@pytest.fixture
def admin(clients, db_session: DbSession):
    """第一个客户端提升为管理员（带密码身份，密码确认可用）。"""
    from app.models import AuthIdentity, User

    client, _ = clients
    email = _email("lock-adm")
    resp = client.post(
        f"{AUTH}/register", json={"email": email, "password": PASSWORD}, headers=ORIGIN
    )
    assert resp.status_code in (200, 201), resp.text
    identity = db_session.query(AuthIdentity).filter(AuthIdentity.subject == email).one()
    db_session.get(User, identity.user_id).role = "admin"
    db_session.flush()
    return client


def _email(prefix: str = "lock") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _csrf(client) -> str:
    resp = client.get(f"{AUTH}/csrf")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _headers(client) -> dict[str, str]:
    return {**ORIGIN, "X-CSRF-Token": _csrf(client)}


def _register(client):
    return client.post(
        f"{AUTH}/register",
        json={"email": _email(), "password": PASSWORD},
        headers=ORIGIN,
    )


def _create_provider(client, *, slug: str, base_url: str, confirm: str = PASSWORD, **extra):
    body = {
        "slug": slug,
        "display_name": slug,
        "base_url": base_url,
        "confirm_password": confirm,
        **extra,
    }
    return client.post(f"{ADMIN}/model-providers", json=body, headers=_headers(client))


def _update_provider(client, provider_id: int, **fields):
    body = {"confirm_password": PASSWORD, **fields}
    return client.put(f"{ADMIN}/model-providers/{provider_id}", json=body, headers=_headers(client))


def _add_model(client, provider_id: int, model_key: str, *, vision: bool = False):
    return _update_provider(
        client,
        provider_id,
        models=[
            {"model_key": model_key, "display_name": model_key, "supports_vision": vision, "enabled": True}
        ],
    )


def _create_config(client, provider_id: int, model_key: str):
    return client.post(
        f"{MODELS}/configs",
        json={
            "provider_id": provider_id,
            "model_key": model_key,
            "display_name": f"我的-{uuid.uuid4().hex[:6]}",
            "api_key": SECRET,
        },
        headers=_headers(client),
    )


def _catalog_entry(db_session: DbSession, provider_id: int) -> str:
    return (
        db_session.execute(
            text(
                "select model_key from model_catalog where provider_id = :p order by id limit 1"
            ),
            {"p": provider_id},
        ).scalar_one()
    )


# ---------------------------------------------------------------------------
# 地址锁
# ---------------------------------------------------------------------------


def test_referenced_provider_rejects_base_url_change(clients, admin, db_session, master_key):
    _, user = clients
    _register(user)

    provider_id = _create_provider(admin, slug="lock-gw", base_url="https://gw-a.example.test/v1").json()["id"]
    _add_model(admin, provider_id, "gw-chat")
    model_key = _catalog_entry(db_session, provider_id)
    _create_config(user, provider_id, model_key).raise_for_status()

    moved = _update_provider(admin, provider_id, base_url="https://gw-b.example.test/v1")
    assert moved.status_code == 409, moved.text
    # 错误消息是给"改地址的人"看的，不是给地址看的
    assert "gw-b.example.test" not in moved.text

    # 模型能力/清单变更不受地址锁影响
    models_ok = _add_model(admin, provider_id, "gw-chat", vision=True)
    assert models_ok.status_code == 200, models_ok.text

    # 用户删除配置（解除引用）后恢复可改
    configs = user.get(MODELS).json()["configs"]
    user.delete(f"{MODELS}/configs/{configs[0]['id']}", headers=_headers(user))
    released = _update_provider(admin, provider_id, base_url="https://gw-b.example.test/v1")
    assert released.status_code == 200, released.text


def test_unreferenced_provider_can_still_change_base_url(clients, admin):
    provider_id = _create_provider(admin, slug="free-gw", base_url="https://c.example.test/v1").json()["id"]
    moved = _update_provider(admin, provider_id, base_url="https://d.example.test/v1")
    assert moved.status_code == 200, moved.text
    assert moved.json()["base_url"] == "https://d.example.test/v1"


# ---------------------------------------------------------------------------
# HTTPS 闸门
# ---------------------------------------------------------------------------


def test_http_provider_requires_local_service_flag(clients, admin):
    cloud = _create_provider(admin, slug="cloud-http", base_url="http://cloud.example.test/v1")
    assert cloud.status_code == 409, cloud.text
    assert "cloud.example.test" not in cloud.text

    local = _create_provider(
        admin, slug="home-ollama", base_url="http://127.0.0.1:11434/v1", is_local_service=True
    )
    assert local.status_code == 201, local.text
    assert local.json()["is_local_service"] is True
    # 本机 HTTP 端点只能登记，不能接受个人 Key
    assert local.json()["allow_personal_key"] is False

    # 显式打开个人 Key 也不行：HTTP 永远不能带个人 Key
    enable_personal = _update_provider(admin, local.json()["id"], allow_personal_key=True)
    assert enable_personal.status_code == 409, enable_personal.text

    # 已标记的本机端点取消标记仍会拒（它还是 HTTP）
    unmark = _update_provider(admin, local.json()["id"], is_local_service=False)
    assert unmark.status_code == 409, unmark.text

    # 改成 HTTPS 之后才允许不带标记
    to_https = _update_provider(
        admin, local.json()["id"], base_url="https://home.example.test/v1", is_local_service=False
    )
    assert to_https.status_code == 200, to_https.text
    assert to_https.json()["is_local_service"] is False
    assert to_https.json()["allow_personal_key"] is False  # 不会被静默打开


def test_referenced_http_provider_cannot_silently_enable_personal_key(
    clients, admin, db_session, master_key
):
    """历史数据：库里的 HTTP 端点仍标着 allow_personal_key=true，运行时必须拒绝。"""
    _, user = clients
    _register(user)
    provider_id = _create_provider(
        admin, slug="legacy-personal", base_url="https://legacy-personal.example.test/v1"
    ).json()["id"]
    _add_model(admin, provider_id, "legacy-chat")
    model_key = _catalog_entry(db_session, provider_id)

    # 模拟旧规则留下的行：HTTP + 本机标记 + 仍然允许个人 Key
    db_session.execute(
        text(
            "update model_providers set base_url = :u, is_local_service = true, "
            "allow_personal_key = true where id = :p"
        ),
        {"u": "http://127.0.0.1:11434/v1", "p": provider_id},
    )
    db_session.flush()

    blocked = _create_config(user, provider_id, model_key)
    assert blocked.status_code == 409, blocked.text
    assert "HTTPS" in blocked.text


def test_plain_http_provider_rejects_personal_key_at_bind_time(
    clients, admin, db_session, master_key
):
    """HTTP 端点（无论是否标记本机服务）都不接受个人 Key。"""
    _, user = clients
    _register(user)

    provider_id = _create_provider(admin, slug="legacy-gw", base_url="https://legacy.example.test/v1").json()["id"]
    _add_model(admin, provider_id, "legacy-chat")
    model_key = _catalog_entry(db_session, provider_id)

    # 模拟"登记规则生效前"的行：HTTP、未标记、允许个人 Key
    db_session.execute(
        text(
            "update model_providers set base_url = :u, is_local_service = false, "
            "allow_personal_key = true where id = :p"
        ),
        {"u": "http://legacy.example.test/v1", "p": provider_id},
    )
    db_session.flush()

    blocked = _create_config(user, provider_id, model_key)
    assert blocked.status_code == 409, blocked.text

    # 历史行的改名/启停不该被这条规则卡住（运行时闸门已保证发不出 Key）
    renamed = _update_provider(admin, provider_id, display_name="旧网关")
    assert renamed.status_code == 200, renamed.text

    # 补上本机服务标记也不放行 —— is_local_service 不是个人 Key 的 HTTP 例外
    db_session.execute(
        text("update model_providers set is_local_service = true where id = :p"),
        {"p": provider_id},
    )
    db_session.flush()
    still_blocked = _create_config(user, provider_id, model_key)
    assert still_blocked.status_code == 409, still_blocked.text
    assert "HTTPS" in still_blocked.text

    # 改成 HTTPS 后才允许绑定
    db_session.execute(
        text("update model_providers set base_url = :u where id = :p"),
        {"u": "https://legacy.example.test/v1", "p": provider_id},
    )
    db_session.flush()
    allowed = _create_config(user, provider_id, model_key)
    assert allowed.status_code == 201, allowed.text


def test_historical_http_config_cannot_test_or_call(clients, admin, db_session, master_key):
    """已存在的个人配置：端点后来变成 HTTP，测试连接与运行调用都必须拒绝。"""
    from app.services import model_routing

    _, user = clients
    _register(user)
    provider_id = _create_provider(admin, slug="hist-gw", base_url="https://hist.example.test/v1").json()["id"]
    _add_model(admin, provider_id, "hist-chat")
    model_key = _catalog_entry(db_session, provider_id)
    config_id = _create_config(user, provider_id, model_key).json()["id"]

    select = user.put(
        f"{MODELS}/selection",
        json={
            "text": {"source": "personal", "config_id": config_id},
            "vision": {"source": "none", "config_id": None},
        },
        headers=_headers(user),
    )
    assert select.status_code == 200, select.text

    # 历史行：地址被改成 HTTP（本机标记仍是 true），配置还在
    db_session.execute(
        text("update model_providers set base_url = :u, is_local_service = true where id = :p"),
        {"u": "http://hist.example.test/v1", "p": provider_id},
    )
    db_session.flush()
    model_routing.reset()

    tested = user.post(f"{MODELS}/configs/{config_id}/test", json={}, headers=_headers(user))
    assert tested.status_code == 409, tested.text
    assert "HTTPS" in tested.text

    # 运行路径：解析阶段就判不可用 → 能力为 false，不发出任何请求
    capability = user.get("/api/v1/drafts/capability").json()
    assert capability["available"] is False


# ---------------------------------------------------------------------------
# 重定向不泄漏
# ---------------------------------------------------------------------------


_OK_PAYLOAD = {
    "model": "m",
    "choices": [{"message": {"role": "assistant", "content": '{"answer":"ok"}'}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class _RedirectHandler(BaseHTTPRequestHandler):
    """/v1/chat/completions → 307 到 /v2/...；第二个端点记录收到的 Authorization。"""

    hits_first: ClassVar[int] = 0
    hits_second: ClassVar[int] = 0
    auth_seen: ClassVar[str | None] = None

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        type(self).auth_seen = self.headers.get("Authorization")
        if self.path.endswith("/v1/chat/completions"):
            type(self).hits_first += 1
            self.send_response(307)
            self.send_header("Location", "/v2/chat/completions")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        type(self).hits_second += 1
        data = json.dumps(_OK_PAYLOAD).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # 安静
        return


def test_redirect_is_never_followed_and_authorization_stays_put():
    _RedirectHandler.hits_first = 0
    _RedirectHandler.hits_second = 0
    _RedirectHandler.auth_seen = None
    server = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = OpenAiCompatibleProvider(
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="sk-redirect-probe-not-real",
            model="m",
            max_response_bytes=65536,
        )
        try:
            # 307 的空响应体在最坏情况下归为"响应不合法"——重点是**它没有被跟随**：
            # 不产生第二个请求，Authorization 只出现在第一个地址上。
            with pytest.raises(LlmError):
                provider.complete(
                    TextRequest(prompt="hi", temperature=0.0, max_output_tokens=8),
                    TimeBudget.starting(total_s=5.0, connect_s=1.0, read_s=2.0),
                )
        finally:
            provider.close()

        # 只打了第一个地址；第二个端点一个请求都没收到，Authorization 没有被转发
        assert _RedirectHandler.hits_first == 1
        assert _RedirectHandler.hits_second == 0
        assert _RedirectHandler.auth_seen == "Bearer sk-redirect-probe-not-real"
    finally:
        server.shutdown()
        server.server_close()


def test_provider_built_client_disables_redirects_and_env_trust():
    provider = OpenAiCompatibleProvider(
        base_url="https://unused.example.test/v1",
        api_key="k",
        model="m",
        max_response_bytes=1024,
    )
    try:
        assert provider._client.follow_redirects is False
        assert provider._client.trust_env is False
    finally:
        provider.close()


# ---------------------------------------------------------------------------
# 目录审计
# ---------------------------------------------------------------------------


def _audit_rows(db_session: DbSession) -> list[tuple[str, str | None, str]]:
    return [
        (row.action, row.target_public_id, row.result)
        for row in db_session.execute(
            text(
                "select action, target_public_id, result from admin_audit_log "
                "where action like 'model_provider%' order by id"
            )
        )
    ]


def test_catalog_changes_are_audited_without_base_url(clients, admin, db_session):
    provider_id = _create_provider(admin, slug="audit-gw", base_url="https://audit-secret-path.example.test/v1").json()["id"]
    _add_model(admin, provider_id, "audit-chat")

    rows = _audit_rows(db_session)
    assert rows[0] == ("model_provider.create", "audit-gw", "ok")
    assert ("model_provider.update", "audit-gw", "ok") in rows
    # 目标是 slug，不是 URL：地址及其路径参数不进审计
    all_text = repr(rows)
    assert "audit-secret-path" not in all_text

    # 管理员可见的审计端点同样不含地址
    listed = admin.get(f"{ADMIN}/audit", headers=_headers(admin))
    assert listed.status_code == 200
    assert "audit-secret-path" not in listed.text


def test_wrong_password_denies_and_audits(clients, admin, db_session):
    denied = admin.post(
        f"{ADMIN}/model-providers",
        json={
            "slug": "deny-gw",
            "display_name": "deny-gw",
            "base_url": "https://deny.example.test/v1",
            "confirm_password": "wrong-password",
        },
        headers=_headers(admin),
    )
    assert denied.status_code == 403, denied.text
    rows = _audit_rows(db_session)
    assert ("model_provider.create", None, "denied") in rows
