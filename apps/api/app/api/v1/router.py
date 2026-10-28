"""v1 版本路由聚合。

已挂载：健康检查（同时保留根路径 /health 作为运维入口）、衣物 CRUD、认证
（`register` / `login` / `csrf` / `me` / `sessions`）。
后续阶段在此挂载：`logout` / `DELETE /auth/sessions/{id}` / `password`（T8b），以及
uploads / recommendations / feedback / preferences。

**全局限流**（每 IP 300 次/分钟，§11.3）在 `app/main.py` 里以
`dependencies=[Depends(enforce_global_ip_limit)]` 挂在 include 时施加，本文件不需要
也不应该重复声明。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.routes import auth, health, items

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(items.router)
api_router.include_router(auth.router)
