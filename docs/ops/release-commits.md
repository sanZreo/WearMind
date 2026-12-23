# 发布候选提交批次（Phase 20）

> 生成时间：2026-11-13。基线 `HEAD = 4954200`（Phase 14），工作区含 Phase 15–19 全部改动。
> **本轮不执行 add / commit**；下面是按依赖排好的批次，每批的文件集自洽（不引用更晚批次）。

## 0. 规则

1. 严格按 B1 → B6 顺序提交；**不要**把跨批次的文件提前或延后。
2. 4 个共享文件按函数/模型块拆分（见 §2），其余文件整文件提交。
3. 每批提交前跑一次最小验证（见 §3），失败就停在该批排查，不要继续堆。
4. 不重写历史、不 amend 已推送的提交；本轮没有任何远程交互。
5. 仓库根目录的 `WearMind_设计方法框架与全流程步骤.md` **不纳入**本批提交
   （它不是产品/运维文档，放根目录还会被 `git add .` 误收）。

## 1. 批次总览

| 批次 | 提交信息 | 文件数 | 依赖 |
|---|---|---|---|
| B1 | `feat(db): 阶段 16–19 的数据模型、迁移与共享基座` | 33 | — |
| B2 | `feat(admin): 管理员后台与模型目录管理（含 LLM 适配器）` | 22 | B1 |
| B3 | `feat(byok): 个人模型密钥、路由与模型设置页` | 12 | B1–B2 |
| B4 | `feat(ux): 识别草稿与推荐的模型接线和界面收口` | 15 | B1–B3 |
| B5 | `feat(lifecycle): 数据导出、自助删号、找回密码与 Worker 清理` | 22 | B1–B4 |
| B6 | `chore(release): 部署材料、维护手册与离线发布检查` | 10 | B1–B5 |
| 共享文件 | 见 §2 | 4 | 跨批次 |

## 2. 共享文件拆分

### `apps/api/app/api/deps.py`

按函数块分四次：B2 加 `require_admin` / `enforce_admin_write_limit` 与 `AdminRequired` 导入；B3 加 `model_routing` 导入与 `get_text_llm_client` / `get_vision_llm_client` / `enforce_model_test_limit`；B4 改 `get_draft_service` （`VisionSelection`）；B5 加 `ExportStorage` / `Mailer` 导入与 `get_export_storage` / `get_mailer` / `enforce_password_reset_*` / `enforce_export_limit` / `enforce_account_delete_limit`。

### `apps/api/app/api/v1/router.py`

三行分别进 B2（`admin`）、B3（`models`）、B5（`me`）：导入与 `include_router` 成对出现。

### `apps/api/app/api/v1/schemas/auth.py`

B2 只加 `MeOut.role`；B5 加四个 Phase 19 请求模型与 `AcceptedOut` / `AuthCapabilitiesOut`。

### `apps/web/lib/api.ts`

按导出函数块四次：B2 管理类型与 `/admin/*`；B3 模型类型与 `/models/*`；B4 草稿/推荐相关改动；B5 导出、删号、找回密码与 `/auth/capabilities`。

## 3. 每批的最小验证

```bash
# B1：迁移能升到 head、模块可导入
cd apps/api && uv run alembic heads && uv run python -c 'import app.main'
# B2–B5：只跑本批新增/改动的测试文件（示例）
uv run pytest apps/api/tests/test_admin_api.py -q
# B6：前端类型与构建 + compose 校验
cd apps/web && npx tsc --noEmit && npx next build
cd /e/WearMind && docker compose -f deploy/compose.yaml config --quiet
```

> 说明：本轮**没有**逐批提交后重建验证（不允许提交）。已做的替代验证：
> 全量 1145 passed / 1 skipped、前端构建与 lint、真实镜像的浏览器冒烟，
> 以及下面这批文件的**静态导入闭包检查**（无跨批次前向引用）。

## B1 · feat(db): 阶段 16–19 的数据模型、迁移与共享基座

