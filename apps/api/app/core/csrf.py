"""CSRF 令牌：与会话绑定的 HMAC（Phase 3 / T8a；设计文档 §9.3、§9.4）。

```
key   = session_token_hash                       # 32B，服务端由 Cookie 推出，客户端不可知
nonce = secrets.token_bytes(16)
ts    = int(utc_now().timestamp()).to_bytes(4, "big")
mac   = HMAC-SHA256(key, b"wm-csrf-v1" + nonce + ts)[:16]
token = b64u(nonce) + "." + b64u(ts) + "." + b64u(mac)      # ≈52 字符
```

## 四个"为什么"（都不是随手选的）

1. **不引入新密钥**：key 就是 `sessions.token_hash`，本来就在库里。§4.3 的
   "零签名密钥"结论因此仍然成立 —— 多一个长期密钥就多一个需要轮换、需要进
   `.env`、容易被写进日志的东西。
2. **天然会话绑定**：不同会话 → 不同 `token_hash` → 同一段 `mac` 必然验不过。
   攻击者拿到 A 的令牌、配 B 的 Cookie 使用 → 403（§9.4 的对照表）。
3. **天然随撤销失效**：会话被撤销/过期时，第 2 步（会话解析）就先 401，根本走不到
   这里。**不需要 CSRF 撤销表**，也没有"令牌表"要清理。
4. **多标签页友好**：令牌无状态、可并存，任意多个 nonce 同时有效。所以这里
   **不做**"取一次就轮换" —— 轮换会让先打开的标签页立刻失效。

## 时钟

`now` 可注入（默认 `time.time()`）。TTL 是**墙上时间**语义（12 小时是给人看的，
不是进程启动多久），所以这里用 `time.time` 而不是 `monotonic`；测试注入假时钟即可，
不会出现 `sleep`。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import time
from typing import Final

from app.core.errors import CsrfTokenExpired, CsrfTokenInvalid, CsrfTokenMissing

#: 令牌有效期（§9.3 第 2 步：`0 <= now - ts <= 12h`）
CSRF_TOKEN_TTL_SECONDS: Final = 12 * 60 * 60

#: 域分隔前缀：同一个 key 将来若还要派生别的用途，两套 MAC 不会互相通用
_MAC_DOMAIN: Final = b"wm-csrf-v1"

_NONCE_BYTES: Final = 16
_TS_BYTES: Final = 4
_MAC_BYTES: Final = 16
_KEY_BYTES: Final = 32
_SEGMENTS: Final = 3


def _b64u_encode(raw: bytes) -> str:
    """base64url **无填充**（与令牌的 43 字符口径一致，避免 `=` 在头/URL 里惹麻烦）。"""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    """严格解码：非字母表字符、错误填充一律 `ValueError`（由调用方转成 403）。"""
    padded = text + "=" * (-len(text) % 4)
    return base64.b64decode(padded, altchars=b"-_", validate=True)


def _mac(token_hash: bytes, nonce: bytes, ts: bytes) -> bytes:
    return hmac.new(token_hash, _MAC_DOMAIN + nonce + ts, hashlib.sha256).digest()[:_MAC_BYTES]


def _check_key(token_hash: bytes) -> None:
    if len(token_hash) != _KEY_BYTES:
        # 不是"可能算错"，而是调用方拿了错误的东西当 key（例如传了 hex 字符串）。
        # 静默接受会生成一批永远验不过的令牌，排查成本远高于当场失败。
        raise ValueError(f"CSRF key 必须是 {_KEY_BYTES} 字节的 token_hash，收到 {len(token_hash)}")


def issue_csrf_token(token_hash: bytes, *, now: float | None = None) -> tuple[str, int]:
    """签发一个令牌，返回 `(token, expires_in_seconds)`。

    `expires_in` 是**满额 TTL**，不是"剩余时间" —— 令牌是刚生成的，两者相同。
    调用方拿它填响应的 `expires_in` 字段（§9.4 第 4 行）。
    """
    _check_key(token_hash)
    current = time.time() if now is None else now
    timestamp = int(current)
    if not 0 <= timestamp < 1 << (_TS_BYTES * 8):
        raise ValueError(f"时间戳超出 4 字节范围：{timestamp}")

    nonce = secrets.token_bytes(_NONCE_BYTES)
    ts = timestamp.to_bytes(_TS_BYTES, "big")
    mac = _mac(token_hash, nonce, ts)
    token = ".".join((_b64u_encode(nonce), _b64u_encode(ts), _b64u_encode(mac)))
    return token, CSRF_TOKEN_TTL_SECONDS


def verify_csrf_token(
    token: str | None,
    token_hash: bytes,
    *,
    now: float | None = None,
) -> None:
    """校验令牌；失败时抛 `CsrfTokenMissing` / `CsrfTokenExpired` / `CsrfTokenInvalid`。

    顺序严格按 §9.3：**结构 → 时效 → 密钥与比对**。
    时效放在比对之前不是疏忽：时间窗不依赖密钥，先判它不会漏任何信息，却能让
    "过期"与"被篡改"得到不同的错误码 —— 前端据此决定"重新取令牌"还是"报错"。
    """
    if token is None or token == "":
        raise CsrfTokenMissing()

    _check_key(token_hash)

    parts = token.split(".")
    if len(parts) != _SEGMENTS:
        raise CsrfTokenInvalid()

    try:
        nonce, ts_raw, mac_raw = (_b64u_decode(part) for part in parts)
    except (binascii.Error, ValueError) as exc:
        raise CsrfTokenInvalid() from exc

    if len(nonce) != _NONCE_BYTES or len(ts_raw) != _TS_BYTES or len(mac_raw) != _MAC_BYTES:
        raise CsrfTokenInvalid()

    current = time.time() if now is None else now
    age = current - int.from_bytes(ts_raw, "big")
    if age < 0 or age > CSRF_TOKEN_TTL_SECONDS:
        # 负数 = 令牌来自"未来"（时钟被改过 / 伪造）。两种都当过期处理：
        # 它同样不可用，而给出 invalid 会让攻击者拿到"时间戳合法"的额外信息。
        raise CsrfTokenExpired()

    if not hmac.compare_digest(mac_raw, _mac(token_hash, nonce, ts_raw)):
        raise CsrfTokenInvalid()
