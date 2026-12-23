"""邮件通道（Phase 19）。

## 现在有什么

- `DisabledMailer`：不发信。生产环境的默认值，也是当前唯一允许的生产配置。
- `FakeMailer`：把"这封信"写成本机 outbox 里的一个 JSON 文件，供开发与隔离演练
  读取令牌。**仅 `APP_ENV != production`**，且配置校验器会拒绝生产环境使用它。

真实 SMTP 尚未接入。接入时需要的是：供应商、发件域名（SPF/DKIM/DMARC）、
每日额度与费用、退信处理 —— 这些都需要单独授权，不能靠改一行配置上线。

## 令牌绝不进日志

`FakeMailer` 把令牌写进文件（0o600），不 `logger.info` 它；`DisabledMailer`
直接抛 `MailDeliveryUnavailable`，由调用方统一处理成"已受理"。
接口响应里也**永远**不出现令牌 —— 这是生产与演练共同遵守的边界。
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from app.core.config import AppEnv, MailBackend, Settings
from app.core.errors import MailDeliveryUnavailable


@dataclass(frozen=True)
class MailMessage:
    """一封一次性令牌邮件。`token` 只在这条链路里存在。"""

    to: str
    purpose: str
    token: str
    expires_at: datetime


@runtime_checkable
class Mailer(Protocol):
    def send_token(self, message: MailMessage) -> None:
        """发送；失败抛异常。调用方负责把失败当成"没有这封信"。"""
        ...


class DisabledMailer:
    """未配置邮件通道：明确失败，不假装发送。"""

    def send_token(self, message: MailMessage) -> None:
        raise MailDeliveryUnavailable()


class FakeMailer:
    """开发/演练用：写本机 outbox，不联网。

    文件名随机，内容包含收件地址与令牌 —— 它等价于一封"放在桌上的信"。
    目录不得位于静态挂载点下，也不得被日志采集。
    """

    __slots__ = ("_root",)

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    def send_token(self, message: MailMessage) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        target = self._root / f"{secrets.token_hex(16)}.json"
        payload = {
            "to": message.to,
            "purpose": message.purpose,
            "token": message.token,
            "expires_at": message.expires_at.isoformat(),
            # 统一 UTC：库里的时间、日志时间、Worker 的 `started_at` 都是 UTC。
            # 用本地时区写这一份会让人在对比 outbox 与日志时多看一个 +08:00。
            "sent_at": datetime.now(UTC).isoformat(),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        # 0o600：这封信里有可直接使用的令牌
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            target.unlink(missing_ok=True)
            raise


def build_mailer(settings: Settings) -> Mailer:
    """按配置构造邮件通道。生产 + fake 已被配置校验器拒绝。"""
    if settings.app_env is AppEnv.production:
        # 双保险：即使有人绕过校验器，生产也只会得到 DisabledMailer
        return DisabledMailer()
    if settings.mail_backend is MailBackend.fake:
        return FakeMailer(settings.mail_outbox_root)
    return DisabledMailer()


__all__ = ["DisabledMailer", "FakeMailer", "MailMessage", "Mailer", "build_mailer"]
