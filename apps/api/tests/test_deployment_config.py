"""部署相关的配置与边界（Phase 14）。

三组用例，分别对应三件"配错了不会自己报错"的事：

1. **可信代理链**：配好反向代理后，限流必须按真实客户端 IP 计数；而直连部署下
   `X-Forwarded-For` 必须完全无效，否则每个请求都能换一个身份。
2. **生产环境底线**：没有数据库、CORS 还是开发默认值 —— 这两种状态都"能启动"，
   然后在用户点保存时才以 500 / 403 的形式暴露。必须在启动时失败。
3. **单进程守卫**：多 worker 下进程内限流会各自为政，而所有监控看起来正常。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.api.deps import client_ip
from app.core.config import Settings
from app.core.proxy import MAX_FORWARDED_HOPS, resolve_client_ip
from app.core.runtime import MultiProcessRefused, assert_single_process
from pydantic import ValidationError
from starlette.requests import Request

# ---------------------------------------------------------------------------
# 1. 可信代理链
# ---------------------------------------------------------------------------

PROXY_NETS = ("172.28.0.0/24",)


def _networks(raw: str | tuple[str, ...] = PROXY_NETS):
    if isinstance(raw, str):
        raw = (raw,)
    import ipaddress

    return tuple(ipaddress.ip_network(item, strict=False) for item in raw)


def _request(peer: str | None, forwarded_for: str | None = None) -> Request:
    headers = []
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode("latin-1")))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/items",
            "headers": headers,
            "client": (peer, 51000) if peer is not None else None,
            "server": ("api", 8000),
            "scheme": "http",
            "query_string": b"",
            "http_version": "1.1",
        }
    )


def _resolve(peer: str | None, forwarded: str | None, *, networks=PROXY_NETS) -> str:
    return resolve_client_ip(peer=peer, forwarded_for=forwarded, networks=_networks(networks))


def test_without_trusted_proxies_the_header_is_ignored():
    """默认部署（直连）：客户端自己填的 XFF 不得改变限流身份。"""
    assert _resolve("203.0.113.9", "198.51.100.7", networks=()) == "203.0.113.9"


def test_untrusted_peer_cannot_spoof_the_header():
    """对端不在白名单 → 整条头作废。这正是"忘了配白名单"时的安全默认。"""
    assert _resolve("203.0.113.9", "198.51.100.7") == "203.0.113.9"


def test_trusted_proxy_resolves_the_real_client():
    assert _resolve("172.28.0.5", "198.51.100.7") == "198.51.100.7"


def test_left_hand_noise_from_the_client_is_ignored():
    """客户端可以在左边塞任意条目：从右往左取第一个不受信地址。"""
    assert _resolve("172.28.0.5", "10.9.9.9, 198.51.100.7") == "198.51.100.7"


def test_multi_hop_chain_skips_trusted_hops():
    """两跳可信代理：XFF = "客户端, 内层代理"，结果必须是客户端。"""
    assert _resolve("172.28.0.5", "198.51.100.7, 172.28.0.6") == "198.51.100.7"


def test_malformed_header_falls_back_to_the_peer():
    """非 IP 内容（含 `unknown`、域名、空项）→ 整条头不采信，而不是"猜一个"。"""
    for bad in ("unknown", "client.example.com", "198.51.100.7, ", ", 198.51.100.7"):
        assert _resolve("172.28.0.5", bad) == "172.28.0.5", bad


def test_fully_trusted_chain_has_no_attributable_client():
    assert _resolve("172.28.0.5", "172.28.0.6, 172.28.0.7") == "172.28.0.5"


def test_long_chain_only_reads_the_rightmost_hops():
    noise = ",".join(["192.0.2.1"] * (MAX_FORWARDED_HOPS + 5))
    assert _resolve("172.28.0.5", f"{noise}, 198.51.100.7") == "198.51.100.7"


def test_ipv6_client_is_resolved():
    assert _resolve("172.28.0.5", "2001:db8::1") == "2001:db8::1"


def test_client_ip_uses_the_configured_networks(monkeypatch):
    """接线检查：`client_ip()` 必须真的读 `TRUSTED_PROXIES`，而不是写死在代码里。"""
    monkeypatch.setattr(
        "app.api.deps.get_settings",
        lambda: Settings(_env_file=None, trusted_proxies="172.28.0.0/24"),
    )
    assert client_ip(_request("172.28.0.5", "198.51.100.7")) == "198.51.100.7"

    monkeypatch.setattr(
        "app.api.deps.get_settings",
        lambda: Settings(_env_file=None, trusted_proxies=""),
    )
    assert client_ip(_request("172.28.0.5", "198.51.100.7")) == "172.28.0.5"


def test_two_clients_behind_the_same_proxy_do_not_share_a_bucket(monkeypatch):
    """代理后所有请求的 TCP 对端相同 —— 靠 XFF 解析才能把两个用户分开。"""
    monkeypatch.setattr(
        "app.api.deps.get_settings",
        lambda: Settings(_env_file=None, trusted_proxies="172.28.0.0/24"),
    )
    first = client_ip(_request("172.28.0.5", "198.51.100.7"))
    second = client_ip(_request("172.28.0.5", "198.51.100.8"))
    assert first != second


def test_invalid_trusted_proxy_entry_fails_at_construction():
    for bad in ("172.28.0.1/33", "proxy.internal", "172.28.0.0/24,,10.0.0.0/8"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, trusted_proxies=bad)


# ---------------------------------------------------------------------------
# 2. 生产环境底线（缺口即启动失败）
# ---------------------------------------------------------------------------

_PROD_OK = {
    "app_env": "production",
    "cookie_secure": True,
    "database_url": "postgresql+psycopg://wearmind:secret@db:5432/wearmind",
    "cors_origins": "https://wearmind.example.com",
}


def test_production_requires_a_database():
    """能启动但数据库永远连不上，是"看起来在线"——比启动失败更糟。"""
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, **{**_PROD_OK, "database_url": ""})
    assert "DATABASE_URL" in str(excinfo.value)


def test_production_rejects_the_development_cors_default():
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, **{**_PROD_OK, "cors_origins": "http://localhost:3000"})
    assert "CORS_ORIGINS" in str(excinfo.value)


def test_production_rejects_plain_http_origins():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            **{**_PROD_OK, "cors_origins": "https://wearmind.example.com,http://x.example.com"},
        )


def test_production_accepts_a_https_domain():
    s = Settings(_env_file=None, **_PROD_OK)
    assert s.cors_origin_list == ["https://wearmind.example.com"]


def test_development_keeps_localhost_defaults():
    """开发环境不受影响：本地就是 http://localhost:3000。"""
    s = Settings(_env_file=None)
    assert s.cors_origin_list == ["http://localhost:3000"]


