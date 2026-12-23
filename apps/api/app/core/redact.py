"""日志脱敏的**单一入口**（§12.1 / T9）。

## 为什么只能有一个入口

脱敏规则一旦散落成"每个 `logger.info` 自己写一遍正则"，就必然有一处过时：
新增一种凭据时，改了三处、漏了第四处，而漏掉的那处**不会报错** —— 它只会安静地
把令牌写进 `var/log`，然后在某次排障时被人贴进工单。所以本模块是唯一的规则表，
调用方只能 `from app.core.redact import redact_text`，不得自己写正则。

## 三层防线（缺一不可）

1. **源头不写**：审计事件只接受已经哈希/截断的字段（`app/core/audit.py`），
   任何函数签名都不收明文口令。
2. **出站过滤**：`RedactionFilter` 挂在日志 handler 上，对 `record.msg` /
   `args` / `extra_fields` 一律过一遍 `redact_text`。即使某处手滑写了
   `logger.info("token=%s", raw)`，落到输出时也会被改掉。
3. **测试用原始 record 断言**：`caplog` 看到的是**未脱敏**的 record（它不走本模块的
   handler 过滤器），因此"日志里没有密码"这条断言检验的是第 1 层。
   若只测第 2 层，一次"源头写了、过滤器救了"会被判成通过，而那正是最该修的情况。

## 覆盖什么

| 类别 | 形态 | 处置 |
|---|---|---|
| 四个头 | `cookie` / `set-cookie` / `authorization` / `x-csrf-token` | 整个值 → `<redacted>` |
| 会话令牌 | 恰好 43 字符的 base64url（`secrets.token_bytes(32)` 的形态） | → `<token>` |
| 邮箱 | 任意 `local@domain.tld` | → `<email:fp=前 8 位哈希>`（§12：只留哈希前 8 位） |
| PHC 串 | `$argon2id$v=..$m=..,t=..,p=..$salt$hash` | → `<phc>` |
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from typing import Any, Final

#: 值一律整体屏蔽的请求/响应头（小写）。它们是四种"带着就能冒充"的东西。
SENSITIVE_HEADERS: Final = frozenset({"cookie", "set-cookie", "authorization", "x-csrf-token"})

#: 替换标记。刻意用尖括号包住的固定字符串：**能被测试精确断言**，
#: 也能让人一眼看出"这里本该有值、被脱敏了"，而不是以为日志被截断。
MASK: Final = "<redacted>"
TOKEN_MASK: Final = "<token>"
PHC_MASK: Final = "<phc>"
EMAIL_MASK_TEMPLATE: Final = "<email:fp={fingerprint}>"

#: 会话令牌的精确形态：43 个 base64url 字符，且**两侧不能再接同类字符**。
#: 不加边界会命中任意长 base64 串里的一截 —— 那种"改掉一半"比不改更危险：
#: 剩下的 7 个字符仍然缩小了搜索空间，却让人以为已经处理过了。
_TOKEN_RE: Final = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")

#: 邮箱：刻意比 `validate_email_shape()` 宽 —— 脱敏宁可多杀，不可漏放。
#: 它也要命中请求体里写错的地址、URL 里的 `mailto:`、以及 `user@host` 形态的 DSN。
#:
#: ⚠️ 本地部分**刻意排除 `/` 与 `:`**：RFC 5322 的 atext 确实含 `/`，但把它放进来
#: 会让 `https://x.test/user@example.com` 整体被当成一个"邮箱"吃掉协议与主机名，
#: 结果日志里只剩 `https:<email:fp=…>` —— 安全上无害，排障时却丢了唯一有用的部分。
#: 代价是形如 `a/b@example.com` 的极罕见地址会被切成两段（后半段仍被脱敏）。
_EMAIL_RE: Final = re.compile(r"[A-Za-z0-9!#$%&'*+=?^_`{|}~.-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

#: Argon2 的 PHC 串（`argon2-cffi` 现行格式；`v=` 段在旧版本里可能缺席）。
_PHC_RE: Final = re.compile(
    r"\$argon2(?:id|i|d)\$(?:v=\d+\$)?m=\d+,t=\d+,p=\d+\$[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+"
)

#: 控制字符（含 `\r` / `\n` / `\t` / NUL）。日志里的换行可以被用来伪造整行记录 ——
#: `user_agent` 是客户端完全可控的，这一条不是洁癖。
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")

#: **带凭据的 DSN**：`scheme://user:password@host`。
#:
#: 这是本项目最现实的一条泄漏路径：SQLAlchemy / psycopg 的连接异常会把整条 URL
#: 拼进消息里，而这条消息经常被 `logger.exception` 连同堆栈一起打出来。主机名与库名
#: 留着（排障要用），只把 `user:password@` 整段掩掉。
#:
#: 用户信息段刻意写成"不含 `/`、`@`、空白、冒号"：这样 `https://example.com/a@b`
#: 里路径中的 `@` 不会被当成分隔符（匹配先撞上 `/` 就停）。
_DSN_RE: Final = re.compile(
    r"(?P<scheme>\b[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<userinfo>[^/@\s:]+)(?::[^/@\s]*)?@"
)

#: `password=...` / `api_key: ...` 这类**键值对**的键名。
#:
#: 只认这几个名字，且键名后面必须紧跟 `=` / `:`（`token_ttl=72` 不算）——
#: 放宽成"任何含 secret 的单词"会把 `secretary` 也一起吃掉。
_SECRET_KEY: Final = (
    r"password|passwd|pwd|secret|client[_-]?secret|api[_-]?key|access[_-]?key|"
    r"authorization|token"
)
_SECRET_ASSIGN_RE: Final = re.compile(
    rf"(?i)\b(?P<key>{_SECRET_KEY})\b(?P<sep>\s*[:=]\s*)"
    # 值的字符类**必须排除反斜杠**：JSON 里 `\"` 是转义引号，若把 `\` 一起吃掉，
    # 替换后那个 `"` 就变成裸引号，整条记录从合法 JSON 变成无法解析（实测会把
    # Worker 的 JSON 日志打断）。排除 `\` 后匹配停在转义序列之前，引号仍是转义的。
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;&\]}\"'\\]+)"
)

#: `Bearer <token>`。JWT 与随机串都会命中。
_BEARER_RE: Final = re.compile(r"(?i)\b(?P<scheme>bearer)\s+[A-Za-z0-9._~+/=\-]{8,}")

#: OpenAI 风格的服务端密钥（`sk-...`）。出现在日志里只可能是被粘错了。
_APIKEY_RE: Final = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}")

#: SQLAlchemy 的 `[parameters: (...)]`。
#:
#: 参数里装的是**用户内容**（衣物名称、邮箱、签名…）。语句本身只有表名列名，
#: 留着有用；参数块对排障几乎没有价值，却会整段把用户输入带进日志。
_SQL_PARAMS_RE: Final = re.compile(r"\[parameters:.*?\]", re.DOTALL)

#: PostgreSQL / psycopg 的 `DETAIL:` 行。
#:
#: CHECK 约束失败时驱动会把**整行待插入的值**拼进 DETAIL（`行包含(20879, 446,
#: 用户输入, ...)`），SQLAlchemy 再补一段 `[parameters: ...]`。两处都要掩：只掩后者，
#: 用户输入照样会从驱动自己那段里漏出去。约束名在**前一行**，因此排障信息不受影响。
_DETAIL_RE: Final = re.compile(r"(?m)^(?P<label>DETAIL:)[^\n]*")


def email_fingerprint(email: str) -> str:
    """邮箱的稳定指纹（`sha256` 前 8 位，与 §12 的口径一致）。

    与 `auth_service` 此前内联的实现**逐字节相同**（同样的规范化与哈希），
    所以历史日志里的指纹仍能对上；这就是把它收进本模块而不是另起一套的理由。
    """
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:8]


def safe_text(value: str, *, max_length: int = 255) -> str:
    """把客户端可控的字符串变成"一行、有上限"的文本。

    两件事：① 去掉控制字符（防日志行伪造）；② 截断到 `max_length`
    （与 D18 对 `user_agent` 的 255 字符口径一致）。**不做** HTML 转义 ——
    那是渲染层的责任，日志是纯文本。
    """
    cleaned = _CONTROL_RE.sub(" ", value)
    return cleaned[:max_length]


def _mask_assignment(match: re.Match[str]) -> str:
    """保留键名与分隔符，只换掉值；引号形态保持不变（否则 JSON 会变成非法）。"""
    raw = match.group("value")
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        masked = f'"{MASK}"'
    elif raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        masked = f"'{MASK}'"
    else:
        masked = MASK
    return f"{match.group('key')}{match.group('sep')}{masked}"


def redact_text(value: str) -> str:
    """对一段文本套用全部脱敏规则。顺序是刻意的。

    1. **DSN 先跑**：它要用到 `://` 与 `@` 的结构，晚一步就可能被键值规则或邮箱
       规则切开，剩下一段"看着已经处理过"的残渣。
    2. **`Bearer` 早于键值对**：否则 `Authorization: Bearer <token>` 会被键值规则
       当成"authorization 的值是 Bearer"，令牌本体反而原样留下。
    3. **PHC 早于令牌**：PHC 串内部含 base64 段落，若让 43 字符规则先跑，会把
       PHC 切成 `<token>` + 一截残渣，等于既没掩盖哈希、又留下了"参数"这一半信息。
    4. **键值对早于邮箱**：`password=user@example.com` 应当整体掩掉，而不是只把
       邮箱换成指纹。
    5. SQLAlchemy 的 `[parameters: ...]` 最后整段换掉：它内部的引号/逗号会让前面
       几条规则只擦掉一部分。
    """
    return _redact(value, assignments=True)


def redact_template(value: str) -> str:
    """脱敏一条**含 `%` 占位符**的日志模板：跳过 `key=value` 规则。

    `logger.info("token=%s", token)` 里那个 "值" 就是 `%s` 本身。键值规则把 `%s`
    换成 `<redacted>` 之后，`record.getMessage()` 会抛
    `TypeError: not all arguments converted` —— 脱敏把日志写崩了，这比泄漏更难查。

    `%s` 被真实参数替换之后，最终文本仍会过 `redact_text`（formatter 层），
    所以跳过这一条不会漏。
    """
    return _redact(value, assignments=False)


def _redact(value: str, *, assignments: bool) -> str:
    redacted = _DSN_RE.sub(lambda m: f"{m.group('scheme')}{MASK}@", value)
    redacted = _BEARER_RE.sub(lambda m: f"{m.group('scheme')} {MASK}", redacted)
    if assignments:
        redacted = _SECRET_ASSIGN_RE.sub(_mask_assignment, redacted)
    redacted = _APIKEY_RE.sub(MASK, redacted)
    redacted = _PHC_RE.sub(PHC_MASK, redacted)
    redacted = _TOKEN_RE.sub(TOKEN_MASK, redacted)
    redacted = _EMAIL_RE.sub(
        lambda m: EMAIL_MASK_TEMPLATE.format(fingerprint=email_fingerprint(m.group(0))), redacted
    )
    redacted = _SQL_PARAMS_RE.sub("[parameters: " + MASK + "]", redacted)
    return _DETAIL_RE.sub(lambda m: f"{m.group('label')} {MASK}", redacted)


def redact_value(key: str, value: Any) -> Any:
    """按键名 + 值类型脱敏单个字段（`extra_fields` 用）。

    键名命中 `SENSITIVE_HEADERS` 就整体屏蔽 —— 否则 `Cookie: wm_session=<token>`
    这种"值本身不像令牌"的内容会漏过去（例如 Cookie 头里还带着别的东西）。
    """
    if key.strip().lower() in SENSITIVE_HEADERS:
        return MASK
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(k): redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(redact_value(key, item) for item in value)
    return value


class RedactionFilter(logging.Filter):
    """挂在日志 handler 上的出站过滤器（第 2 层防线）。

    直接改写 `record`，因此对 text 与 json 两种格式都生效 —— 格式化发生在本过滤器
    之后，`JsonFormatter` 读到的已经是脱敏后的 `msg` / `args` / `extra_fields`。

    ⚠️ **它覆盖不到异常堆栈**：`exc_info` 由 formatter 在过滤器之后渲染。
    因此第 2 层由两个 formatter 补上（见 `app/core/logging.py`：先 `format()` 再
    `redact_text()`），第 3 层是 `db/session.py` 这类"把异常消息写进响应"的地方
    自己再脱一遍。第 1 层（源头不写）仍然是真正的保证：脱敏是兜底，不是许可。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # 模板用 `redact_template`：带 `%s` 的消息不能走键值规则，否则格式化会抛错
        record.msg = redact_template(str(record.msg))

        if record.args:
            if isinstance(record.args, Mapping):
                record.args = {k: redact_value(str(k), v) for k, v in record.args.items()}
            else:
                record.args = tuple(
                    redact_value("", arg) if not isinstance(arg, (int, float)) else arg
                    for arg in record.args
                )

        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, Mapping):
            record.extra_fields = {str(k): redact_value(str(k), v) for k, v in extra.items()}

        return True
