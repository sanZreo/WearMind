"""密码哈希、密码策略与邮箱工具（T1 / T5 扩充）。

设计依据：`docs/design/phase3-auth-design.md` §8 / §8.1（密码）与 §6.4（邮箱）。

本模块刻意**不依赖数据库、不依赖请求上下文**，因此可以纯函数式单测，
也便于 T5/T6 在请求层直接复用。

邮箱部分同样是纯函数，且**严格按 §6.4 只做"该做的"**：
`normalize_email` 只规范化（`strip().lower()`），`validate_email_shape`
只做形状校验。两者都不碰数据库——唯一性由 `uq_auth_identities_provider_subject`
裁决（§6.4 第 4 行），在这里做"查一下有没有重复"是 TOCTOU 漏洞。

密码部分的四条不可动摇的纪律：

1. **明文只作为参数出现。** 不进日志、不进异常消息、不进 `details`、不回显。
   `PasswordPolicyError` 的 `details` 只放机器可读的原因码与静态策略常量。
2. **参数调整只改本文件的常量。** PHC 串自带参数与盐，旧哈希仍可校验；
   登录成功后按 `verify_password` 返回的 `needs_rehash` 静默升级，
   不需要数据迁移（§8「参数可变」）。
3. **策略只在「设置/修改密码」时执行，校验时绝不执行。** 否则一旦收紧最小长度，
   存量用户会在登录时被判不合规，等于被永久锁死。
4. **`dummy_verify` 必须与真实校验同参数、做等量的实际运算。** 空函数或固定 `sleep`
   都会在参数调整后与真实路径错位，等于没有防护（§8 时间侧信道、§10.3）。

实测（2026-10-25，本机 Windows 11 / Python 3.13.14 / argon2-cffi 25.1.0）：
`time_cost=3 / memory_cost=64 MiB / parallelism=4` 下单次 `verify` 中位数 **72.2 ms**、
单次峰值内存增量 **+64.1 MiB**，均落在 §8.1 的验收区间，因此沿用设计文档的起步值，未调参。
（测量细节与"不要边采样内存边测耗时"的坑见设计文档 §8.2。）
"""

from __future__ import annotations

import string
import threading
from typing import Any, Final

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type

from app.core.config import get_settings
from app.core.errors import AppError, ConfigurationError

# --- Argon2id 参数（唯一来源；改这里就等于改策略）----------------------------
TIME_COST: Final = 3
# 65536 KiB = 64 MiB。这是**单个哈希**的总内存，与 parallelism 无关
# （实测 p=1 与 p=4 的进程峰值增量都是 64 MiB，见设计文档 §8.2）。
MEMORY_COST_KIB: Final = 64 * 1024
PARALLELISM: Final = 4
HASH_LEN: Final = 32
SALT_LEN: Final = 16

# --- 密码策略（§8 / §18 D4）------------------------------------------------
MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 128  # 按 Unicode 码点计；上限用于防 DoS（Argon2 对超长输入也要吃 CPU）

# 只挡最离谱的几个，不引入几 MB 的字典（§8）。比较时统一小写。
_COMMON_PASSWORDS: Final[frozenset[str]] = frozenset(
    {
        "password123456",
        "password12345",
        "123456789012",
        "1234567890123",
        "qwertyuiop123",
        "qwerty123456",
        "letmein123456",
        "iloveyou123456",
        "administrator1",
        "aaaaaaaaaaaa",
    }
)

_hasher: Final = PasswordHasher(
    time_cost=TIME_COST,
    memory_cost=MEMORY_COST_KIB,
    parallelism=PARALLELISM,
    hash_len=HASH_LEN,
    salt_len=SALT_LEN,
    type=Type.ID,  # 显式写死 Argon2id；不依赖库的默认值
)

