"""个人模型密钥的认证加密（AES-256-GCM）。

## 为什么不是哈希

密码只需要"验证"，所以用 Argon2 单向哈希。个人 API Key 需要**原样取出**去调供应商，
因此必须是可逆加密 —— 而且必须带完整性保护（认证加密），否则攻击者改了密文我们
也发现不了，只会拿一个乱码去请求。

## 主密钥从哪来

`MODEL_KEY_MASTER_SECRET`：base64 编码的 32 字节，**只能由部署环境注入**。
没有默认值，也没写进仓库；缺失时保存与调用都直接失败（`ModelKeyUnavailable`），
**绝不退回明文存储** —— "先跑起来再说"的降级会留下永久泄漏面。

## 为什么 AAD 里绑 user_id

密文单独被搬走没有意义，但把 A 的密文行贴到 B 的配置上是有意义的攻击：
B 的请求会用 A 的 Key 出站，账单与数据都记到 A 头上。把 `user:{user_id}` 作为
附加认证数据（AAD）后，跨用户搬运会在解密时直接失败。
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: 版本前缀。将来换算法时能识别旧密文并做迁移，而不是猜。
_VERSION = b"v1"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class ModelKeyUnavailable(RuntimeError):
    """主密钥缺失或格式不对。调用方应把它当成"该功能不可用"，不是"用户填错了"。"""


class ModelKeyDecryptError(RuntimeError):
    """密文无法解开（被改过、换了主密钥、或搬到了别的用户行上）。"""


def _decode_master_secret(raw: str) -> bytes:
    value = (raw or "").strip()
    if not value:
        raise ModelKeyUnavailable("MODEL_KEY_MASTER_SECRET 未配置")
    try:
        key = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ModelKeyUnavailable("MODEL_KEY_MASTER_SECRET 不是合法的 base64") from exc
    if len(key) != _KEY_BYTES:
        raise ModelKeyUnavailable(
            f"MODEL_KEY_MASTER_SECRET 解码后应为 {_KEY_BYTES} 字节（当前 {len(key)}）"
        )
    return key


class ModelKeyBox:
    """加解密器。构造时就把主密钥解出来，配错立即失败。"""

    __slots__ = ("_aead",)

    def __init__(self, master_secret: str) -> None:
        self._aead = AESGCM(_decode_master_secret(master_secret))

    @staticmethod
    def aad_for(user_id: int) -> bytes:
        return f"user:{user_id}".encode()

    def encrypt(self, plaintext: str, *, user_id: int) -> bytes:
        if not plaintext:
            # 空串没有加密的意义：它会让"已配置"与"未配置"在库里长得一样
            raise ValueError("密钥不能为空")
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), self.aad_for(user_id))
        return _VERSION + nonce + sealed

    def decrypt(self, ciphertext: bytes, *, user_id: int) -> str:
        if not ciphertext or not ciphertext.startswith(_VERSION):
            raise ModelKeyDecryptError("密文版本不认识")
        body = ciphertext[len(_VERSION) :]
        if len(body) <= _NONCE_BYTES:
            raise ModelKeyDecryptError("密文长度不合法")
        nonce, sealed = body[:_NONCE_BYTES], body[_NONCE_BYTES:]
        try:
            return self._aead.decrypt(nonce, sealed, self.aad_for(user_id)).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError) as exc:
            raise ModelKeyDecryptError("密文无法解开") from exc


def box_from_settings(settings) -> ModelKeyBox:
    """按配置构造；缺主密钥时抛 `ModelKeyUnavailable`（调用方决定怎么报）。"""
    return ModelKeyBox(settings.model_key_master_secret)


def generate_master_secret() -> str:
    """给运维用的一次性生成（`python -c` 打印）。不写进任何文件。"""
    return base64.b64encode(os.urandom(_KEY_BYTES)).decode("ascii")
