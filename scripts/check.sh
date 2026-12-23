#!/bin/sh
# 统一校验入口（Phase 20）
#
# 用法：
#   sh scripts/check.sh            # 后端 lint + 测试，前端类型 / lint / 生产构建
#   sh scripts/check.sh --fast     # 只做静态检查（ruff + tsc + eslint），不跑测试与构建
#   sh scripts/check.sh --backend  # 只跑后端（ruff + pytest）
#   sh scripts/check.sh --frontend # 只跑前端（tsc + eslint + build）
#
# 为什么需要它：Phase 20 盘点时 1100+ 条测试、tsc、eslint、next build 全靠人记着跑。
# 少跑一项不会有任何提示，直到发布前才发现。把命令固化成一条，比写在文档里可靠。
#
# ## 测试数据落在哪
#
# 默认**不碰** `apps/api/.env` 指向的 schema：脚本从同一份配置派生
# `TEST_DATABASE_URL`，把 `search_path` 指到 `wm_check`，并在需要时创建它。
# 已显式设置 `TEST_DATABASE_URL` 时按你的来（CI 里通常这么做）。
#
# 脚本**不删除** `wm_check`：失败时它是最好的现场。确认无用后手工：
#   DROP SCHEMA wm_check CASCADE;

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO_ROOT"

MODE=${1:-all}
case "$MODE" in
    all | --fast | --backend | --frontend) ;;
    -h | --help)
        sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    *)
        echo "未知参数：$MODE（可用：--fast / --backend / --frontend）" >&2
        exit 2
        ;;
esac

need() {
    if ! command -v "$1" >/dev/null 2>&1; then
        echo "缺少命令：$1" >&2
        exit 2
    fi
}

need uv

# ---------------------------------------------------------------------------
# 后端
# ---------------------------------------------------------------------------

run_backend() {
    echo "== ruff =="
    uv run ruff check apps/api apps/worker

    if [ "$MODE" = "--fast" ] || [ "$MODE" = "--frontend" ]; then
        return 0
    fi

    if [ -z "${TEST_DATABASE_URL:-}" ]; then
        if [ ! -f apps/api/.env ]; then
            echo "apps/api/.env 不存在，且未设置 TEST_DATABASE_URL" >&2
            exit 2
        fi
        # 只看 DATABASE_URL 这一行；**不打印**任何配置值
        TEST_DATABASE_URL=$(uv run python - <<'PY'
from pathlib import Path

line = next(
    l
    for l in Path("apps/api/.env").read_text(encoding="utf-8").splitlines()
    if l.strip().startswith("DATABASE_URL=")
)
url = line.split("=", 1)[1].strip()
sep = "&" if "?" in url else "?"
print(f"{url}{sep}options=-csearch_path%3Dwm_check")
PY
)
        export TEST_DATABASE_URL
        echo "target schema: wm_check（从 apps/api/.env 派生）"

        echo "== schema =="
        uv run python - <<'PY'
import os

import psycopg
from sqlalchemy.engine import make_url

url = make_url(os.environ["TEST_DATABASE_URL"])
dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
    cur.execute("CREATE SCHEMA IF NOT EXISTS wm_check")
print("schema wm_check ready")
PY
    else
        # 调用方自己负责目标库/ schema：脚本不创建、也不假设名字
        echo "target schema: 由 TEST_DATABASE_URL 指定"
    fi

    echo "== alembic =="
    # 关键：alembic 读的是 **DATABASE_URL**，不是 TEST_DATABASE_URL。
    # 不覆盖它会迁到 `apps/api/.env` 指向的真实库，而测试连的是空 schema ——
    # 结果是一片 `s`，脚本还报 ok。这个坑在 Phase 20 真实踩过一次。
    (cd apps/api && DATABASE_URL="$TEST_DATABASE_URL" uv run alembic upgrade head)

    echo "== 前置断言 =="
    # 迁移必须落在测试真正连的那个 schema 上；否则拒绝继续跑（skip 不是通过）
    uv run python - <<'PY'
import os

import psycopg
from sqlalchemy.engine import make_url

url = make_url(os.environ["TEST_DATABASE_URL"])
dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
with psycopg.connect(dsn) as conn, conn.cursor() as cur:
    cur.execute("select to_regclass('users')")
    if cur.fetchone()[0] is None:
        raise SystemExit(
            "目标 schema 里没有 users 表：迁移没有落在这里，拒绝把 skip 当通过"
        )
print("target schema has tables")
PY

    echo "== pytest =="
    # `-o addopts=`：项目默认带 -q，汇总行会被吃掉（Phase 20 踩过）
    #
    # 不用 `--basetemp` 指到工作区：测试会删自己的临时文件，而工作区里的批量删除
    # 可能触发宿主的安全钩子（一次删几十个文件），表现为用例莫名失败。
    # 系统临时目录是 pytest 的默认位置，也是这些用例一直验证过的位置。
    uv run pytest apps/api/tests -o addopts= -p no:cacheprovider
}

# ---------------------------------------------------------------------------
# 前端
# ---------------------------------------------------------------------------

run_frontend() {
    if [ ! -d apps/web/node_modules ]; then
        echo "apps/web/node_modules 不存在：先 cd apps/web && npm ci" >&2
        exit 2
    fi

    echo "== tsc =="
    (cd apps/web && npx tsc --noEmit)

    echo "== eslint =="
    (cd apps/web && npx eslint .)

    if [ "$MODE" = "--fast" ] || [ "$MODE" = "--backend" ]; then
        return 0
    fi

    echo "== next build =="
    # 构建**不指向**任何真实后端：默认同源基址，产物与域名无关
    (cd apps/web && NEXT_TELEMETRY_DISABLED=1 npx next build)
}

case "$MODE" in
    --backend)
        run_backend
        ;;
    --frontend)
        run_frontend
        ;;
    all | --fast)
        run_backend
        run_frontend
        ;;
esac

echo "check ok ($MODE)"
