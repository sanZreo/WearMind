"""进程内限流（Phase 3 / T6；设计文档 §11.1–§11.4，决策 D12）。

## 验收边界：单实例、单 worker（**不是**免责声明，是口径）

本模块把计数放在**进程内字典**里，因此：

| 部署形态 | 实际效果 |
|---|---|
| 单实例、单 worker（`uvicorn --workers 1`） | 进程内计数 == 全局计数，本阶段**按此验收** |
| 多 worker（`--workers 4`） | **每个 worker 各一份计数** —— 实际允许次数是配置值 × worker 数，退避也各自独立 |
| 多实例 / 反向代理后的多副本 | **完全不共享**，倍数进一步放大，且没有任何跨实例协调 |

**任何注释、报告、文档都不得把本模块写成"多实例下限流有效"。** 要横向扩容，
必须先实现 `RedisRateLimiter`（协议已留缝，换实现只动 `Depends` 的一行）。
重启即清零、崩溃丢计数 —— 可接受：崩溃本身已经中断了攻击。

## 时钟必须注入

`clock` 默认 `time.monotonic`（**不是** `time.time`）：

- 测试注入假时钟，退避与滑动窗口都能精确断言，测试里**不出现 `sleep`**；
- `time.monotonic` 只增不减。用 `time.time()` 时一次 NTP 回拨就能让窗口"倒退"，
  把已经用掉的配额凭空还回来 —— 这类缺陷只在线上偶发，测试里几乎抓不到。

## 为什么 key 只能在一个函数里构造

`rate_limit_key()` 是本模块唯一的 key 入口。散落到各路由自己拼 key 的后果不是
"代码难看"，而是**口径漂移**：`login:acct:` 少写一个冒号、或者某处忘了先
`normalize_email`，同一个账号就会有两个互不相干的计数器 —— 限流看起来在工作，
实际每次都从 0 开始。未知前缀一律抛 `ConfigurationError`，**不允许静默放行**。
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final, Protocol

from app.core.errors import ConfigurationError, TooManyAttempts

# ---------------------------------------------------------------------------
# 策略参数（§11.3 的逐条落地）
# ---------------------------------------------------------------------------

#: 全局：每 IP 每分钟 300 次（基础保护，挡住明显的脚本）
GLOBAL_IP_POLICY: Final = (300, timedelta(minutes=1))
#: 登录：每 IP 每分钟 10 次（防"同一 IP 撞很多账号"）
LOGIN_IP_POLICY: Final = (10, timedelta(minutes=1))
#: 注册：每 IP 每小时 5 次（开放注册的直接后果，§18.3）
REGISTER_IP_POLICY: Final = (5, timedelta(hours=1))
#: `GET /auth/csrf`：每会话每小时 60 次（计算量小，但它是"取令牌"入口）
CSRF_SESSION_POLICY: Final = (60, timedelta(hours=1))
#: `POST /recommendations`：每用户每分钟 20 次（Phase 8）。
#: 单次请求会读衣柜并可能发起一次模型调用，比普通读接口贵得多；
#: 20 次足够"改日期/换一批"地连点，又不至于让一个人占满进程的模型闸门。
RECOMMEND_USER_POLICY: Final = (20, timedelta(minutes=1))
#: 管理写操作：每管理员每分钟 20 次（Phase 16）。
#: 管理面是人工操作，正常使用远低于这个数；它拦的是"拿着一个管理员会话跑脚本"。
#: 按**操作者**计而不是按目标计：被操作对象是别人，用它做 key 会让"批量停用
#: 一百个人"各自只算一次。
ADMIN_WRITE_POLICY: Final = (20, timedelta(minutes=1))

#: 测试连接：每用户每小时 10 次。默认值可被 `MODEL_KEY_TESTS_PER_HOUR` 覆盖，
#: 这里只是 `allow()` 路径的兜底（实际路由用 `hit(limit=...)` 取配置值）。
MODEL_TEST_POLICY: Final = (10, timedelta(hours=1))

#: 自助删号：每用户每小时 5 次（含密码确认，失败也算一次）
ACCOUNT_DELETE_POLICY: Final = (5, timedelta(hours=1))
#: 购物搜索/同款推荐：每用户每分钟 30 次（Phase 21）。
#: 当前内置目录是内存运算，但接入真实平台后每次都会产生出站请求；
#: 现在就按"会联网"的量级设上限，接平台时不需要再回头补限流。
SHOPPING_USER_POLICY: Final = (30, timedelta(minutes=1))

#: 连续失败多少次之后开始退避（§11.3：连续 5 次失败）
LOGIN_FAILURE_THRESHOLD: Final = 5
#: 退避基数：第 5/6/7… 次失败后分别等 1s / 2s / 4s …
BACKOFF_BASE_SECONDS: Final = 1
#: 退避上限（§11.3：上限 5 分钟）
BACKOFF_CAP_SECONDS: Final = 300
#: 多久没有新的失败就清零（§11.3：15 分钟）
FAILURE_RESET_SECONDS: Final = 15 * 60

#: 邮箱进 key 之前必须哈希：计数表里不留明文邮箱（§11.2）
_EMAIL_KEY_DOMAIN: Final = b"wm-rate-limit-v1\x00"


class KeyKind(StrEnum):
    """key 的种类。取值的字符串本身就是 key 前缀 —— 一处定义、两处使用。"""

    global_ip = "global:ip:"
    login_ip = "login:ip:"
    login_account = "login:acct:"
    register_ip = "register:ip:"
    csrf_session = "csrf:sid:"
    recommend_user = "recommend:uid:"
    #: 管理写操作（Phase 16）。按操作者的内部 user_id 计。
    admin_write = "admin:uid:"
    #: "测试连接"（Phase 17 补充 BYOK）。按操作者计：它每次都会真的调用一次供应商。
    model_test = "model:test:uid:"
    #: 本人数据导出（Phase 19）。按用户计：同步生成文件，属于低频操作。
    export_user = "export:uid:"
    #: 自助删号（Phase 19）。带密码确认，必须有上限防止当成撞库入口。
    account_delete = "account:delete:uid:"
    #: 找回密码申请（Phase 19）。按 IP 与邮箱指纹各计一次。
    password_reset_ip = "reset:ip:"
    password_reset_account = "reset:acct:"
    #: 购物平台搜索 / 同款推荐（Phase 21）。按用户计，上限见 SHOPPING_USER_POLICY。
    shopping_user = "shop:uid:"


#: key 前缀 → (limit, window)。`allow()` 按它取策略；缺一项就只能靠调用方传参，
#: 而调用方传参正是"每个路由各写一套"的起点。
_POLICIES: Final[dict[str, tuple[int, timedelta]]] = {
    KeyKind.global_ip.value: GLOBAL_IP_POLICY,
    KeyKind.login_ip.value: LOGIN_IP_POLICY,
    KeyKind.login_account.value: LOGIN_IP_POLICY,  # 账号维度的窗口与 IP 一致：1 分钟
    KeyKind.register_ip.value: REGISTER_IP_POLICY,
    KeyKind.csrf_session.value: CSRF_SESSION_POLICY,
    KeyKind.recommend_user.value: RECOMMEND_USER_POLICY,
    KeyKind.admin_write.value: ADMIN_WRITE_POLICY,
    KeyKind.model_test.value: MODEL_TEST_POLICY,
    KeyKind.account_delete.value: ACCOUNT_DELETE_POLICY,
    KeyKind.shopping_user.value: SHOPPING_USER_POLICY,
}


@dataclass(frozen=True)
class Decision:
    """`hit()` 的结果。纯数据，测试可直接断言，不需要真的 `sleep`。"""

    allowed: bool
    #: 被拒绝时"还要等多少秒"，允许时为 0
    retry_after: int
    #: 本次之后窗口内还剩多少次（被拒绝时为 0）
    remaining: int


class RateLimiter(Protocol):
    """限流器接口（§11.2）。换存储时只换实现，路由与服务代码不动。"""

    def hit(self, key: str, *, limit: int, window: timedelta) -> Decision:
        """记一次命中并判定。窗口内的第 `limit + 1` 次被拒绝。"""
        ...

    def allow(self, key: str) -> Decision:
        """按 key 前缀取策略后 `hit()` —— 路由只调这个。"""
        ...

    def record_failure(self, key: str) -> None:
        """记一次**业务失败**（登录口令错 / 邮箱不存在），用于折算退避。"""
        ...

    def backoff_remaining(self, key: str) -> int:
        """还要等多少秒才能再试；0 表示可以立刻试。"""
        ...

    def reset(self, key: str) -> None:
        """清掉该 key 的失败计数（协议要求的能力；见 `login` 路由的说明）。"""
        ...


@dataclass
class _FailureState:
    count: int
    at: float


class MemoryRateLimiter:
    """进程内实现：滑动窗口（`deque` 时间戳）+ 连续失败退避。

    ## 并发

    用 `threading.Lock` 而不是 `asyncio.Lock`：本模块的方法都是同步的，而 FastAPI
    会把同步依赖丢到线程池里执行 —— 多个请求可能同时进来。协程锁在这里既加不上
    （没有 `await` 点）也保护不了。

    ## 内存

    每个 key 只保留窗口内的时间戳；窗口滑过后桶变空即删除。失败计数表按 key 累积，
    但只在"确实失败过"的账号上留一条小记录，且 15 分钟无失败即清（下一次访问时惰性清理）。
    本阶段没有做"表大小上限"——单实例、开放注册量级下它不构成风险；**多实例场景本就不成立**。
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._failures: dict[str, _FailureState] = {}
        self._lock = threading.Lock()

    # -- 窗口 -------------------------------------------------------------

    def hit(self, key: str, *, limit: int, window: timedelta) -> Decision:
        if limit < 1:  # pragma: no cover - 策略表里都是正数，防的是将来改错
            raise ConfigurationError(f"限流上限必须 ≥ 1（key={key}, limit={limit}）")

        now = self._clock()
        horizon = now - window.total_seconds()

        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
            else:
                while bucket and bucket[0] <= horizon:
                    bucket.popleft()

            if len(bucket) >= limit:
                wait = bucket[0] + window.total_seconds() - now
                # 至少 1 秒：`Retry-After: 0` 等于让客户端立刻重试，那不是限流
                self._hits[key] = bucket
                return Decision(False, max(1, math.ceil(wait)), 0)

            bucket.append(now)
            self._hits[key] = bucket
            return Decision(True, 0, limit - len(bucket))

    def allow(self, key: str) -> Decision:
        limit, window = policy_for(key)
        return self.hit(key, limit=limit, window=window)

    # -- 退避 -------------------------------------------------------------

    def record_failure(self, key: str) -> None:
        now = self._clock()
        with self._lock:
            state = self._failures.get(key)
            if state is None or now - state.at > FAILURE_RESET_SECONDS:
                state = _FailureState(count=0, at=now)
            state.count += 1
            state.at = now
            self._failures[key] = state

    def backoff_remaining(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            state = self._failures.get(key)
            if state is None:
                return 0
            if now - state.at > FAILURE_RESET_SECONDS:
                # 15 分钟没有新的失败 → 清零（§11.3）。惰性清理，不需要定时任务。
                self._failures.pop(key, None)
                return 0
            if state.count < LOGIN_FAILURE_THRESHOLD:
                return 0
            # 指数退避：第 5 次失败后 1s、第 6 次 2s、第 7 次 4s……封顶 300s。
            # 指数先夹住再移位：`count` 被刷到极大时，2 ** count 会把内存打爆。
            exponent = min(state.count - LOGIN_FAILURE_THRESHOLD, 20)
            delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS << exponent)
            remaining = delay - (now - state.at)
            return 0 if remaining <= 0 else math.ceil(remaining)

    def consecutive_failures(self, key: str) -> int:
        """仅供测试与排障：该 key 当前的连续失败次数。"""
        with self._lock:
            state = self._failures.get(key)
            if state is None:
                return 0
            if self._clock() - state.at > FAILURE_RESET_SECONDS:
                self._failures.pop(key, None)
                return 0
            return state.count

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._failures.pop(key, None)


