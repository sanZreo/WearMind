"""可信代理链的解析（Phase 14）。

## 为什么应用自己解析，而不是交给 `uvicorn --proxy-headers`

`--proxy-headers` 会让 uvicorn 在**任何**来自 `--forwarded-allow-ips` 的连接上
改写 `request.client`。这套机制只有一个总开关，改完以后应用里再也分不清"这是
真实对端"还是"代理转述的地址"。一旦网段配错（写 `*`、写成整个内网），限流就
变成"谁都能自选 IP"。

因此这里保留两层信息：TCP 对端（真实、不可伪造）与 `X-Forwarded-For`（转述、
可伪造）。**只有对端落在白名单里时**才看后者，且从右往左取第一个不在白名单里的
地址 —— 那才是"最后一跳代理看到的客户端"。左边多出来的条目一律当噪声（客户端
自己塞的）。

## 失败一律收窄，不放宽

| 情况 | 结果 |
|---|---|
| 没有配置可信代理 | 用 TCP 对端 |
| 对端不在白名单 | **忽略** `X-Forwarded-For` |
| 头里有非 IP 内容（`unknown`、域名、空白） | 整条头不采信，退回对端 |
| 整条链都是可信代理 | 退回对端（没有可归因的客户端） |

收窄的代价是"所有用户共用代理 IP"——限流会更严，但不会失效；放宽的代价是
限流被一个请求头绕过。两害相权，选前者，并且这种情况在部署文档里有明确说明。
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from typing import Final

#: 最多看几跳。攻击者可以往头里塞任意多条目，而合法链路通常只有 1–2 跳；
#: 只取**最右**的若干条，左边的噪声不影响结果，也不会让解析开销随头长大。
MAX_FORWARDED_HOPS: Final = 8

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@lru_cache(maxsize=16)
def parse_networks(raw: str) -> tuple[Network, ...]:
    """把 `TRUSTED_PROXIES` 字符串解析成网段元组。

    配置在构造期已校验（见 `Settings._validate_trusted_proxies`），所以这里不重复
    报错路径；缓存按**原始字符串**做键，改配置不需要重启进程的缓存清理逻辑。
    """
    return tuple(
        ipaddress.ip_network(item.strip(), strict=False) for item in raw.split(",") if item.strip()
    )


def _as_address(value: str) -> Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted(value: str, networks: tuple[Network, ...]) -> bool:
    address = _as_address(value)
    if address is None:
        return False
    # 必须比版本：`IPv4Address in IPv6Network` 在混合场景下没有一致语义
    return any(network.version == address.version and address in network for network in networks)


def resolve_client_ip(
    *, peer: str | None, forwarded_for: str | None, networks: tuple[Network, ...]
) -> str:
    """给出"这次请求该算谁的"。返回值直接进限流 key，必须是稳定字符串。"""
    if not peer:
        return "unknown"
    # 没配白名单 = 前面没有可信代理；最省事也最安全的解释就是不采信任何转述
    if not networks or not _is_trusted(peer, networks):
        return peer
    if not forwarded_for:
        return peer

    hops = [hop.strip() for hop in forwarded_for.split(",")]
    if not hops or any(not hop for hop in hops):
        # 空项说明这头不是我们的代理写的（或者被中间件改坏了）——不猜
        return peer
    if len(hops) > MAX_FORWARDED_HOPS:
        hops = hops[-MAX_FORWARDED_HOPS:]

    for hop in reversed(hops):
        if _as_address(hop) is None:
            return peer
        if not _is_trusted(hop, networks):
            return hop
    return peer


__all__ = ["MAX_FORWARDED_HOPS", "parse_networks", "resolve_client_ip"]
