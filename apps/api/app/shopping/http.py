"""购物平台联盟接口的 HTTP 与签名底座。

三家联盟（淘宝联盟 / 京东联盟 / 多多进宝）的调用形状惊人地一致：把公共参数与
业务参数按参数名 ASCII 升序拼成 `key+value`，首尾夹上密钥做 MD5，十六进制**大写**，
再把所有参数发到各自的网关。差别只在网关地址、公共参数名与业务参数名 ——
所以签名与传输放在这里一次写对，平台适配器只负责"拼业务参数 + 解析响应"。

## 边界

- **只发 GET**：三家文档都给了 GET 示例，且我们的参数很短（关键词 + 价格 + 分页）。
  用 POST 反而要处理"系统参数放 query、业务参数放 body"这类平台各自不同的要求。
- **不跟随重定向**（`follow_redirects=False`）：签名参数一旦被转发到 Location
  指向的第二个地址，等于把密钥派生值送给了我们没打算联系的主机。
- **不读环境代理**（`trust_env=False`）：`HTTP(S)_PROXY` 不该把这个请求引到别处。
- **响应有字节上限**：搜索响应是"平台返回什么我们读什么"，不设上限等于把
  内存交给对方决定。
- **缓存按"完整参数"命中**：同一组筛选在 TTL 内只出站一次。穿搭同款推荐会为
  每件衣物发 1–4 次查询，没有缓存等于把联盟接口的限流额度当儿戏。

## 日志里能写什么

只写平台标签、耗时、结果类别。**不写**参数（里面有 app_key、签名与用户搜索词）、
不写响应体、不写密钥。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Mapping
from urllib.parse import urlencode

import httpx2

logger = logging.getLogger("app.shopping")

#: 单次搜索响应允许的最大字节数。20 条商品 + 优惠券字段通常在 30–80 KiB。
DEFAULT_MAX_RESPONSE_BYTES = 512 * 1024

#: 进程内缓存最多保留多少组结果。超出即整体清空 —— 简单且不会无限增长。
_CACHE_MAX_ENTRIES = 256

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, object]]] = {}


class UpstreamError(RuntimeError):
    """上游平台调用失败。

    消息会原样进入 `ShoppingPage.notes` 并展示给用户，因此**只写成因**
    （超时、HTTP 状态、形状不符），绝不回显参数、签名或响应体。
    """


def clear_cache() -> None:
    """清空进程内缓存（测试与运维排障用）。"""
    with _cache_lock:
        _cache.clear()


def sign_md5(secret: str, params: Mapping[str, str]) -> str:
    """联盟通用的 MD5 签名：32 位十六进制**大写**。

    步骤（淘宝开放平台官方文档「签名算法」一节，京东宙斯与多多进宝同规则）：

    1. 去掉 `sign` 本身，其余参数按参数名 ASCII 升序；
    2. 依次拼成 `key1value1key2value2…`，中间**没有**任何分隔符；
    3. `md5(secret + 拼接串 + secret)`，UTF-8 编码；
    4. 十六进制表示。

    淘宝文档给了可验证的样例（`secret=helloworld` 的那组参数 → 固定签名），
    `tests/test_shopping_affiliate.py` 会用它钉住这个实现。
    """
    payload = "".join(f"{key}{params[key]}" for key in sorted(params) if key != "sign")
    digest = hashlib.md5(f"{secret}{payload}{secret}".encode()).hexdigest()
    return digest.upper()


def get_json(
    url: str,
    params: Mapping[str, str],
    *,
    timeout_s: float,
    cache_ttl_s: float = 0.0,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    label: str = "shopping",
) -> dict[str, object]:
    """向联盟网关发一次 GET 并返回解析后的 JSON 对象。

    `label` 只用于日志与缓存键，不参与请求。
    """
    key = f"{label}|{url}?{urlencode(sorted(params.items()))}"
    now = time.monotonic()
    if cache_ttl_s > 0:
        with _cache_lock:
            hit = _cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]

    timeout = httpx2.Timeout(
        connect=min(3.0, timeout_s),
        read=timeout_s,
        write=timeout_s,
        pool=min(3.0, timeout_s),
    )
    started = time.monotonic()
    try:
        with httpx2.Client(follow_redirects=False, trust_env=False) as client:
            response = client.get(
                url,
                params=dict(params),
                timeout=timeout,
                headers={"User-Agent": "WearMind/0.1 (+server-side)"},
            )
    except httpx2.TimeoutException as exc:
        logger.warning("shopping.upstream timeout label=%s", label)
        raise UpstreamError("请求超时") from exc
    except httpx2.HTTPError as exc:
        logger.warning("shopping.upstream network label=%s error=%s", label, type(exc).__name__)
        raise UpstreamError("网络请求失败") from exc

    latency_ms = int((time.monotonic() - started) * 1000)
    if response.status_code >= 400:
        logger.warning(
            "shopping.upstream http_error label=%s status=%s latency_ms=%s",
            label,
            response.status_code,
            latency_ms,
        )
        raise UpstreamError(f"平台返回 HTTP {response.status_code}")

    body = response.content
    if len(body) > max_bytes:
        logger.warning("shopping.upstream too_large label=%s bytes=%s", label, len(body))
        raise UpstreamError("平台响应超过大小上限")

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("shopping.upstream bad_json label=%s", label)
        raise UpstreamError("平台响应不是合法 JSON") from exc

    if not isinstance(payload, dict):
        raise UpstreamError("平台响应形状不符")

    logger.info("shopping.upstream ok label=%s latency_ms=%s bytes=%s", label, latency_ms, len(body))

    if cache_ttl_s > 0:
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX_ENTRIES:
                _cache.clear()
            _cache[key] = (time.monotonic() + cache_ttl_s, payload)
    return payload


__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "UpstreamError",
    "clear_cache",
    "get_json",
    "sign_md5",
]