# 假校验用的固定口令与其 PHC 串。**在导入时算一次而不是首次调用时算**：
# 若懒加载，第一个到达的登录请求会额外付出一次 hash 的耗时，
# 恰好就是攻击者第一次探测时所观察到的那个样本。
# 这一次计算**刻意不经过下面的并发闸门**：导入期是单线程的，没有并发可限，
# 而去读配置只会让"配置写错"变成 import 失败。
_DUMMY_PASSWORD: Final = "wearmind timing-equalization placeholder, never a real user password"
_DUMMY_PHC: Final = _hasher.hash(_DUMMY_PASSWORD)


# --- 哈希并发闸门（§8.3 / 裁决 D11）-----------------------------------------
# 每一路 Argon2 峰值约占 64 MiB。`auth_hash_concurrency` 是**实测出来的资源边界**，
# 不是调优旋钮；它的职责是让"同时有多少个哈希在跑"这件事有一个硬上限，
# 从而把进程峰值内存钉在 §8.1 的 25% 以内。

_HASH_GATE_LOCK: Final = threading.Lock()
_hash_gate: threading.BoundedSemaphore | None = None


def _hash_gate_semaphore() -> threading.BoundedSemaphore:
    """按 `auth_hash_concurrency` 限制同时执行的 Argon2 数量（进程内单例）。

    **为什么是 `threading` 而不是 `asyncio`**：Argon2 是同步的 CPU/内存密集调用，
    这段代码里没有任何 `await` 点。把 `asyncio.Semaphore` 套在同步调用外面，
    事件循环会在哈希期间被整段阻塞 —— 信号量拿不到第二个协程来比较，
    限制**完全失效**。同步代码只能用同步原语。

    **为什么懒建**：`get_settings()` 会读 `.env`。放到导入期会让"配置写错"
    表现为 import 崩掉，而不是启动时一条能读懂的报错；懒建只在第一次哈希时
    付一次构造代价。

    **边界（必须知道）**：这是**进程内**限制。uvicorn 起 N 个 worker 就是
    N × 上限，不构成全局并发控制 —— 与 §11 的限流同一个假设，不假装更强。
    """
    global _hash_gate

    gate = _hash_gate
    if gate is not None:
        return gate

    with _HASH_GATE_LOCK:
        if _hash_gate is None:
            limit = get_settings().auth_hash_concurrency
            if limit < 1:
                # 标准库**不会**拒绝 0：`BoundedSemaphore(0)` 构造成功，只是
                # `acquire()` 永久阻塞。若这里放过去，得到的是一个"所有哈希请求
                # 静默挂死、进程看着还活着"的状态 —— 比构造期崩溃难查一个数量级。
                # 配置校验（`Settings` 的 field_validator）是第一道防线，这是第二道：
                # 它防的是有人用 `model_construct` 之类绕过校验、或将来换配置来源。
                raise ConfigurationError(
                    f"AUTH_HASH_CONCURRENCY 必须 ≥ 1（当前 {limit}）："
                    "容量为 0 的信号量会让每次哈希永久阻塞"
                )
            _hash_gate = threading.BoundedSemaphore(limit)
        return _hash_gate


def reset_hash_gate() -> None:
    """丢弃缓存的信号量，下次哈希时按当前配置重建。

    测试用它让 `AUTH_HASH_CONCURRENCY` 的改动立刻生效。**不要在请求处理中调用**：
    正在闸门内等待的线程仍持有旧信号量的计数，重建会让上限短暂翻倍。
    """
    global _hash_gate
    with _HASH_GATE_LOCK:
        _hash_gate = None


class PasswordPolicyError(AppError):
    """密码不符合策略。422 属于表单校验，可以与登录失败区分（§10）。"""

    status_code = 422
    code = "validation_error"
    message = "密码不符合要求"

    def __init__(self, reason: str, **details: Any) -> None:
        # details 只放原因码与静态策略值，**永远不放用户输入**
        super().__init__(details={"reason": reason, **details})


