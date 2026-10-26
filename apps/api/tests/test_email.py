"""T1 收尾：邮箱工具（`normalize_email` / `validate_email_shape`）的单测。

设计依据：`docs/design/phase3-auth-design.md` §6.4，全部规则逐条来自该表第 3 行，
不做"更严格更安全"的自我加码——那是产品规则，不是实现细节。

本文件的断言都**能失败**：改坏 `app/core/security.py` 里任何一条分支，
下面对应的用例会红（变异实验记录见报告 §4）。

一个刻意的设计选择写在这里，避免被当成遗漏：
`validate_email_shape` **不规范化**入参，入参未规范化时抛 `not_normalized`。
若它自己 `strip().lower()`，调用方就可能"校验通过后把原始串写进库"，
于是 `A@x.com` 与 `a@x.com` 变成两个账号，而唯一约束拦不住（§6.4 第 2 行）。
"""

from __future__ import annotations

import json

import pytest
from app.core.errors import register_exception_handlers
from app.core.security import (
    MAX_EMAIL_LENGTH,
    MAX_EMAIL_LOCAL_LENGTH,
    EmailFormatError,
    normalize_email,
    validate_email_shape,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

# 本地部分 64 / 域名 189 → 64 + 1 + 189 = 254，正好顶到上限
_LOCAL_64 = "a" * MAX_EMAIL_LOCAL_LENGTH
_DOMAIN_189 = ".".join(["b" * 63, "c" * 63, "d" * 61])
_EMAIL_254 = f"{_LOCAL_64}@{_DOMAIN_189}"
# 只把最后一个标签加宽 1 个字符，其它全不变 → 255
_EMAIL_255 = f"{_LOCAL_64}@{'.'.join(['b' * 63, 'c' * 63, 'd' * 62])}"

# 用于"不回显"断言。必须全小写：入参已是规范形态，否则会先撞 not_normalized
_MARKER = "zzmailsecretzz"


# --- normalize_email -------------------------------------------------------


def test_normalize_strips_and_lowercases() -> None:
    assert normalize_email("  Alice@Example.COM  ") == "alice@example.com"
    assert normalize_email("\tA@B.cn\n") == "a@b.cn"


def test_normalize_is_idempotent() -> None:
    once = normalize_email("  Mixed@Case.ORG ")
    assert normalize_email(once) == once


def test_normalize_does_not_repair_inner_content() -> None:
    # 只动首尾与大小写；内部空格必须原样留着，让格式校验去拒绝。
    # 若这里顺手把内部空格也去掉，就会把两个不同的输入折叠成同一个账号。
    assert normalize_email(" a b@x.com ") == "a b@x.com"
    assert normalize_email("a@x .com") == "a@x .com"


def test_normalize_of_blank_is_empty_string_not_an_exception() -> None:
    assert normalize_email("") == ""
    assert normalize_email("   ") == ""


# --- validate_email_shape：合法输入 ---------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        "a@x.com",
        "alice@example.com",
        "alice.smith@example.co.uk",
        "a+b@example.com",  # `+` 别名，现实中很常见
        "o'brien@example.com",
        "user_name@example.com",
        "user-name@example.com",
        "a1@x.io",
        "123@456.com",
        f"{_LOCAL_64}@example.com",  # 本地部分正好 64
        f"a@{'b' * 63}.com",  # 标签正好 63
        _EMAIL_254,  # 总长正好 254
    ],
)
def test_accepted_shapes(email: str) -> None:
    assert normalize_email(email) == email, "合法用例本身必须已经是规范形态"
    validate_email_shape(email)  # 不抛异常即为通过


# --- validate_email_shape：非法输入 ---------------------------------------