```text
uv.lock
apps/api/pyproject.toml
apps/api/app/core/audit.py
apps/api/app/core/config.py
apps/api/app/core/errors.py
apps/api/app/core/model_key_crypto.py
apps/api/app/core/redact.py
apps/api/app/core/security.py
apps/api/app/core/user_context.py
apps/api/app/models/__init__.py
apps/api/app/models/admin_audit.py
apps/api/app/models/auth_session.py
apps/api/app/models/cleanup_tombstone.py
apps/api/app/models/data_lifecycle.py
apps/api/app/models/enums.py
apps/api/app/models/model_catalog.py
apps/api/app/models/system_setting.py
apps/api/app/models/user.py
apps/api/app/models/user_model.py
apps/api/app/services/auth_service.py
apps/api/app/services/export_storage.py
apps/api/app/services/identity.py
apps/api/app/services/mailer.py
apps/api/app/services/rate_limit.py
apps/api/app/services/session_service.py
apps/api/app/services/settings_service.py
apps/api/tests/conftest.py
apps/api/tests/test_security.py
apps/api/migrations/versions/b8d4e6f2a913_byok_lockdown_local_service_and_audit.py
apps/api/migrations/versions/c19e5a7b4d21_phase19_data_lifecycle.py
apps/api/migrations/versions/c4b8f2a91d37_add_admin_role_status_settings_audit.py
apps/api/migrations/versions/d6a2c9f4e813_align_deepseek_catalog_with_official_models.py
apps/api/migrations/versions/e5d1a7c93b42_add_model_catalog_and_user_models.py
```

## B2 · feat(admin): 管理员后台与模型目录管理（含 LLM 适配器）

```text
apps/api/app/api/v1/routes/admin.py
apps/api/app/api/v1/schemas/admin.py
apps/api/app/api/v1/schemas/models.py
apps/api/app/services/admin_service.py
apps/api/app/services/model_catalog_service.py
apps/api/app/llm/__init__.py
apps/api/app/llm/client.py
apps/api/app/llm/errors.py
apps/api/app/llm/providers/openai_compat.py
apps/api/app/llm/types.py
apps/api/tests/llm_stubs.py
apps/api/tests/test_admin_api.py
apps/api/tests/test_auth_sessions.py
apps/api/tests/test_llm_client.py
apps/api/tests/test_model_registry.py
apps/web/app/admin/page.tsx
apps/web/components/admin/admin-screen.tsx
apps/web/components/admin/model-catalog.tsx
apps/web/components/site-header.tsx
apps/web/lib/nav.ts
scripts/admin_cli.py
docs/design/phase16-admin.md
```

## B3 · feat(byok): 个人模型密钥、路由与模型设置页

```text
apps/api/app/api/v1/routes/models.py
apps/api/app/services/llm_fallback.py
apps/api/app/services/model_routing.py
apps/api/app/services/user_model_service.py
apps/api/tests/test_byok_probe.py
apps/api/tests/test_byok_target_lock.py
apps/api/tests/test_redact.py
apps/api/tests/test_user_models.py
apps/web/components/settings/model-settings.tsx
scripts/llm_check.py
scripts/llm_vision_eval.py
docs/design/phase17-model-onboarding.md
```

## B4 · feat(ux): 识别草稿与推荐的模型接线和界面收口

```text
apps/api/app/api/v1/routes/drafts.py
apps/api/app/api/v1/routes/recommendations.py
apps/api/app/api/v1/schemas/item_draft.py
apps/api/app/api/v1/schemas/recommendation.py
apps/api/app/services/draft_service.py
apps/api/app/services/recommendation_service.py
apps/api/tests/test_draft_service.py
apps/api/tests/test_drafts_api.py
apps/api/tests/test_recommendations_api.py
apps/web/app/globals.css
apps/web/app/layout.tsx
apps/web/app/page.tsx
apps/web/components/advisor/advisor-screen.tsx
apps/web/components/wardrobe/item-draft-panel.tsx
apps/web/components/wardrobe/wardrobe-screen.tsx
```

