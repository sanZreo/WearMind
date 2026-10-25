"""密码哈希与密码策略（T1）。

设计依据：`docs/design/phase3-auth-design.md` §8 与 §8.1。

本模块刻意**不依赖数据库、不依赖请求上下文**，因此可以纯函数式单测，
也便于 T5/T6 在请求层直接复用。

四条不可动摇的纪律：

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

from typing import Any, Final

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type

from app.core.errors import AppError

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
_DUMMY_PASSWORD: Final = "wearmind timing-equalization placeholder, never a real user password"
_DUMMY_PHC: Final = _hasher.hash(_DUMMY_PASSWORD)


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
    return _hasher.hash(password)


def verify_password(password: str, phc: str) -> tuple[bool, bool]:
    """返回 `(是否匹配, 是否需要 rehash)`。

    `needs_rehash` 为真时，调用方应在**该次登录成功后**用 `hash_password` 重算并更新存储——
    这是参数升级的唯一路径，不做批量迁移。

    注意：这里**不**校验密码策略。老用户的口令可能短于当前最小长度，
    若在此处拦截，他们会永远登录不进来。
    """
    try:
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
        _hasher.verify(_DUMMY_PHC, _DUMMY_PASSWORD)
    except VerificationError:  # pragma: no cover - 常量正确时不可能触发
        # 真出现只可能是参数被改动却没重新生成常量；不把异常抛给登录路径，
        # 由 test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify 拦住退化。
        return
