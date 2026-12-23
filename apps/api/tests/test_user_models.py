"""个人模型（BYOK）的验收测试。

## 这组测试在钉什么

1. **隔离**：A 读不到、改不了、删不掉、也测不了 B 的配置；伪造 id 与"不存在"同形。
2. **密钥**：库里只有密文；响应、异常、测试结果都不含明文；换 Key 会作废旧结论。
3. **边界**：主密钥缺失时保存与调用都拒绝（不降级明文）；停用的配置不会偷偷改用
   公共付费 Key。
4. **测试连接**：只有在用户点击时才发一次请求；文本通过 ≠ 视觉已验证。

不触网：`OpenAiCompatibleProvider` 被换成脚本化桩，能断言"实际用的是哪个 Key"。
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import UTC, datetime
from typing import ClassVar

import pytest
from app.core.config import Settings
from app.llm import Capability, ModelInfo
from app.llm.errors import LlmAuthError, LlmTimeout
from app.llm.types import ProviderResponse
from app.services import model_routing, user_model_service
from sqlalchemy import text
from sqlalchemy.orm import Session as DbSession

MODELS = "/api/v1/models"
ADMIN = "/api/v1/admin"
AUTH = "/api/v1/auth"
ORIGIN = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
SECRET = "sk-personal-key-0123456789"


# ---------------------------------------------------------------------------
# 桩适配器
# ---------------------------------------------------------------------------


class _StubProvider:
    """脚本化的 OpenAI 兼容替代品：记录构造参数，按剧本回包或抛错。"""

    captured: ClassVar[list[dict[str, object]]] = []
    script: ClassVar[dict[str, object]] = {"kind": "ok"}
    vision_payload: ClassVar[dict[str, object]] = {
        "name": None,
        "category": "unknown",
        "color": None,
        "uncertain": [],
        "notes": [],
    }

    def __init__(self, **kwargs: object) -> None:
        _StubProvider.captured.append(kwargs)
        self._vision = bool(kwargs.get("vision"))
        self.info = ModelInfo(
            provider="stub",
            model=str(kwargs.get("model", "stub")),
            capabilities=frozenset(
                {Capability.text, Capability.structured_output}
                | ({Capability.vision} if self._vision else set())
            ),
            fake=False,
        )

    def complete(self, request, budget):
        return self._reply()

    def complete_vision(self, request, budget):
        self._maybe_raise()
        return ProviderResponse(
            text=json.dumps(self.vision_payload), model=self.info.model, usage=None
        )

    def _maybe_raise(self) -> None:
        kind = _StubProvider.script.get("kind")
        if kind == "auth":
            raise LlmAuthError("model provider rejected the credentials (status=401)")
        if kind == "timeout":
            raise LlmTimeout("model provider timed out")

    def _reply(self) -> ProviderResponse:
        self._maybe_raise()
        return ProviderResponse(text='{"answer": "ok"}', model=self.info.model, usage=None)

    def close(self) -> None:
        return


@pytest.fixture(autouse=True)
def _stub_provider(monkeypatch: pytest.MonkeyPatch):
    _StubProvider.captured = []
    _StubProvider.script = {"kind": "ok"}
    monkeypatch.setattr(user_model_service, "OpenAiCompatibleProvider", _StubProvider)
    yield
    _StubProvider.captured = []


@pytest.fixture
def master_key(monkeypatch: pytest.MonkeyPatch) -> str:
    value = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("MODEL_KEY_MASTER_SECRET", value)
    return value


@pytest.fixture
def clients(db_session: DbSession, monkeypatch: pytest.MonkeyPatch):
    """两个共享同一事务的独立客户端（各自 Cookie 罐），关掉开发身份。"""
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


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _email(prefix: str = "byok") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{AUTH}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN,
    )


def _csrf(client) -> str:
    resp = client.get(f"{AUTH}/csrf")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _headers(client) -> dict[str, str]:
    return {**ORIGIN, "X-CSRF-Token": _csrf(client)}


def _error(resp) -> dict:
    return resp.json()["error"]


def _provider_and_model(db_session: DbSession) -> tuple[int, str]:
    row = db_session.execute(
        text("select id from model_providers where slug = 'deepseek'")
    ).scalar_one()
    model = db_session.execute(
        text(
            "select model_key from model_catalog "
            "where provider_id = :p and enabled and not supports_vision "
            "order by id limit 1"
        ),
        {"p": row},
    ).scalar_one()
    return row, model


def _declare_vision(db_session: DbSession, provider_id: int, model_key: str) -> None:
    """把目录里的这个模型标成"支持图片"（模拟管理员在后台打开）。"""
    db_session.execute(
        text(
            "update model_catalog set supports_vision = true "
            "where provider_id = :p and model_key = :m"
        ),
        {"p": provider_id, "m": model_key},
    )
    db_session.flush()


def _create(client, provider_id: int, model_key: str, **overrides: object):
    body = {
        "provider_id": provider_id,
        "model_key": model_key,
        "display_name": f"我的-{uuid.uuid4().hex[:6]}",
        "api_key": SECRET,
        **overrides,
    }
    return client.post(f"{MODELS}/configs", json=body, headers=_headers(client))


def _select(client, *, text_side: dict | None = None, vision_side: dict | None = None):
    body = {
        "text": text_side or {"source": "none", "config_id": None},
        "vision": vision_side or {"source": "none", "config_id": None},
    }
    return client.put(f"{MODELS}/selection", json=body, headers=_headers(client))


def test_free_outfit_uses_selected_owned_model_and_only_style_weather(
    clients, db_session, master_key, monkeypatch
):
    prompts: list[dict] = []

    class OutfitProvider(_StubProvider):
        def complete(self, request, budget):
            prompts.append(json.loads(request.prompt))
            return ProviderResponse(
                text=json.dumps({
                    "name": "复古旅行",
                    "reason": "防雨外套适合潮湿的天气。",
                    "pieces": [
                        {"category": "dress", "name": "橄榄绿灯芯绒连衣裙"},
                        {"category": "shoes", "name": "橡胶底短靴"},
                        {"category": "outerwear", "name": "蜡棉防雨夹克"},
                    ],
                }),
                model=self.info.model,
                usage=None,
            )

    model_routing.reset()
    monkeypatch.setattr(model_routing, "OpenAiCompatibleProvider", OutfitProvider)
    monkeypatch.setenv("PRIVACY_MODE", "hybrid")
    first, second = clients
    assert _register(first).status_code == 201
    assert _register(second).status_code == 201
    provider_id, model = _provider_and_model(db_session)
    config = _create(first, provider_id, model)
    assert config.status_code == 201
    config_id = config.json()["id"]
    headers = _headers(first)
    assert first.put(
        "/api/v1/preferences", json={"style": ["复古"], "avoid": ["高跟鞋"]}, headers=headers
    ).status_code == 200

    now = datetime.now(UTC)
    payload = {
        "config_id": config_id,
        "worn_on": now.date().isoformat(),
        "occasion": "travel",
        "style": "适合走路",
        "weather": {
            "temperature": 12, "code": 63, "observed_at": int(now.timestamp()),
            "utc_offset_minutes": 0,
        },
    }
    path = "/api/v1/recommendations/free"
    assert second.post(path, json=payload, headers=_headers(second)).status_code == 404
    assert first.post(path, json=payload, headers=ORIGIN).status_code == 403
    assert not prompts

    response = first.post(path, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["look"]["pieces"][0]["name"] == "橄榄绿灯芯绒连衣裙"
    assert response.json()["weather_used"] is True
    assert _StubProvider.captured[-1]["api_key"] == SECRET
    assert SECRET not in response.text
    assert len(prompts) == 1
    assert prompts[0]["style"] == "适合走路"
    assert {tag["label"] for tag in prompts[0]["preferences"]} == {"复古", "高跟鞋"}
    assert prompts[0]["weather"]["temperature"] == 12
    assert set(prompts[0]) == {"occasion", "style", "preferences", "weather"}
    assert "observed_at" not in prompts[0]["weather"]

    payload.update(worn_on="2020-01-01", use_preferences=False)
    response = first.post(path, json=payload, headers=headers)
    assert response.status_code == 200
    assert response.json()["weather_used"] is False
    assert prompts[-1]["preferences"] == []
    assert prompts[-1]["weather"] is None


# ---------------------------------------------------------------------------
# 授权形状
# ---------------------------------------------------------------------------


def test_unauthenticated_models_endpoints_are_401(clients):
    guest, _ = clients
    assert guest.get(MODELS).status_code == 401
    assert guest.post(f"{MODELS}/configs", json={}, headers=ORIGIN).status_code == 401
    assert guest.put(f"{MODELS}/selection", json={}, headers=ORIGIN).status_code == 401


def test_user_cannot_touch_admin_catalog(clients, db_session):
    user, _ = clients
    _register(user)
    assert user.get(f"{ADMIN}/model-providers").status_code == 403
    assert user.post(
        f"{ADMIN}/model-providers",
        json={"slug": "evil", "display_name": "x", "base_url": "https://evil.test/v1"},
        headers=_headers(user),
    ).status_code == 403


# ---------------------------------------------------------------------------
# 密钥
# ---------------------------------------------------------------------------


def test_create_stores_ciphertext_only(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)

    resp = _create(user, provider_id, model_key)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["key_configured"] is True
    assert "api_key" not in body and SECRET not in resp.text

    ciphertext = db_session.execute(
        text("select secret_ciphertext from user_model_configs where id = :i"),
        {"i": body["id"]},
    ).scalar_one()
    assert isinstance(ciphertext, bytes)
    assert SECRET.encode() not in ciphertext

    # 能解回来，且解出来的就是用户填的那一个
    config = db_session.get(user_model_service.UserModelConfig, body["id"])
    assert user_model_service.decrypt_key(Settings(_env_file=None, model_key_master_secret=master_key), config) == SECRET


def test_ciphertext_cannot_be_replayed_to_another_user(clients, db_session, master_key):
    """把 A 的密文搬到 B 的配置行上，解密必须失败（AAD 绑定 user_id）。"""
    from app.core.model_key_crypto import ModelKeyBox, ModelKeyDecryptError

    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    ciphertext = db_session.execute(
        text("select secret_ciphertext from user_model_configs where id = :i"),
        {"i": config_id},
    ).scalar_one()

    box = ModelKeyBox(master_key)
    with pytest.raises(ModelKeyDecryptError):
        box.decrypt(ciphertext, user_id=999999)


def test_missing_master_key_blocks_saving(clients, db_session, monkeypatch):
    monkeypatch.delenv("MODEL_KEY_MASTER_SECRET", raising=False)
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)

    resp = _create(user, provider_id, model_key)
    assert resp.status_code == 503, resp.text
    assert _error(resp)["code"] == "model_keys_unavailable"

    overview = user.get(MODELS).json()
    assert overview["personal_keys_enabled"] is False
    assert overview["configs"] == []


# ---------------------------------------------------------------------------
# 隔离
# ---------------------------------------------------------------------------


def test_other_user_cannot_read_modify_delete_or_test(clients, db_session, master_key):
    alice, bob = clients
    _register(alice)
    _register(bob)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(alice, provider_id, model_key).json()["id"]

    assert bob.get(MODELS).json()["configs"] == []
    # 别人的 id 与不存在的 id 必须同形（都是 404）
    assert bob.patch(
        f"{MODELS}/configs/{config_id}", json={"display_name": "抢"}, headers=_headers(bob)
    ).status_code == 404
    assert bob.delete(f"{MODELS}/configs/{config_id}", headers=_headers(bob)).status_code == 404
    assert bob.post(
        f"{MODELS}/configs/{config_id}/test", json={}, headers=_headers(bob)
    ).status_code == 404
    assert bob.post(
        f"{MODELS}/configs/999999/test", json={}, headers=_headers(bob)
    ).status_code == 404

    # alice 的配置没有被改动
    assert alice.get(MODELS).json()["configs"][0]["display_name"] != "抢"


def test_selection_rejects_another_users_config(clients, db_session, master_key):
    alice, bob = clients
    _register(alice)
    _register(bob)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(alice, provider_id, model_key).json()["id"]

    resp = _select(bob, text_side={"source": "personal", "config_id": config_id})
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# 更新 / 删除
# ---------------------------------------------------------------------------


def test_blank_key_keeps_the_secret_and_new_key_replaces_it(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    _declare_vision(db_session, provider_id, model_key)
    config_id = _create(user, provider_id, model_key).json()["id"]

    # 先"验证过视觉"，用来检查换 Key 后结论是否作废
    assert user.post(
        f"{MODELS}/configs/{config_id}/test-vision",
        files={"file": ("a.png", _png(), "image/png")},
        headers=_headers(user),
    ).status_code == 200
    assert user.get(MODELS).json()["configs"][0]["vision_verified"] is True

    settings = Settings(_env_file=None, model_key_master_secret=master_key)
    config = db_session.get(user_model_service.UserModelConfig, config_id)
    before = config.secret_ciphertext

    # 空白 = 保留
    resp = user.patch(
        f"{MODELS}/configs/{config_id}", json={"api_key": "   "}, headers=_headers(user)
    )
    assert resp.status_code == 200
    db_session.expire_all()
    config = db_session.get(user_model_service.UserModelConfig, config_id)
    assert config.secret_ciphertext == before
    assert user_model_service.decrypt_key(settings, config) == SECRET

    # 新 Key = 替换，并作废"视觉已验证"
    new_secret = SECRET + "-rotated"
    resp = user.patch(
        f"{MODELS}/configs/{config_id}", json={"api_key": new_secret}, headers=_headers(user)
    )
    assert resp.status_code == 200
    db_session.expire_all()
    config = db_session.get(user_model_service.UserModelConfig, config_id)
    assert user_model_service.decrypt_key(settings, config) == new_secret
    assert config.vision_verified is False


def test_delete_removes_secret_and_clears_selection(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    assert _select(
        user, text_side={"source": "personal", "config_id": config_id}
    ).status_code == 200

    assert user.delete(f"{MODELS}/configs/{config_id}", headers=_headers(user)).status_code == 204

    rows = db_session.execute(
        text("select count(*) from user_model_configs where id = :i"), {"i": config_id}
    ).scalar_one()
    assert rows == 0
    overview = user.get(MODELS).json()
    assert overview["selection"]["text"]["source"] == "none"


def test_disabled_config_cannot_be_selected(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    assert user.patch(
        f"{MODELS}/configs/{config_id}", json={"enabled": False}, headers=_headers(user)
    ).status_code == 200

    resp = _select(user, text_side={"source": "personal", "config_id": config_id})
    assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# 测试连接
# ---------------------------------------------------------------------------


def test_test_connection_uses_the_users_own_key(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    _StubProvider.captured = []

    resp = user.post(f"{MODELS}/configs/{config_id}/test", json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["vision_verified"] is False  # 文本测试不改变视觉结论
    assert "api_key" not in body and SECRET not in resp.text

    # 真的把这个用户解密出来的 Key 交给了适配器
    assert _StubProvider.captured
    assert _StubProvider.captured[-1]["api_key"] == SECRET
    assert _StubProvider.captured[-1]["base_url"] == "https://api.deepseek.com/v1"


def test_wrong_key_is_reported_as_auth_failed_without_leaking(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    _StubProvider.script = {"kind": "auth"}

    resp = user.post(f"{MODELS}/configs/{config_id}/test", json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error_class"] == "auth_failed"
    assert SECRET not in resp.text
    assert user.get(MODELS).json()["configs"][0]["last_test_status"] == "failed"


def test_timeout_is_reported_as_timeout(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    _StubProvider.script = {"kind": "timeout"}

    body = user.post(
        f"{MODELS}/configs/{config_id}/test", json={}, headers=_headers(user)
    ).json()
    assert body["status"] == "failed"
    assert body["error_class"] == "timeout"


def test_vision_test_marks_verified_and_failure_keeps_it_false(clients, db_session, master_key):
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    _declare_vision(db_session, provider_id, model_key)
    config_id = _create(user, provider_id, model_key).json()["id"]

    ok = user.post(
        f"{MODELS}/configs/{config_id}/test-vision",
        files={"file": ("a.png", _png(), "image/png")},
        headers=_headers(user),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["vision_verified"] is True

    _StubProvider.script = {"kind": "auth"}
    bad = user.post(
        f"{MODELS}/configs/{config_id}/test-vision",
        files={"file": ("a.png", _png(), "image/png")},
        headers=_headers(user),
    )
    assert bad.status_code == 200
    assert bad.json()["vision_verified"] is False


def test_vision_test_requires_a_catalog_vision_declaration(clients, db_session, master_key):
    """目录没声明支持图片时，不该让用户花一次请求去试。"""
    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]

    resp = user.post(
        f"{MODELS}/configs/{config_id}/test-vision",
        files={"file": ("a.png", _png(), "image/png")},
        headers=_headers(user),
    )
    assert resp.status_code == 409
    assert _error(resp)["code"] == "model_config_conflict"


# ---------------------------------------------------------------------------
# 选择与降级
# ---------------------------------------------------------------------------


def test_public_selection_requires_server_configuration(clients, db_session, master_key, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "online")
    monkeypatch.delenv("ONLINE_MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("ONLINE_MODEL_NAME", raising=False)
    monkeypatch.delenv("ONLINE_MODEL_API_KEY", raising=False)
    user, _ = clients
    _register(user)

    resp = _select(user, text_side={"source": "public", "config_id": None})
    assert resp.status_code == 409, resp.text


def test_personal_failure_never_falls_back_to_public(clients, db_session, master_key, monkeypatch):
    """选了个人配置，就把"个人配置不可用"如实交出去，不借公共 Key 完成这次请求。"""
    from app.llm import reset_llm_client
    from app.services import model_routing

    # 公共模型"看起来是配好的"，用来证明没有偷偷用上它
    monkeypatch.setenv("LLM_PROVIDER", "online")
    monkeypatch.setenv("ONLINE_MODEL_BASE_URL", "https://public.example.test/v1")
    monkeypatch.setenv("ONLINE_MODEL_NAME", "public-model")
    monkeypatch.setenv("ONLINE_MODEL_API_KEY", "public-key")
    reset_llm_client()

    user, _ = clients
    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    config_id = _create(user, provider_id, model_key).json()["id"]
    assert _select(
        user,
        text_side={"source": "personal", "config_id": config_id},
        vision_side={"source": "personal", "config_id": config_id},
    ).status_code == 200

    # 端点被管理员停用 → 个人配置不可用
    db_session.execute(
        text("update model_providers set enabled = false where id = :p"), {"p": provider_id}
    )
    db_session.flush()
    model_routing.reset()

    capability = user.get("/api/v1/drafts/capability").json()
    assert capability["available"] is False
    reset_llm_client()


# ---------------------------------------------------------------------------
# 管理目录
# ---------------------------------------------------------------------------


def test_admin_catalog_crud_round_trip(clients, db_session, master_key):
    admin, user = clients
    email = _email("adm")
    _register(admin, email)
    from app.models import AuthIdentity, User

    identity = (
        db_session.query(AuthIdentity).filter(AuthIdentity.subject == email).one_or_none()
    )
    db_session.get(User, identity.user_id).role = "admin"
    db_session.flush()

    bad = admin.post(
        f"{ADMIN}/model-providers",
        json={
            "slug": "evil",
            "display_name": "x",
            "base_url": "http://u:p@host/v1",
            "confirm_password": PASSWORD,
        },
        headers=_headers(admin),
    )
    assert bad.status_code == 409
    assert _error(bad)["code"] == "admin_operation_conflict"
    assert "u:p" not in bad.text

    created = admin.post(
        f"{ADMIN}/model-providers",
        json={
            "slug": "local-gw",
            "display_name": "本地网关",
            "base_url": "https://gw.example.test/v1",
            "confirm_password": PASSWORD,
        },
        headers=_headers(admin),
    )
    assert created.status_code == 201, created.text
    provider_id = created.json()["id"]

    updated = admin.put(
        f"{ADMIN}/model-providers/{provider_id}",
        json={
            "models": [
                {"model_key": "gw-chat", "display_name": "网关对话", "supports_vision": True}
            ],
            "confirm_password": PASSWORD,
        },
        headers=_headers(admin),
    )
    assert updated.status_code == 200, updated.text
    assert [m["model_key"] for m in updated.json()["models"]] == ["gw-chat"]

    # 用户能在目录里看到这个端点（目录是公开可选的，密钥才是私人的）
    _register(user)
    providers = {p["slug"]: p for p in user.get(MODELS).json()["providers"]}
    assert "local-gw" in providers
    assert providers["local-gw"]["models"][0]["supports_vision"] is True


def test_admin_catalog_never_exposes_user_configs(clients, db_session, master_key):
    admin, user = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    from app.models import AuthIdentity, User

    identity = (
        db_session.query(AuthIdentity).filter(AuthIdentity.subject == admin_email).one_or_none()
    )
    db_session.get(User, identity.user_id).role = "admin"
    db_session.flush()

    _register(user)
    provider_id, model_key = _provider_and_model(db_session)
    _create(user, provider_id, model_key)

    body = admin.get(f"{ADMIN}/model-providers", headers=_headers(admin))
    assert body.status_code == 200
    assert SECRET not in body.text
    assert "user_model" not in body.text
    # 管理端也没有"列出用户配置"的端点
    assert admin.get(f"{ADMIN}/user-model-configs").status_code == 404


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()