def validate_password(password: str) -> None:
    """按 §8 的策略校验明文密码。不合规时抛 `PasswordPolicyError`。

    刻意不做大小写/符号强制（NIST SP 800-63B：长度优于复杂度规则）。
    """
    if not password.strip():
        raise PasswordPolicyError("blank")

    length = len(password)
    if length < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError("too_short", min_length=MIN_PASSWORD_LENGTH)
    if length > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError("too_long", max_length=MAX_PASSWORD_LENGTH)

    if password.lower() in _COMMON_PASSWORDS:
        raise PasswordPolicyError("too_common")


def hash_password(password: str) -> str:
    """返回 Argon2id 的 PHC 字符串（参数与盐自带，自描述）。

    写入路径（注册 / 改密）必须先过策略，所以在入口处校验一次。
    """
    validate_password(password)
    with _hash_gate_semaphore():
        return _hasher.hash(password)


def verify_password(password: str, phc: str) -> tuple[bool, bool]:
    """返回 `(是否匹配, 是否需要 rehash)`。

    `needs_rehash` 为真时，调用方应在**该次登录成功后**用 `hash_password` 重算并更新存储——
    这是参数升级的唯一路径，不做批量迁移。

    注意：这里**不**校验密码策略。老用户的口令可能短于当前最小长度，
    若在此处拦截，他们会永远登录不进来。
    """
    try:
        with _hash_gate_semaphore():
            _hasher.verify(phc, password)
    except (VerificationError, InvalidHashError):
        # 不匹配、哈希损坏、字段被截断，对外都是「不是这个口令」，
        # 由调用方统一映射成 401 invalid_credentials（§10）。
        return False, False
    return True, needs_rehash(phc)


def needs_rehash(phc: str) -> bool:
    """存储的哈希参数是否低于当前策略。无法解析的串一律视为需要重算。"""
    try:
        return _hasher.check_needs_rehash(phc)
    except InvalidHashError:
        return True


def dummy_verify() -> None:
    """等时假校验：账号不存在（或该身份没有密码哈希）时调用。

    用**同一个 `_hasher`** 对一个固定 PHC 串做一次真实校验，
    因此耗时与真实路径同量级；不返回任何信息，也不抛异常——
    它的唯一作用就是消耗等量的 CPU 与内存，抹平「响应快 = 账号不存在」（U9）。
    """
    try:
        with _hash_gate_semaphore():
            _hasher.verify(_DUMMY_PHC, _DUMMY_PASSWORD)
    except VerificationError:  # pragma: no cover - 常量正确时不可能触发
        # 真出现只可能是参数被改动却没重新生成常量；不把异常抛给登录路径，
        # 由 test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify 拦住退化。
        return


# --- 邮箱工具（§6.4）--------------------------------------------------------
MAX_EMAIL_LENGTH: Final = 254  # §6.4 第 3 行：总长上限
MAX_EMAIL_LOCAL_LENGTH: Final = 64  # §6.4 第 3 行：本地部分 1–64
MAX_EMAIL_LABEL_LENGTH: Final = 63  # DNS 单标签上限；§6.4.1 G4（D10 裁决）

# 规范化之后全串已是小写，所以这里只需要小写字母。
# 本地部分取 RFC 5322 的 atext 集合（含 `+` 别名、`_`、`%` 等常规字符）再加 `.`；
# 域名部分按 §6.4 限定为 `[a-z0-9.-]`，一个字符都不多给。
_LOCAL_ALLOWED: Final = frozenset(string.ascii_lowercase + string.digits + "!#$%&'*+-/=?^_`{|}~.")
_DOMAIN_ALLOWED: Final = frozenset(string.ascii_lowercase + string.digits + ".-")


class EmailFormatError(AppError):
    """邮箱形状不合规。422 / `validation_error`，与 `PasswordPolicyError` 同形（§10 表）。

    `details` 只放机器可读的原因码与静态边界常量，**永不回显用户输入的邮箱**（§10.2）。
    """

    status_code = 422
    code = "validation_error"
    message = "邮箱格式不正确"

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(details={"reason": reason, **details})