def policy_for(key: str) -> tuple[int, timedelta]:
    """按前缀取策略。**未知前缀直接抛错** —— 静默放行等于没有限流。"""
    for prefix, policy in _POLICIES.items():
        if key.startswith(prefix):
            return policy
    raise ConfigurationError(f"未知的限流 key（没有对应策略）：{key!r}")


# ---------------------------------------------------------------------------
# key 构造（**唯一入口**）
# ---------------------------------------------------------------------------


def rate_limit_key(
    kind: KeyKind,
    *,
    ip: str | None = None,
    email: str | None = None,
    session_id: int | None = None,
    user_id: int | None = None,
) -> str:
    """构造限流 key。全仓库只有这一个地方拼 key。

    `email` 会被规范化后哈希（`sha256` 前 32 个十六进制字符）：计数表里**不留明文
    邮箱**（§11.2），同时保证"同一个邮箱的不同大小写写法"落到同一条计数上。
    """
    parts = {
        name: value
        for name, value in (
            ("ip", ip),
            ("email", email),
            ("session_id", session_id),
            ("user_id", user_id),
        )
        if value is not None
    }
    if len(parts) != 1:
        raise ValueError(f"限流 key 必须且只能由一个维度构成（kind={kind!r}）：{parts!r}")

    if ip is not None:
        return f"{kind.value}{ip}"
    if session_id is not None:
        return f"{kind.value}{session_id}"
    if user_id is not None:
        # 内部自增 id 不是 PII，可以直接进 key（邮箱才必须哈希）
        return f"{kind.value}{user_id}"
    assert email is not None  # 上一行的互斥判断已保证
    digest = hashlib.sha256(_EMAIL_KEY_DOMAIN + email.strip().lower().encode()).hexdigest()[:32]
    return f"{kind.value}{digest}"


def enforce(decision: Decision) -> None:
    """把 `Decision` 翻译成 HTTP 语义：不允许就抛 429（带 `Retry-After`）。"""
    if not decision.allowed:
        raise TooManyAttempts(decision.retry_after)
