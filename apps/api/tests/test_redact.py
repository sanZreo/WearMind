"""日志脱敏的单元测试（T9；§12.1）。

## 为什么每条"没有泄漏"的断言都配一条"没被误杀"的断言

一个把所有输出都替换成 `<redacted>` 的过滤器能让**所有**"日志里没有密码"的断言通过。
没有阳性对照，那种实现与正确实现无法区分。因此本文件里每条脱敏断言都紧跟一条
"无关文本原样保留"的断言（`test_benign_text_survives` 与
`test_filter_is_not_masking_everything`）。
"""

from __future__ import annotations

import json
import logging

from app.core.redact import (
    EMAIL_MASK_TEMPLATE,
    MASK,
    PHC_MASK,
    SENSITIVE_HEADERS,
    TOKEN_MASK,
    RedactionFilter,
    email_fingerprint,
    redact_text,
    redact_value,
    safe_text,
)
from app.services.session_service import new_session_token

#: 真实形态的 PHC（`argon2-cffi` 的输出格式；这里的值不是任何人的口令）
PHC = (
    "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHR2YWx1ZQ$F1n0aQ9zXk3jYbWc7pRtUv2sLm4hGd8eKq6oZx1yNcA"
)
EMAIL = "user.name+tag@example.com"


# ---------------------------------------------------------------------------
# redact_text
# ---------------------------------------------------------------------------


def test_token_is_replaced_by_a_fixed_marker():
    token = new_session_token()

    assert redact_text(f"Set-Cookie: wm_session={token}") == (
        f"Set-Cookie: wm_session={TOKEN_MASK}"
    )


def test_token_length_is_exact_not_a_prefix_match():
    """42 与 44 字符都不是令牌形态 —— 宽度写错会把普通 base64 或短串一起杀掉。

    更重要的是反向：正则若不带两侧边界，会在**任意长**的 base64 里切掉 43 个字符，
    留下一截残渣 —— 那比不脱敏更危险（看着像处理过了）。
    """
    assert redact_text("A" * 42) == "A" * 42
    assert redact_text("A" * 44) == "A" * 44
    assert TOKEN_MASK in redact_text("A" * 43)


def test_email_becomes_a_fingerprint_not_a_deletion():
    """邮箱要替换成**可关联**的指纹，而不是直接删掉。

    §12 的口径是"哈希前 8 位"：删掉会让"同一账号的多次失败"无法串联，
    与"保留完整邮箱"一样不满足要求 —— 两头都不对才需要一条专门的用例。
    """
    redacted = redact_text(f"login failed for {EMAIL}")

    assert redacted == "login failed for " + EMAIL_MASK_TEMPLATE.format(
        fingerprint=email_fingerprint(EMAIL)
    )
    assert EMAIL not in redacted
    assert EMAIL.split("@")[0] not in redacted


def test_phc_is_masked_as_a_whole():
    """PHC 必须整体掩盖。若让 43 字符规则先跑，会留下 `$argon2id$v=19$m=65536,t=3,p=4$...`。

    那半截里带着**精确的哈希参数**（memory/time/parallelism），足以让攻击者
    按同一套参数离线爆破候选口令 —— 这正是"改了一半"比"没改"更糟的例子。
    """
    redacted = redact_text(f"secret_hash={PHC}")

    assert redacted == f"secret_hash={PHC_MASK}"
    assert "$argon2" not in redacted
    assert "m=65536" not in redacted
    assert TOKEN_MASK not in redacted, "PHC 不该被令牌规则切碎"


def test_benign_text_survives():
    """阳性对照：不包含敏感形态的文本必须**逐字**返回。

    没有这条，一个恒返回 `<redacted>` 的实现会通过上面所有断言。
    """
    for text in (
        "event=auth.login.success user_public_id=41ad948d-5ee6-4ca1-85ab-4285e6ec",
        "GET /api/v1/items -> 200 (12.3ms)",
        "清理过期会话 3 条（绝对到期后保留 30 天）",
        "A" * 42,
    ):
        assert redact_text(text) == text


def test_multiple_secrets_in_one_line_are_all_masked():
    token = new_session_token()

    redacted = redact_text(f"{EMAIL} {token} {PHC}")

    assert redacted.count(TOKEN_MASK) == 1
    assert redacted.count(PHC_MASK) == 1
    assert "<email:fp=" in redacted


# ---------------------------------------------------------------------------
# safe_text / email_fingerprint
# ---------------------------------------------------------------------------