## B5 · feat(lifecycle): 数据导出、自助删号、找回密码与 Worker 清理

```text
apps/api/app/api/v1/routes/auth.py
apps/api/app/api/v1/routes/me.py
apps/api/app/api/v1/schemas/data_lifecycle.py
apps/api/app/services/account_lifecycle_service.py
apps/api/app/services/account_recovery_service.py
apps/api/app/services/data_export_service.py
apps/worker/wearmind_worker/__main__.py
apps/worker/wearmind_worker/cleanup.py
apps/worker/wearmind_worker/config.py
apps/worker/wearmind_worker/runner.py
apps/api/tests/test_auth_api.py
apps/api/tests/test_data_lifecycle.py
apps/api/tests/test_worker_cleanup.py
apps/api/tests/test_worker_cli.py
apps/web/app/forgot-password/page.tsx
apps/web/components/forgot-password.tsx
apps/web/components/login-form.tsx
apps/web/components/settings/data-controls.tsx
apps/web/components/settings/password-card.tsx
apps/web/components/settings/settings-screen.tsx
apps/web/lib/capabilities.ts
docs/design/phase19-data-lifecycle.md
```

## B6 · chore(release): 部署材料、维护手册与离线发布检查

```text
deploy/.env.example
deploy/Caddyfile
deploy/README.md
deploy/api.Dockerfile
deploy/compose.yaml
docs/design/phase3-auth-design.md
docs/ops/maintenance.md
docs/ops/release-commits.md
docs/planning/WearMind-Project-Roadmap.md
apps/api/tests/test_deployment_config.py
```


## B7 · fix(release): 会话/令牌清理、错误页与运维入口（Phase 20 追加）

> 依赖 B1–B6。**没有文件与 B1–B6 冲突**：本轮修改过的已列文件按下表归入原批次，
> 提交其**最终内容**一次即可；只有下面标「新增」的文件需要额外放进对应批次。

| 文件 | 动作 | 归入 |
|---|---|---|
| `apps/api/migrations/versions/f4a9c2e71b63_phase20_retention_maintenance.py` | 新增 | B1 |
| `apps/api/app/db/retention.py` | 改：两个批量选择器 | B1 |
| `apps/api/app/models/auth_session.py`、`models/data_lifecycle.py`、`models/enums.py` | 改：索引与 `maintenance` 任务名 | B1 |
| `apps/api/app/core/config.py` | 改：两个保留期 + 磁盘阈值 | B1 |
| `apps/api/app/services/session_service.py` | 改：`purge_expired` 用应用时钟 | B1 |
| `apps/worker/wearmind_worker/health.py` | 新增 | B5 |
| `apps/worker/wearmind_worker/cleanup.py`、`runner.py`、`__main__.py` | 改：`maintenance` 任务与磁盘判据 | B5 |
| `apps/api/tests/test_worker_cleanup.py`、`test_worker_cli.py` | 改：新增 6 条用例 | B5 |
| `apps/api/app/services/mailer.py` | 改：`sent_at` 统一 UTC | B5 |
| `apps/web/app/error.tsx`、`app/not-found.tsx` | 新增 | B4 |
| `apps/web/next.config.ts` | 改：关 `poweredByHeader` | B4 |
| `deploy/Caddyfile` | 改：CSP / Permissions-Policy / 删 `X-Powered-By` | B6 |
| `deploy/.env.example`、`.env.example` | 改：新增三个变量 | B6 |
| `scripts/backup.sh` | 改：可选 `EXPORT_DIR` | B6 |
| `scripts/check.sh` | 新增：统一校验入口 | B6 |
| `docs/ops/maintenance.md` | 改：§3/§4/§8 | B6 |
| `tests/README.md` | 改：指向真实测试位置 | B6 |
| `apps/api/tests/test_model_registry.py`、`test_byok_probe.py` | 改：修正与 `outfits.source` / `personal_client` 脱节的旧断言 | B2 |

提交顺序不变：B1 → B6。B7 不是独立的第 7 次提交，而是"本轮新增文件该放进哪一批"的说明。


