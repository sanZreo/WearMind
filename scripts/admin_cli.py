#!/usr/bin/env python
"""管理引导 CLI（WearMind Phase 16）—— 首位管理员、撤权、受控建号。

## 为什么必须是 CLI，而不是"首个注册用户自动成为管理员"

自动提权把"谁先注册"变成了"谁先拿到最高权限"，而注册口是公开的。首位管理员因此
只能由**已经能读写数据库**的人显式授予 —— 这个动作天然要求运维凭据，不需要再造
一套引导口令或引导接口。

## 口令从哪来

只用 `getpass` 两次输入（终端不回显），**不接受 `--password` 参数**：
命令行参数会进 shell 历史、进 `ps` 输出、进 CI 日志。也不生成默认口令。

## 用法

    # 首位管理员（按邮箱或 public_id 指定）
    uv run python scripts/admin_cli.py grant --email you@example.com
    uv run python scripts/admin_cli.py grant --public-id <uuid>

    # 查看 / 撤权
    uv run python scripts/admin_cli.py list-admins
    uv run python scripts/admin_cli.py revoke --public-id <uuid>

    # 受控建号（注册关闭时唯一的建号方式）
    uv run python scripts/admin_cli.py create-user --email friend@example.com

    # 离线重置口令（不验旧口令；改密后强制该用户全部会话下线）
    uv run python scripts/admin_cli.py reset-password --email you@example.com
    uv run python scripts/admin_cli.py reset-password --public-id <uuid>

    # 清理过期审计（默认保留期来自 ADMIN_AUDIT_RETENTION_DAYS）
    uv run python scripts/admin_cli.py purge-audit

所有写操作都会写 `admin_audit_log`（`request_id` 记为 `cli`），与后台操作同表可查。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import uuid
from pathlib import Path

# apps/api 必须在 sys.path 上，否则 `import app` 找不到（不依赖安装）
API_ROOT = Path(__file__).resolve().parents[1] / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

from app.core.config import Settings
from app.core.errors import AppError
from app.models import AuthIdentity, User
from app.models.enums import UserRole, UserStatus
from app.services import admin_service
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

#: CLI 在审计里留下的操作者标识。没有"人"可记时用它，保证审计行仍然读得懂。
CLI_ACTOR = "cli"


def _settings() -> Settings:
    """从 `apps/api/.env` 读配置。

    不用 `get_settings()`：那个读"当前工作目录下的 .env"，而本脚本约定从仓库根运行，
    根目录并没有那个文件 —— 于是会得到一个"DATABASE_URL 未配置"的假错误。
    """
    return Settings(_env_file=str(API_ROOT / ".env"))


def _session_factory(settings: Settings) -> sessionmaker[Session]:
    if not settings.database_configured:
        sys.exit("[FAIL] apps/api/.env 里没有 DATABASE_URL，无法连接数据库")
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _mask_email(email: str | None) -> str | None:
    if not email:
        return None
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain:
        return "***"
    return f"{local[0]}***@{domain}"


def _find_by_email(db: Session, email: str) -> User | None:
    from app.core.security import normalize_email

    normalized = normalize_email(email)
    identity = db.execute(
        select(AuthIdentity).where(
            AuthIdentity.provider == "password", AuthIdentity.subject == normalized
        )
    ).scalar_one_or_none()
    if identity is None:
        return None
    return db.get(User, identity.user_id)


def _resolve_target(db: Session, args: argparse.Namespace) -> User:
    if args.public_id:
        try:
            public_id = uuid.UUID(args.public_id)
        except ValueError:
            sys.exit("[FAIL] --public-id 不是合法 UUID")
        user = admin_service.get_user_by_public_id(db, public_id)
    elif args.email:
        user = _find_by_email(db, args.email)
    else:
        sys.exit("[FAIL] 需要 --email 或 --public-id 指定用户")
    if user is None:
        sys.exit("[FAIL] 找不到该用户（请确认邮箱或 public_id）")
    return user


def _confirm(prompt: str, *, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        sys.exit("[FAIL] 非交互终端下必须显式加 --yes 确认（这是防止误操作的那道闸）")
    answer = input(f"{prompt} 输入 yes 确认：").strip().lower()
    if answer != "yes":
        sys.exit("[取消] 未做任何修改")


def _read_password_twice(min_length: int = 8) -> str:
    """两次输入口令（不回显）；不一致或过短则退出，绝不回落成默认口令。"""
    try:
        first = getpass.getpass("新密码（不回显）: ")
        second = getpass.getpass("再输一次   （不回显）: ")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n[取消] 已中止")
    if first != second:
        sys.exit("[FAIL] 两次输入不一致")
    if len(first) < min_length:
        sys.exit(f"[FAIL] 口令长度不足 {min_length} 位")
    return first


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------


def cmd_grant(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    with session_factory() as db:
        target = _resolve_target(db, args)
        print(f"目标：public_id={target.public_id} 角色={target.role} 状态={target.status}")
        _confirm("即将把该账号授予管理员权限。", assume_yes=args.yes)
        updated = admin_service.grant_role(
            db, actor_public_id=CLI_ACTOR, target_public_id=target.public_id
        )
        print(f"[OK] 已授予管理员：public_id={updated.public_id} role={updated.role}")
        print("     审计：admin_audit_log（action=role.grant, actor=cli）")
    return 0


def cmd_revoke(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    with session_factory() as db:
        target = _resolve_target(db, args)
        print(f"目标：public_id={target.public_id} 角色={target.role} 状态={target.status}")
        _confirm("即将撤销该账号的管理员权限。", assume_yes=args.yes)
        try:
            updated = admin_service.revoke_role(
                db, actor_public_id=CLI_ACTOR, target_public_id=target.public_id
            )
        except AppError as exc:
            print(f"[FAIL] {exc.message}（{exc.code}）")
            return 1
        print(f"[OK] 已撤销管理员：public_id={updated.public_id} role={updated.role}")
    return 0


def cmd_create_user(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    if not args.email:
        sys.exit("[FAIL] 需要 --email")
    print(f"将为 {_mask_email(args.email)} 创建账号；口令由你输入，脚本不保存也不回显。")
    password = _read_password_twice()
    with session_factory() as db:
        try:
            user = admin_service.create_user_for_trial(
                db,
                actor_public_id=CLI_ACTOR,
                email=args.email,
                password=password,
                display_name=args.name,
            )
        except AppError as exc:
            print(f"[FAIL] {exc.message}（{exc.code}）")
            return 1
        print(f"[OK] 已创建账号：public_id={user.public_id} 角色={user.role} 状态={user.status}")
        print("     请用你自己的渠道把口令交给对方；本脚本不打印口令。")
    return 0


def cmd_reset_password(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    """离线重置口令：不验旧口令（用户忘了口令正是走这条路的唯一原因）。

    新口令同样两次输入、不回显、走完整口令策略；改密后撤销该用户**全部**会话
    （`reason=password_reset`），并写 `user.reset_password` 审计。
    """
    with session_factory() as db:
        target = _resolve_target(db, args)
        print(f"目标：public_id={target.public_id} 角色={target.role} 状态={target.status}")
        _confirm("即将重置该账号的口令并强制下线其全部会话。", assume_yes=args.yes)
        password = _read_password_twice()
        try:
            revoked = admin_service.reset_password(
                db,
                actor_public_id=CLI_ACTOR,
                target_public_id=target.public_id,
                new_password=password,
            )
        except AppError as exc:
            print(f"[FAIL] {exc.message}（{exc.code}）")
            return 1
        print(f"[OK] 已重置口令：public_id={target.public_id}，撤销会话 {revoked} 个")
        print("     审计：admin_audit_log（action=user.reset_password, actor=cli）")
        print("     请用你自己的渠道把新口令交给对方；本脚本不打印口令。")
    return 0


def cmd_list_admins(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    with session_factory() as db:
        rows = db.execute(
            select(User).where(User.role == UserRole.admin.value).order_by(User.id)
        ).scalars()
        count = 0
        for user in rows:
            count += 1
            print(
                f"public_id={user.public_id} 状态={user.status} "
                f"展示名={user.display_name or '-'} 创建于={user.created_at:%Y-%m-%d}"
            )
        active = db.execute(
            select(User).where(
                User.role == UserRole.admin.value, User.status == UserStatus.active.value
            )
        ).scalars()
        active_count = sum(1 for _ in active)
        print(f"--- 管理员 {count} 个，其中有效（active）{active_count} 个")
        if count and active_count == 0:
            print("[WARN] 没有任何有效管理员：后台将无人可进，请用 grant 重新授予")
    return 0


def cmd_find(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    with session_factory() as db:
        target = _resolve_target(db, args)
        print(
            f"public_id={target.public_id} 角色={target.role} 状态={target.status} "
            f"展示名={target.display_name or '-'}"
        )
    return 0


def cmd_purge_audit(session_factory: sessionmaker[Session], args: argparse.Namespace) -> int:
    with session_factory() as db:
        deleted = admin_service.purge_audit(db, retention_days=args.days)
        print(f"[OK] 已清理 {deleted} 条超过 {args.days} 天的审计记录")
    return 0


#: 子命令表。值与函数名一一对应，便于 `--help` 与测试断言。
COMMANDS = {
    "grant": cmd_grant,
    "revoke": cmd_revoke,
    "create-user": cmd_create_user,
    "reset-password": cmd_reset_password,
    "list-admins": cmd_list_admins,
    "find": cmd_find,
    "purge-audit": cmd_purge_audit,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="admin_cli.py",
        description="WearMind 管理引导 CLI（首位管理员 / 撤权 / 受控建号）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_target(p: argparse.ArgumentParser) -> None:
        p.add_argument("--public-id", help="用户对外标识（UUID）")
        p.add_argument("--email", help="用户邮箱（会被规范化后查询；不会打印到输出）")
        p.add_argument("--yes", action="store_true", help="跳过交互确认（CI 用；慎用）")

    add_target(sub.add_parser("grant", help="授予管理员权限"))
    add_target(sub.add_parser("revoke", help="撤销管理员权限（不允许撤掉最后一个有效管理员）"))
    add_target(sub.add_parser("find", help="按邮箱或 public_id 查看一个账号"))
    add_target(
        sub.add_parser("reset-password", help="离线重置用户口令，并撤销其全部会话")
    )

    create = sub.add_parser("create-user", help="受控创建账号（口令两次输入，不回显）")
    create.add_argument("--email", required=True)
    create.add_argument("--name", help="展示名（可选）")

    sub.add_parser("list-admins", help="列出全部管理员及有效数量")

    purge = sub.add_parser("purge-audit", help="按保留期清理管理审计")
    purge.add_argument("--days", type=int, default=None, help="保留天数（默认取配置）")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = _settings()
    if args.command == "purge-audit" and args.days is None:
        args.days = settings.admin_audit_retention_days

    factory = _session_factory(settings)
    handler = COMMANDS[args.command]
    try:
        return handler(factory, args)
    except AppError as exc:
        # 只打业务错误的三要素，不带堆栈（堆栈里可能出现 DSN）
        print(f"[FAIL] {exc.message}（{exc.code}）")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