def test_safe_text_removes_control_characters():
    """`user_agent` 是客户端完全可控的；带换行就能伪造一整行日志记录。"""
    forged = "Mozilla/5.0\n2026-10-28 WARNING app.audit: event=auth.login.success"

    cleaned = safe_text(forged)

    assert "\n" not in cleaned
    assert "2026-10-28" in cleaned, "内容本身不该被删掉，只该被压成一行"


def test_safe_text_truncates_to_the_column_width():
    """与 D18 的 `VARCHAR(255)` 口径一致：日志里的 `user_agent` 不该比库里更长。"""
    assert len(safe_text("x" * 400)) == 255


def test_email_fingerprint_is_case_and_space_insensitive():
    assert email_fingerprint(EMAIL) == email_fingerprint(f"  {EMAIL.upper()}  ")
    assert len(email_fingerprint(EMAIL)) == 8
    assert email_fingerprint(EMAIL) != email_fingerprint("other@example.com")


# ---------------------------------------------------------------------------
# redact_value（按键名）
# ---------------------------------------------------------------------------


def test_sensitive_header_names_mask_the_whole_value():
    """关键点：即使值本身**不像**令牌，也必须整体屏蔽。

    `Cookie: wm_session=<token>; theme=dark` —— 用正则去救只能救到令牌那一段，
    而 `Cookie` 这个名字本身已经说明整条都不该进日志。
    """
    for name in SENSITIVE_HEADERS:
        assert redact_value(name, "whatever-looking-value") == MASK
    assert redact_value("Cookie", "wm_session=x") == MASK
    assert redact_value("X-CSRF-Token", "<short>") == MASK


def test_non_sensitive_headers_are_still_text_redacted():
    """不敏感的头仍要过一遍文本规则 —— 否则 `Referer: https://x/u@e.com` 会漏邮箱。"""
    assert redact_value("referer", f"https://x.test/{EMAIL}") == (
        "https://x.test/" + EMAIL_MASK_TEMPLATE.format(fingerprint=email_fingerprint(EMAIL))
    )


def test_mapping_values_are_redacted_recursively():
    snapshot = {"headers": {"Cookie": "wm_session=x", "accept": "text/html"}}

    assert redact_value("headers", snapshot["headers"]) == {
        "Cookie": MASK,
        "accept": "text/html",
    }


# ---------------------------------------------------------------------------
# RedactionFilter（第 2 层防线）
# ---------------------------------------------------------------------------


def _record(msg: str, args: tuple = (), **extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="app.audit",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )
    if extra:
        record.extra_fields = extra
    return record


def test_filter_rewrites_message_args_and_extra_fields():
    token = new_session_token()
    filter_ = RedactionFilter()

    record = _record("token=%s mail=%s", args=(token, EMAIL), user_agent=token)
    assert filter_.filter(record) is True

    rendered = record.getMessage()
    assert token not in rendered
    assert EMAIL not in rendered
    assert token not in str(record.extra_fields)


def test_filter_is_not_masking_everything():
    """阳性对照：过滤器必须**放过**普通记录。

    恒返回 `False`（丢弃）或恒把内容替换掉的过滤器，会让"日志里没有密码"永远成立，
    同时让所有排障信息消失 —— 那是另一种事故。
    """
    record = _record("event=auth.login.success session_id=7")

    RedactionFilter().filter(record)

    assert "auth.login.success" in record.getMessage()
    assert "session_id=7" in record.getMessage()


def test_setup_logging_installs_the_filter_on_the_handler(client):
    """第 2 层防线真的挂上了吗？只测函数本身无法证明它被接线。"""
    handlers = logging.getLogger().handlers

    assert handlers, "root 上应当有 handler"
    assert any(
        isinstance(filter_, RedactionFilter) for handler in handlers for filter_ in handler.filters
    )


def test_assignment_rule_does_not_break_escaped_quotes():
    """JSON 日志里的 `\\"`：脱敏**不能**把反斜杠一起吃掉。

    这是容器里跑出来的真问题：键值规则的值字符类曾把 `\\` 当作普通字符，
    于是 `password=xxx\\"` 匹配到 `xxx\\`，替换后剩下裸 `"`，整条 JSON 记录
    从可解析变成 `Expecting ',' delimiter`。脱敏与"日志可被采集"必须同时成立。
    """
    line = json.dumps({"exc_text": 'RuntimeError: password=synthetic-secret"'})

    out = redact_text(line)

    assert json.loads(out)["exc_text"].endswith('<redacted>"')
    assert "synthetic-secret" not in out
