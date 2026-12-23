"""识别草稿接口的测试（Phase 9）。

关注的是**契约**而不是算法（算法在 `test_item_draft.py`，编排在 `test_draft_service.py`）：

1. 识别**不创建衣物、不写偏好**；保存必须另走 `POST /items`；
2. 图片只能来自"自己的、未过期的"临时资产；别人的 / 过期的 / 不存在的都是同一个 404；
3. 未配置视觉能力时是 `200 + unavailable`，不是错误 —— 用户还能继续手动填；
4. Fake 结果被标成 `origin=fake`，界面据此显示"测试数据"；
5. 上传复用 Phase 4 的解码/限流/存储链路，响应里不出现存储键与路径。

存储一律指向 `tmp_path`，不写仓库的 `var/uploads`。
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

import pytest
from app.api.deps import get_llm_client_dep, get_vision_llm_client
from app.core.config import Settings
from app.llm import LlmClient
from app.llm.errors import LlmTimeout
from app.llm.providers import FakeProvider, UnconfiguredProvider
from app.llm.types import TokenUsage
from PIL import Image
from sqlalchemy import func, select

from tests.factories import make_user
from tests.llm_stubs import ScriptedProvider

BASE = "/api/v1/drafts"
ITEMS = "/api/v1/items"
PREFS = "/api/v1/preferences"
ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(autouse=True)
def _origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


@pytest.fixture(autouse=True)
def upload_root(tmp_path, monkeypatch):
    """每个用例一个独立存储目录 —— 断言"目录里到底有几个文件"才可靠。"""
    root = tmp_path / "uploads"
    monkeypatch.setenv("UPLOAD_DIR", str(root))
    return root


@pytest.fixture
def use_provider(api_client):
    """把模型依赖换成指定适配器（默认真实视觉、脚本化）。"""

    def apply(provider: object) -> None:
        settings = Settings(
            _env_file=None,
            llm_provider="fake",
            llm_total_timeout_s=30.0,
            llm_connect_timeout_s=3.0,
            llm_read_timeout_s=20.0,
            llm_max_retries=0,
        )
        client = LlmClient(settings, provider=provider)  # type: ignore[arg-type]
        # 识别走**视觉**依赖（Phase 17 起文本/视觉分开解析）。两个都覆盖：
        # 只覆盖文本会让识别悄悄用上真实路由，测试就不再是"脚本化适配器"了。
        api_client.app.dependency_overrides[get_vision_llm_client] = lambda: client
        api_client.app.dependency_overrides[get_llm_client_dep] = lambda: client

    yield apply
    api_client.app.dependency_overrides.pop(get_vision_llm_client, None)
    api_client.app.dependency_overrides.pop(get_llm_client_dep, None)


def _png_bytes(size: tuple[int, int] = (8, 8), color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _upload(api_client, data: bytes | None = None, *, name: str = "photo.png"):
    return api_client.post(
        f"{BASE}/images",
        files={"file": (name, data if data is not None else _png_bytes(), "image/png")},
    )


def _files(root):
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


VALID_DRAFT = (
    '{"name": "白色衬衫", "category": "top", "color": "白色", '
    '"uncertain": [], "notes": ["识别自测试桩"]}'
)


# ---------------------------------------------------------------------------
# 能力
# ---------------------------------------------------------------------------


def test_capability_is_honest_about_missing_vision(api_client, use_provider):
    use_provider(UnconfiguredProvider(provider="online", model="m", reason="未配置"))

    body = api_client.get(f"{BASE}/capability").json()

    assert body["available"] is False
    assert "暂不可识别" in body["reason"]
    assert body["max_asset_bytes"] > 0
    assert body["asset_ttl_hours"] >= 1


def test_capability_flags_the_fake_provider(api_client, use_provider):
    use_provider(FakeProvider())

    body = api_client.get(f"{BASE}/capability").json()

    assert body["available"] is True
    assert body["fake"] is True


def test_capability_refuses_a_provider_without_a_vision_declaration(api_client, use_provider):
    use_provider(ScriptedProvider(vision=False, model="vision-pro-9"))

    body = api_client.get(f"{BASE}/capability").json()

    assert body["available"] is False, "名字里有 vision 不代表能看图"
    assert "视觉能力" in body["reason"]


# ---------------------------------------------------------------------------
# 文本草稿
# ---------------------------------------------------------------------------


def test_text_draft_returns_field_level_confidence(api_client):
    body = api_client.post(
        BASE, json={"description": "白色棉质衬衫"}
    ).json()

    assert body["origin"] == "text"
    assert body["name"] == "白色棉质衬衫"
    assert body["category"] == "top"
    assert body["color"] == "白色"
    assert body["confidence"]["category"] == "uncertain"
    assert body["confidence"]["name"] == "certain"
    assert set(body["uncertain_fields"]) == {"category", "color"}


def test_text_draft_does_not_create_an_item(api_client, db_session, dev_user):
    before = api_client.get(ITEMS).json()["total"]

    body = api_client.post(BASE, json={"description": "灰色针织衫"}).json()

    assert body["name"] == "灰色针织衫"
    assert api_client.get(ITEMS).json()["total"] == before, "草稿不能落库"


def test_text_draft_does_not_touch_preferences(api_client):
    api_client.post(BASE, json={"description": "荧光绿色卫衣"})

    body = api_client.get(PREFS).json()
    assert body["style"] == [] and body["avoid"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"description": ""},
        {"description": "   "},
        {"description": "x" * 201},
        {"description": "白衬衫", "item_id": 1},
        {"description": "白衬衫", "user_id": 1},
    ],
)
def test_text_draft_rejects_bad_payloads(api_client, payload):
    assert api_client.post(BASE, json=payload).status_code == 422


# ---------------------------------------------------------------------------
# 临时资产
# ---------------------------------------------------------------------------


def test_uploading_a_draft_asset_returns_an_expiring_id(api_client, db_session, dev_user, upload_root):
    resp = _upload(api_client)

    assert resp.status_code == 201
    body = resp.json()
    assert body["asset_id"] > 0
    assert body["content_type"] == "image/png"
    assert len(_files(upload_root)) == 1

    # 资产行属于当前用户，且带过期时间
    from app.models import DraftImage

    asset = db_session.get(DraftImage, body["asset_id"])
    assert asset is not None
    assert asset.user_id == dev_user.id
    assert asset.expires_at > datetime.now(UTC)

    # 响应里不出现存储键与路径
    assert "storage_key" not in body
    assert "a" * 32 not in resp.text


def test_draft_asset_rejects_non_images(api_client):
    resp = _upload(api_client, b"not an image at all", name="x.png")

    assert resp.status_code in (415, 422)


def test_expired_assets_are_purged_on_the_next_upload(api_client, db_session, dev_user, upload_root):
    from app.models import DraftImage

    stale = DraftImage(
        user_id=dev_user.id,
        storage_key="f" * 32 + ".jpg",
        content_type="image/jpeg",
        byte_size=10,
        width=8,
        height=8,
        expires_at=datetime.now(UTC) - timedelta(hours=2),
    )
    db_session.add(stale)
    db_session.flush()

    assert _upload(api_client).status_code == 201

    remaining = db_session.execute(
        select(func.count()).select_from(DraftImage).where(DraftImage.id == stale.id)
    ).scalar_one()
    assert remaining == 0, "过期资产应该在上传时被清理"


# ---------------------------------------------------------------------------
# 识别
# ---------------------------------------------------------------------------


def test_recognition_returns_a_draft_but_creates_nothing(api_client, db_session, dev_user, use_provider):
    use_provider(ScriptedProvider(vision=True, vision_responses=[VALID_DRAFT]))
    asset_id = _upload(api_client).json()["asset_id"]

    before_items = api_client.get(ITEMS).json()["total"]
    body = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()

    assert body["status"] == "ok"
    assert body["draft"]["origin"] == "vision"
    assert body["draft"]["name"] == "白色衬衫"
    assert body["model"]["fake"] is False
    # 识别不落库
    assert api_client.get(ITEMS).json()["total"] == before_items
    prefs = api_client.get(PREFS).json()
    assert prefs["style"] == [] and prefs["avoid"] == []


def test_capability_says_where_to_select_a_vision_model(api_client):
    """默认没有任何选择时，界面需要一条可点的下一步，而不是只说"不可用"。"""
    body = api_client.get(f"{BASE}/capability").json()

    assert body["available"] is False
    assert body["reason_code"] in {"vision_not_selected", "vision_not_configured"}
    assert "设置" in body["reason"]


def test_recognition_reports_source_usage_and_billing(api_client, use_provider):
    """响应里必须能读出"谁识别的、花了多少、算谁的额度"。"""
    use_provider(
        ScriptedProvider(
            vision=True,
            vision_responses=[VALID_DRAFT],
            model="deepseek-flash",
            label="DeepSeek",
            billing="personal",
            usage=TokenUsage(prompt_tokens=640, completion_tokens=88, total_tokens=728),
        )
    )
    asset_id = _upload(api_client).json()["asset_id"]

    body = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()

    assert body["model"]["provider_label"] == "DeepSeek"
    assert body["model"]["model"] == "deepseek-flash"
    assert body["model"]["billing"] == "personal"
    assert body["model"]["prompt_tokens"] == 640
    assert body["model"]["completion_tokens"] == 88


def test_saving_after_recognition_attaches_the_same_image(api_client, use_provider):
    """闭环：识别 → 用户确认保存 → 图片挂到这件衣物上（不重复创建）。"""
    use_provider(ScriptedProvider(vision=True, vision_responses=[VALID_DRAFT]))
    photo = _png_bytes()
    asset_id = _upload(api_client, photo).json()["asset_id"]
    draft = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()["draft"]

    created = api_client.post(
        ITEMS,
        json={"name": draft["name"], "category": draft["category"], "color": draft["color"]},
    )
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]

    uploaded = api_client.post(
        f"{ITEMS}/{item_id}/image",
        files={"file": ("photo.png", photo, "image/png")},
    )
    assert uploaded.status_code in (200, 201), uploaded.text

    fetched = api_client.get(f"{ITEMS}/{item_id}").json()
    assert fetched["image_ref"], "保存后应自动关联识别用的那张图"
    assert api_client.get(f"{ITEMS}/{item_id}/image").status_code == 200
    assert api_client.get(ITEMS).json()["total"] == 1, "整个流程只创建一件衣物"


def test_fake_recognition_is_marked_in_the_response(api_client, use_provider):
    use_provider(FakeProvider())
    asset_id = _upload(api_client).json()["asset_id"]

    body = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()

    assert body["status"] == "ok"
    assert body["draft"]["origin"] == "fake", "界面据此显示「测试数据」"
    assert body["model"]["fake"] is True
    assert body["message"] and "测试" in body["message"]


def test_recognition_without_vision_is_unavailable_not_an_error(api_client, use_provider):
    use_provider(UnconfiguredProvider(provider="online", model="m", reason="未配置"))
    asset_id = _upload(api_client).json()["asset_id"]

    resp = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id})

    assert resp.status_code == 200, "「没配置」是默认状态，不是故障"
    body = resp.json()
    assert body["status"] == "unavailable"
    assert body["draft"] is None
    assert "暂不可识别" in body["message"]


def test_recognition_timeout_is_a_failed_result_not_a_500(api_client, use_provider):
    """超时是"这次没识别出来"，用户仍可手动填 —— 不能把录入流程打断。"""
    use_provider(ScriptedProvider(vision=True, error=LlmTimeout("slow")))

    asset_id = _upload(api_client).json()["asset_id"]
    resp = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["reason"] == "timeout"
    assert body["draft"] is None


def test_invalid_model_output_is_reported_as_failed(api_client, use_provider):
    use_provider(ScriptedProvider(vision=True, vision_responses=['{"category": "spacesuit"}']))
    asset_id = _upload(api_client).json()["asset_id"]

    body = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()

    assert body["status"] == "failed"
    assert body["reason"] == "invalid_output"
    assert body["draft"] is None


def test_another_users_asset_is_not_found(api_client, db_session, use_provider):
    from app.models import DraftImage

    use_provider(ScriptedProvider(vision=True, vision_responses=[VALID_DRAFT]))
    bob = make_user(db_session, "Bob")
    bob_asset = DraftImage(
        user_id=bob.id,
        storage_key="c" * 32 + ".jpg",
        content_type="image/jpeg",
        byte_size=10,
        width=8,
        height=8,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(bob_asset)
    db_session.flush()

    resp = api_client.post(f"{BASE}/recognize", json={"asset_id": bob_asset.id})

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "draft_asset_not_found"


def test_expired_asset_cannot_be_recognized(api_client, db_session, dev_user, use_provider):
    from app.models import DraftImage

    use_provider(ScriptedProvider(vision=True, vision_responses=[VALID_DRAFT]))
    stale = DraftImage(
        user_id=dev_user.id,
        storage_key="d" * 32 + ".jpg",
        content_type="image/jpeg",
        byte_size=10,
        width=8,
        height=8,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    db_session.add(stale)
    db_session.flush()

    resp = api_client.post(f"{BASE}/recognize", json={"asset_id": stale.id})

    assert resp.status_code == 404


def test_missing_asset_is_not_found(api_client, use_provider):
    use_provider(ScriptedProvider(vision=True, vision_responses=[VALID_DRAFT]))

    resp = api_client.post(f"{BASE}/recognize", json={"asset_id": 999999})

    assert resp.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"asset_id": 0},
        {"asset_id": "x"},
        {"asset_id": 1, "item_id": 2},
        {"asset_id": 1, "user_id": 2},
    ],
)
def test_recognize_rejects_bad_payloads(api_client, payload):
    assert api_client.post(f"{BASE}/recognize", json=payload).status_code == 422


# ---------------------------------------------------------------------------
# 确认保存：唯一真正写库的一步
# ---------------------------------------------------------------------------


def test_user_confirmation_is_the_only_thing_that_creates_an_item(
    api_client, db_session, dev_user, use_provider, upload_root
):
    """识别 → 用户改草稿 → 点保存 → 衣物与图片才出现。中途任何一步都不落库。"""
    use_provider(FakeProvider())
    asset_id = _upload(api_client).json()["asset_id"]
    draft = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()

    assert draft["status"] == "ok"
    assert api_client.get(ITEMS).json()["total"] == 0

    created = api_client.post(
        ITEMS,
        json={"name": "我改过的名字", "category": "top", "color": "白色"},
    )
    assert created.status_code == 201
    item = created.json()

    # 图片走既有链路：把同一张图上传到这件衣物上
    uploaded = api_client.post(
        f"{ITEMS}/{item['id']}/image",
        files={"file": ("photo.png", _png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 201

    listing = api_client.get(ITEMS).json()
    assert listing["total"] == 1
    assert listing["items"][0]["name"] == "我改过的名字"
    assert listing["items"][0]["image_ref"] is not None


def test_saving_failure_keeps_the_draft_usable(api_client, use_provider):
    """保存失败（422）时草稿本身仍然有效 —— 用户可以改了重试。"""
    use_provider(FakeProvider())
    asset_id = _upload(api_client).json()["asset_id"]
    draft = api_client.post(f"{BASE}/recognize", json={"asset_id": asset_id}).json()
    assert draft["status"] == "ok"

    rejected = api_client.post(ITEMS, json={"name": "  ", "category": "top"})
    assert rejected.status_code == 422

    retried = api_client.post(
        ITEMS, json={"name": draft["draft"]["name"], "category": "top", "color": "白色"}
    )
    assert retried.status_code == 201


# ---------------------------------------------------------------------------
# 认证与来源
# ---------------------------------------------------------------------------


def test_missing_origin_is_rejected(api_client):
    resp = api_client.post(BASE, json={"description": "白衬衫"}, headers={"Origin": ""})

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


def test_no_identity_returns_401(api_client, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    # Phase 14：生产环境还要求有数据库、CORS 是 https 公网地址，否则 Settings 构造期失败
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wearmind:synthetic@localhost:5432/wm")
    monkeypatch.setenv("CORS_ORIGINS", "https://wearmind.example.com")

    prod_headers = {"Origin": "https://wearmind.example.com"}
    assert api_client.post(BASE, json={"description": "白衬衫"}, headers=prod_headers).status_code == 401
    assert api_client.get(f"{BASE}/capability").status_code == 401