def normalize_email(raw: str) -> str:
    """把原始输入规范化为可写入 `auth_identities.subject` 的形态。

    实现就是 §6.4 第 2 行写死的那一条：`raw.strip().lower()`。
    **不校验、不拒绝、不修正任何内容**——`"  A@X.COM "` 在这里变成 `"a@x.com"`，
    而 `"a b@x.com"` 原样保留内部空格，留给 `validate_email_shape` 去拒绝。

    为什么必须单独成一个函数而不是散落三处：分散实现必然出现 `A@x.com` 与 `a@x.com`
    两个账号，而唯一约束 `(provider, subject)` 拦不住它们（§6.4 第 2 行、§18.3 第 2 条）。

    已知边界：`lower()` 只处理 ASCII 大小写，非 ASCII 域名的唯一性不可靠。
    Phase 3 直接不支持国际邮箱（§6.4 末尾），由 `validate_email_shape` 拒绝，不是本函数的事。
    """
    return raw.strip().lower()


def validate_email_shape(email: str) -> None:
    """校验邮箱形状；不合规抛 `EmailFormatError`，合规返回 `None`。

    **前置条件：入参必须是 `normalize_email()` 的输出。** 本函数不规范化——
    若它自己 `strip().lower()`，调用方就可能"校验通过后把原始串写进库"，
    那正是 `A@x.com` / `a@x.com` 双账号的成因。为此入参未经规范化时
    直接抛 `not_normalized`，让这类误用**立刻暴露**而不是静默吞掉。

    规则逐条对应 §6.4 第 3 行：单个 `@`；本地部分 1–64 且不以点开头/结尾、无连续点；
    域名含 `.`、仅 `[a-z0-9.-]`、无前后点；总长 ≤254。**不追求 RFC 5322 全集**——
    严格正则既不可读，也仍然会拒绝合法地址，收益为负。

    故意**不做**的事（避免与 §6.4 第 4 行打架）：不查库、不判断邮箱是否已注册。
    """
    if email == "":
        raise EmailFormatError("blank")

    # 契约检查：不规范化，只拒绝"看起来没规范化过"的输入
    if normalize_email(email) != email:
        raise EmailFormatError("not_normalized")

    if len(email) > MAX_EMAIL_LENGTH:
        raise EmailFormatError("too_long", max_length=MAX_EMAIL_LENGTH)

    parts = email.split("@")
    if len(parts) == 1:
        raise EmailFormatError("missing_at")
    if len(parts) > 2:
        raise EmailFormatError("multiple_at")

    local, domain = parts
    _validate_email_local(local)
    _validate_email_domain(domain)


def _validate_email_local(local: str) -> None:
    if not local:
        raise EmailFormatError("empty_local")
    if len(local) > MAX_EMAIL_LOCAL_LENGTH:
        raise EmailFormatError("local_too_long", max_length=MAX_EMAIL_LOCAL_LENGTH)
    if local.startswith(".") or local.endswith("."):
        raise EmailFormatError("local_edge_dot")
    if ".." in local:
        raise EmailFormatError("local_double_dot")
    # 只报原因码，不回显是哪个字符（否则等于把输入反射回去）
    if any(ch not in _LOCAL_ALLOWED for ch in local):
        raise EmailFormatError("local_char")


def _validate_email_domain(domain: str) -> None:
    if not domain:
        raise EmailFormatError("empty_domain")
    if any(ch not in _DOMAIN_ALLOWED for ch in domain):
        raise EmailFormatError("domain_char")
    if "." not in domain:
        raise EmailFormatError("domain_no_dot")
    if domain.startswith(".") or domain.endswith("."):
        raise EmailFormatError("domain_edge_dot")

    for label in domain.split("."):
        if not label:
            # 与"无前后点"不同：`x..com` 的前后点检查是过的
            raise EmailFormatError("domain_empty_label")
        if len(label) > MAX_EMAIL_LABEL_LENGTH:
            raise EmailFormatError("domain_label_too_long", max_length=MAX_EMAIL_LABEL_LENGTH)
        if label.startswith("-") or label.endswith("-"):
            raise EmailFormatError("domain_label_edge_hyphen")