@pytest.mark.parametrize("workers", ["2", "4", "16"])
def test_multiple_api_workers_are_refused(workers):
    with pytest.raises(MultiProcessRefused):
        assert_single_process({"WEB_CONCURRENCY": workers})


def test_single_worker_and_absent_variable_are_fine():
    assert_single_process({})
    assert_single_process({"WEB_CONCURRENCY": "1"})
    # 非数字不做解释（部分平台的 auto 形态），不该误杀
    assert_single_process({"WEB_CONCURRENCY": "auto"})


def test_production_docs_are_disabled(monkeypatch):
    """生产不暴露 `/docs` 与 `/openapi.json`：未认证的接口清单就是攻击面地图。"""
    from app.main import create_app

    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, **_PROD_OK))
    app = create_app()
    assert app.docs_url is None
    assert app.openapi_url is None


def test_development_docs_stay_available(monkeypatch):
    from app.main import create_app

    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None))
    app = create_app()
    assert app.docs_url == "/docs"


# ---------------------------------------------------------------------------
# 4. 私有目录权限（Phase 19 启用前修正）
#
# 这一组不启动容器：它守的是"镜像里必须预创建 /data/exports"这个前提。
# 少了那一行，部署仍然成功、健康检查仍然 200 —— 只有导出与文件清理会在
# 运行时 EACCES。用静态断言把它挡在 CI 里，比等运维发现 500 早得多。
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_image_precreates_private_data_directories():
    dockerfile = (REPO_ROOT / "deploy" / "api.Dockerfile").read_text(encoding="utf-8")
    assert "mkdir -p /data/uploads /data/exports" in dockerfile, "缺少 /data/exports 的预创建"
    assert "chown -R app:app /data" in dockerfile, "目录属主必须与运行用户一致"
    assert "chmod 0700 /data/uploads /data/exports" in dockerfile, "目录权限应为 0700"
    # 注释里会提到"不使用 777"，所以只看真正的指令行
    instructions = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    assert "777" not in instructions, "不允许用 777 解决权限"


def test_containers_keep_read_only_root_and_private_volumes():
    compose = (REPO_ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
    # api 与 worker 都必须只读根 + 挂 exports 卷
    assert compose.count("read_only: true") >= 2
    assert compose.count("exports:/data/exports") >= 2
