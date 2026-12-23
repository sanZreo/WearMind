# 测试入口索引

这层目录**不再承载测试**（Phase 20 修正：此前的 README 还停在 Phase 0，
把"以后在这里写 Playwright"说成现状，实际 E2E 早就落在 `var/e2e/`）。

| 位置 | 内容 | 运行方式 |
|---|---|---|
| `apps/api/tests/` | 后端单元测试与接口契约测试 | `uv run pytest apps/api/tests` |
| `scripts/check.sh` | 一条命令跑完 lint + 测试 + 前端检查 | `sh scripts/check.sh` |
| `var/e2e/biz_drill/` | 隔离环境的浏览器演练脚本（Playwright，`*.mjs`） | 见各脚本头部注释 |

## 为什么 `var/e2e/` 不在版本库

演练脚本会读取隔离 schema 的连接串、临时主密钥路径与本机浏览器可执行文件路径；
把它们放进 `tests/` 等于把"本机路径"变成仓库内容。`var/` 已被 `.gitignore` 排除，
脚本与产物一起留在本机，需要时按 `docs/ops/maintenance.md` 的方式重建。

## 跑测试前的两条硬约束

1. **不要在 `apps/api/.env` 指向的 schema 上跑**。测试会建表、插数据；用
   `TEST_DATABASE_URL` 指向一次性 schema（`scripts/check.sh` 默认就是这么做的）。
2. 需要 PostgreSQL 17；`pg_isready` 不通时先起库，不要期待测试自动跳过 ——
   跳过会把"没跑"伪装成"通过"。
