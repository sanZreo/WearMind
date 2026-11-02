#!/bin/sh
# 依赖审计（Phase 14）
#
# 分两段，刻意不混在一起：
#
#   A. **离线检查**：只读本仓库的锁文件与依赖树，不联网。默认执行。
#   B. **需要联网的漏洞查询**：会访问 PyPI / npm registry / 镜像仓库。
#      **默认不执行**，只打印命令 —— 按项目约定，联网必须先获得授权。
#
# 用法：
#   sh scripts/audit_dependencies.sh          # 只做离线检查
#   sh scripts/audit_dependencies.sh --print  # 只打印全部命令（含联网部分）

set -eu

MODE=${1:-run}
REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO_ROOT"

print_online() {
    cat <<'EOF'

# ---------- B. 需要联网（未执行，需显式授权） ----------

# 1) Python 依赖漏洞（需要安装 pip-audit，会联网解析 advisory 数据库）
uv run --with pip-audit pip-audit --requirement <(uv export --frozen --no-dev --no-emit-project)

# 2) Node 依赖漏洞（会访问 npm registry）
cd apps/web && npm audit --omit=dev; cd ../..

# 3) 锁文件里是否存在从未被解析的源 / 可疑包名（离线可做，这里列出以便复查）
grep -nE '^\s*(url|source)\s*=' uv.lock | head -20

# 4) 容器镜像漏洞（需要 docker scout / trivy，并且要拉取镜像）
#    docker scout cves wearmind/api:local
#    trivy image wearmind/web:local
EOF
}

if [ "$MODE" = "--print" ]; then
    print_online
    exit 0
fi

echo "== A. 离线检查 =="

echo "-- 1) uv.lock 与 pyproject 是否一致"
uv lock --check

echo "-- 2) 运行时依赖树（含 workspace 成员）"
uv tree --depth 1 --no-dev

echo "-- 3) 前端生产依赖树（不联网，只读本地 node_modules）"
if [ -d apps/web/node_modules ]; then
    (cd apps/web && npm ls --omit=dev --depth=0)
else
    echo "   跳过：apps/web/node_modules 不存在（未 npm ci）"
fi

echo "-- 4) 锁文件摘要（记录基线，便于下次比对）"
sha256sum uv.lock apps/web/package-lock.json

print_online

echo
echo "离线检查完成。联网部分未执行。"