## B8 · feat(admin): 管理员离线重置口令与天气服务加固（Phase 22 追加）

> 依赖 B1–B7。**没有文件与 B1–B6 冲突**：与 B7 同样，下面标「改」的文件按其最终内容
> 随原批次一次提交；标「新增」的文件放进对应批次即可。

| 文件 | 动作 | 归入 |
|---|---|---|
| `apps/api/migrations/versions/e4c9b2d7f601_phase22_admin_reset_password_audit.py` | 新增：审计动作 CHECK 扩展 `user.reset_password` | B1 |
| `apps/api/app/models/enums.py` | 改：`AdminAction.user_reset_password` | B1 |
| `apps/api/app/services/admin_service.py` | 改：`reset_password`（改密 + 撤销全部会话 + 审计） | B2 |
| `scripts/admin_cli.py` | 改：新增 `reset-password` 子命令 | B2 |
| `apps/api/tests/test_admin_password_reset.py` | 新增：5 条用例 | B2 |
| `apps/api/tests/test_model_registry.py` | 改：审计 CHECK 含新动作断言 | B2 |
| `apps/web/app/weather-service/route.ts` | 改：和风/Open-Meteo 回退日志 + 按客户端 IP 分桶限流 | B4 |
| `README.md`、`apps/api/app/main.py`、`tests/README.md`、`docs/ops/maintenance.md`、`docs/ops/release-commits.md` | 改：状态/描述对齐与维护说明 | B6 |


## B9 · feat(shopping): 衣物属性补全、首页今日推荐与购物收藏（Phase 23–24 追加）

> 依赖 B1–B8。以下文件是 Phase 23–24 新增/修改；尚未单独提交前请随对应模块一并入库。
> 迁移顺序：`e4c9b2d7f601` → `a9c3f5e8b204`（Phase 23）→ `b2e5f7a9c413`（Phase 24，head）。

| 文件 | 动作 | 归入 |
|---|---|---|
| `apps/api/app/models/enums.py`、`models/item.py`、`models/__init__.py` | 改/新增 `ItemSeason`/`ItemThickness` 与 `ShoppingFavorite` 导出 | B1 |
| `apps/api/app/models/shopping_favorite.py` | 新增：`shopping_favorites` 快照模型 | B1 |
| `apps/api/migrations/versions/a9c3f5e8b204_phase23_item_attributes.py`、`b2e5f7a9c413_phase24_shopping_favorites.py` | 新增：两个纯增量迁移 | B1 |
| `apps/api/app/api/v1/schemas/item.py`、`repositories/item_repository.py`、`routes/items.py` | 改：衣物 6 个可选属性 | B1 |
| `apps/api/app/repositories/shopping_favorite_repository.py` | 新增：收藏仓储（`MAX_FAVORITES=100`） | B1 |
| `apps/api/app/services/data_export_service.py` | 改：导出包含衣物属性与 `shopping_favorites` | B5 |
| `apps/api/app/services/shopping_service.py`、`schemas/shopping.py`、`routes/shopping.py`、`api/deps.py` | 改：收藏接口与 `price_alert` 同类比价 | B2 |
| `apps/api/tests/conftest.py`、`test_items_api.py`、`test_model_registry.py` | 改：表清单/属性/约束断言 | B1 |
| `apps/api/tests/test_shopping_favorites.py` | 新增：12 条收藏与比价用例 | B2 |
| `apps/web/lib/api.ts`、`components/wardrobe/item-editor.tsx`、`wardrobe-screen.tsx` | 改：衣物属性表单/详情/匹配 | B4 |
| `apps/web/components/home/today-outfit.tsx`、`app/page.tsx` | 新增/改：首页「今日推荐」卡片 | B4 |
| `apps/web/components/shopping/shopping-explorer.tsx`、`lib/api.ts` | 改：收藏按钮与"我的收藏"面板 | B4 |
| `README.md`、`docs/design/phase23-24-item-attributes-and-favorites.md`、`docs/ops/release-commits.md` | 改/新增：文档 | B6 |
