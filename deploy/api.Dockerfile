# WearMind API + Worker 镜像（同一个代码库的两个入口）
#
# 为什么 api 与 worker 共用一个镜像：它们共享 `app/`（配置、模型、仓储、存储层）
# 与同一份 `.env`。拆成两个镜像只会让"配置在两处漂移"变成可能，而镜像大小不是
# 这里的目标。差别只在 `command`（见 compose.yaml）。
#
# 构建上下文是**仓库根**（compose.yaml 里 `context: ..`）：需要 workspace 根的
# `pyproject.toml` 与 `uv.lock`，否则装出来的依赖版本和测试环境不一致。

FROM python:3.13-slim

# 不产生 .pyc：容器根文件系统是只读的（compose 里 read_only: true），
# 写不进去只会每次启动都报一堆 warning。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

# uv 的官方镜像里只有一个静态二进制；COPY 出来比自己 pip install uv 更快、
# 也不会在最终镜像里留下一层构建缓存。
COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /usr/local/bin/uv

# 固定的非 root 身份。uid/gid 写死而不是让系统分配：命名卷的属主在首次创建时
# 从镜像目录继承，换一个 uid 就会让已存在的卷变成"能读不能写"。
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

# 只拷运行需要的目录（tests / docs / var 都不进镜像）。
# `scripts/admin_cli.py` 是容器内的运维入口（首位管理员 / 离线重置口令），
# 只拷这一个脚本，其余 scripts 仍在 .dockerignore 里排除。
COPY pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY apps/worker/pyproject.toml apps/worker/pyproject.toml
COPY apps/api/app apps/api/app
COPY apps/api/migrations apps/api/migrations
COPY apps/api/alembic.ini apps/api/alembic.ini
COPY apps/worker/wearmind_worker apps/worker/wearmind_worker
COPY scripts/admin_cli.py scripts/admin_cli.py

# 源码必须在 `uv sync` **之前**就位：workspace 的两个成员（wearmind-api /
# wearmind-worker）是要被装进虚拟环境的包，`hatchling` 打包时读不到
# `app/`、`wearmind_worker/` 会直接失败。
# `--frozen`：严格按 uv.lock 装，不允许解析出别的版本；`--no-dev`：pytest/ruff 不进运行镜像。
RUN uv sync --frozen --no-dev

# 虚拟环境在 /opt/venv，运行用户必须能读（sync 是 root 跑的）
RUN chown -R app:app /opt/venv

# 私有数据目录：**必须在镜像里预创建并 chown**。
#
# 命名卷首次挂载到"镜像里不存在的路径"时，Docker 在卷里建一个 root:root 的目录，
# 容器里的 app（uid 10001）既不能创建也不能删除文件。表现不是部署失败，而是
# 运行时才炸：`POST /me/export` 500（EACCES）、Worker 删导出文件失败进重试。
# 这正是 Phase 19 启用前的实测缺口 —— 旧镜像只建了 /data/uploads，
# `exports` 卷初始化后属主是 root。
#
# 0700：只有运行用户能进；导出文件本身另写 0600。不放开给 group/other，
# 也不使用 chmod 777 —— 权限靠"属主一致"解决，不靠"人人可写"。
RUN mkdir -p /data/uploads /data/exports \
    && chown -R app:app /data \
    && chmod 0700 /data/uploads /data/exports

USER app
ENV PATH="/opt/venv/bin:${PATH}"

EXPOSE 8000

# 默认命令是 API；worker 在 compose 里覆盖 command
# `--no-proxy-headers`：可信链由应用按 TRUSTED_PROXIES 解析。uvicorn 的该选项
# 默认是**开**的（默认信任 127.0.0.1），留着会让伪造的 X-Forwarded-For 在同机
# 反代场景下被当成客户端地址。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