@pytest.mark.parametrize(
    ("email", "reason"),
    [
        ("", "blank"),
        # 未规范化的三种典型形态：大写、首尾空白、换行
        ("Alice@example.com", "not_normalized"),
        (" alice@example.com", "not_normalized"),
        ("alice@example.com ", "not_normalized"),
        ("alice@example.com\n", "not_normalized"),
        ("   ", "not_normalized"),
        # 单个 @
        ("alice.example.com", "missing_at"),
        ("alice@@example.com", "multiple_at"),
        ("alice@ex@ample.com", "multiple_at"),
        # 本地部分
        ("@example.com", "empty_local"),
        (".alice@example.com", "local_edge_dot"),
        ("alice.@example.com", "local_edge_dot"),
        ("al.ice..smith@example.com", "local_double_dot"),
        ("a b@example.com", "local_char"),
        ("用户@example.com", "local_char"),
        ("alice@exa\nmple.com", "domain_char"),
        ("ali\nce@example.com", "local_char"),
        # 域名
        ("alice@", "empty_domain"),
        ("alice@example", "domain_no_dot"),
        ("alice@.example.com", "domain_edge_dot"),
        ("alice@example.com.", "domain_edge_dot"),
        ("alice@exa..mple.com", "domain_empty_label"),
        ("alice@exa_mple.com", "domain_char"),
        ("alice@例子.com", "domain_char"),
        ("alice@-.com", "domain_label_edge_hyphen"),
        ("alice@example-.com", "domain_label_edge_hyphen"),
        # 长度
        (f"{'a' * (MAX_EMAIL_LOCAL_LENGTH + 1)}@example.com", "local_too_long"),
        (f"a@{'b' * 64}.com", "domain_label_too_long"),
        (_EMAIL_255, "too_long"),
    ],
)
def test_rejected_shapes(email: str, reason: str) -> None:
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape(email)

    assert excinfo.value.details["reason"] == reason


# --- 边界：逐一钉死，避免将来"顺手放宽" ---------------------------------


def test_local_length_boundary_is_exactly_64() -> None:
    validate_email_shape(f"{'a' * 64}@example.com")
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape(f"{'a' * 65}@example.com")

    assert excinfo.value.details == {"reason": "local_too_long", "max_length": 64}


def test_total_length_boundary_is_exactly_254() -> None:
    assert len(_EMAIL_254) == MAX_EMAIL_LENGTH == 254
    assert len(_EMAIL_255) == 255

    validate_email_shape(_EMAIL_254)
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape(_EMAIL_255)

    assert excinfo.value.details == {"reason": "too_long", "max_length": 254}


def test_domain_label_length_boundary_is_exactly_63() -> None:
    validate_email_shape(f"a@{'b' * 63}.com")
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape(f"a@{'b' * 64}.com")

    assert excinfo.value.details == {"reason": "domain_label_too_long", "max_length": 63}


def test_empty_domain_and_no_dot_are_distinguished() -> None:
    # 两者都"看起来像没有域名"，但成因不同；分开报是为了将来前端能给出准确提示
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape("alice@")
    assert excinfo.value.details["reason"] == "empty_domain"

    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape("alice@example")
    assert excinfo.value.details["reason"] == "domain_no_dot"


# --- 不回显：与 §10.2 同一条纪律 -----------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        f"{_MARKER} x@example.com",  # local_char
        f"{_MARKER}{'a' * 300}@example.com",  # too_long
        f"alice@{_MARKER}..com",  # domain_empty_label
    ],
)
def test_error_never_echoes_the_email(email: str) -> None:
    with pytest.raises(EmailFormatError) as excinfo:
        validate_email_shape(email)

    error = excinfo.value
    haystacks = {
        "str": str(error),
        "repr": repr(error),
        "args": repr(error.args),
        "message": error.message,
        "details": json.dumps(error.details, ensure_ascii=False),
    }
    for name, text in haystacks.items():
        assert _MARKER not in text, f"{name} 回显了邮箱"


# --- 错误映射：422 / validation_error，且响应体同样不回显 ------------------


def test_email_format_error_maps_to_422_without_echo() -> None:
    app = FastAPI()
    register_exception_handlers(app)
    offending = f"{_MARKER} x@example.com"

    @app.get("/probe")
    def probe() -> dict[str, str]:
        validate_email_shape(offending)
        return {"ok": "true"}

    with TestClient(app) as client:
        response = client.get("/probe")

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"] == {"reason": "local_char"}
    assert _MARKER not in response.text
