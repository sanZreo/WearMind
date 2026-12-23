#!/bin/sh
# WearMind 备份：数据库 + 私有图片（Phase 14），可选导出文件（Phase 20）
#
# 用法：
#   DATABASE_URL='postgresql+psycopg://...' \
#   UPLOAD_DIR=/data/uploads \
#   PG_DUMP=/usr/lib/postgresql/17/bin/pg_dump \
#   sh scripts/backup.sh /backups
#
#   # 需要连导出 JSON 一起备（例如马上要迁机器、想保留未过期的导出）：
#   EXPORT_DIR=/data/exports sh scripts/backup.sh /backups
#
# 输出（同一个目录，同一分钟）：
#   db-<UTC 时间>.dump         pg_dump 自定义格式（可 pg_restore 选择性恢复）
#   uploads-<UTC 时间>.tar.gz  图片目录整体（保留相对路径）
#   exports-<UTC 时间>.tar.gz  仅当设置了 EXPORT_DIR；这些文件 24h 过期、可重建
#   MANIFEST-<UTC 时间>.txt    文件名、字节数、sha256、行数与文件数
#
# 为什么 exports 是**可选**：它们有 TTL（默认 24h），过期后由 Worker 删行删文件，
# 内容也能由用户重新导出。但"可重建"不等于"不该备"——迁移机器时用户手里的
# 下载链接会失效，所以给了这个开关，而不是替运维决定。
#
# ## 一致性窗口（必须知道）
#
# 这里是"先库后文件"，两次操作之间的**秒级**窗口：
#
#   - 库里有行、文件还没打包 → 恢复后该图片缺失（表现为读取 404）。
#   - 文件已打包、行还没写 → 恢复后多一个孤儿文件（占用空间，无引用）。
#
# 这两类差异都**不会**造成数据损坏或越权读取：引用关系在库里，孤儿文件不会被
# 任何接口返回。要完全消除窗口只能停写（维护模式）后备份，本阶段不做。
#
# 备份产物含**用户数据**（衣物、推荐记录、图片），属于敏感文件：
# 不要提交、不要放进共享目录。恢复步骤见 deploy/README.md。

set -eu

OUT_DIR=${1:-}
if [ -z "$OUT_DIR" ]; then
    echo "用法: backup.sh <输出目录>" >&2
    exit 2
fi
: "${DATABASE_URL:?必须设置 DATABASE_URL}"
: "${UPLOAD_DIR:?必须设置 UPLOAD_DIR}"

PG_DUMP=${PG_DUMP:-pg_dump}
#: 可选：导出 JSON 卷。不设 = 不备份（它们是 TTL 文件，见头部说明）。
EXPORT_DIR=${EXPORT_DIR:-}
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

mkdir -p "$OUT_DIR"
DB_FILE="$OUT_DIR/db-$STAMP.dump"
UP_FILE="$OUT_DIR/uploads-$STAMP.tar.gz"
EX_FILE=""
if [ -n "$EXPORT_DIR" ]; then
    EX_FILE="$OUT_DIR/exports-$STAMP.tar.gz"
fi
MANIFEST="$OUT_DIR/MANIFEST-$STAMP.txt"

# pg_dump 失败时别留下一个 0 字节的"备份"——那比没有更危险
trap 'rm -f "$DB_FILE" "$UP_FILE" "$EX_FILE" "$MANIFEST" 2>/dev/null || true' EXIT HUP INT TERM

# 应用里的连接串是 SQLAlchemy 形态（`postgresql+psycopg://`），而 libpq 的 `pg_dump`
# 只认 `postgresql://`。这里把它拆成 PG* 环境变量：
#   - 不把整条 URL 放进 argv（同机其它进程能看到命令行）；
#   - 顺手做 URL 解码（口令里可能有 `%40` 这类编码）。
# 没有 python 时退化为 `--dbname <URI>`，并明确提示这个代价。
PG_URL=$(printf '%s' "$DATABASE_URL" | sed -e 's#^postgresql+[A-Za-z0-9_]*://#postgresql://#')
PG_URL=${PG_URL%%\?*}

if command -v python3 >/dev/null 2>&1; then PY=python3
elif command -v python >/dev/null 2>&1; then PY=python
else PY=""; fi

if [ -n "$PY" ]; then
    eval "$("$PY" - "$PG_URL" <<'PYEOF'
import shlex, sys, urllib.parse as u
url = u.urlsplit(sys.argv[1])
pairs = {
    "PGHOST": url.hostname or "",
    "PGPORT": str(url.port or ""),
    "PGUSER": u.unquote(url.username or ""),
    "PGPASSWORD": u.unquote(url.password or ""),
    "PGDATABASE": u.unquote((url.path or "/").lstrip("/")),
}
for key, value in pairs.items():
    if value:
        print(f"export {key}={shlex.quote(value)}")
PYEOF
)"
    DB_ARGS=""
else
    echo "警告：没有 python，口令会出现在 pg_dump 的命令行里。建议安装 python3。" >&2
    DB_ARGS="--dbname $PG_URL"
fi

# --format=custom: 压缩 + 支持 pg_restore 的选择性恢复
# --no-owner/--no-acl: 恢复目标环境的角色名可能不同，别把源环境的授权带过去
# shellcheck disable=SC2086  # DB_ARGS 是刻意按空/带值两种情况展开的
"$PG_DUMP" --format=custom --no-owner --no-acl --file "$DB_FILE" $DB_ARGS

# 保留目录名本身：恢复时能原样解开，不用猜"这些文件原来在哪个根下"
if [ -d "$UPLOAD_DIR" ]; then
    tar -czf "$UP_FILE" -C "$(dirname "$UPLOAD_DIR")" "$(basename "$UPLOAD_DIR")"
else
    # 目录不存在就是没有图片：也要产出一个空归档，否则恢复脚本要额外判空
    tar -czf "$UP_FILE" --files-from /dev/null
fi

if [ -n "$EX_FILE" ]; then
    if [ -d "$EXPORT_DIR" ]; then
        tar -czf "$EX_FILE" -C "$(dirname "$EXPORT_DIR")" "$(basename "$EXPORT_DIR")"
    else
        tar -czf "$EX_FILE" --files-from /dev/null
    fi
fi

{
    echo "created_at_utc=$STAMP"
    echo "db_file=$(basename "$DB_FILE") bytes=$(wc -c < "$DB_FILE")"
    echo "db_sha256=$(sha256sum "$DB_FILE" | cut -d' ' -f1)"
    echo "uploads_file=$(basename "$UP_FILE") bytes=$(wc -c < "$UP_FILE")"
    echo "uploads_sha256=$(sha256sum "$UP_FILE" | cut -d' ' -f1)"
    echo "uploads_file_count=$(find "$UPLOAD_DIR" -type f 2>/dev/null | wc -l | tr -d ' ')"
    if [ -n "$EX_FILE" ]; then
        echo "exports_file=$(basename "$EX_FILE") bytes=$(wc -c < "$EX_FILE")"
        echo "exports_sha256=$(sha256sum "$EX_FILE" | cut -d' ' -f1)"
        echo "exports_file_count=$(find "$EXPORT_DIR" -type f 2>/dev/null | wc -l | tr -d ' ')"
    else
        # 显式写"没备"，比让读 MANIFEST 的人猜"是漏了还是没有"要好
        echo "exports_file=skipped(EXPORT_DIR not set)"
    fi
} > "$MANIFEST"

trap - EXIT HUP INT TERM
echo "backup ok: $DB_FILE $UP_FILE ${EX_FILE:-exports=skipped} $MANIFEST"
