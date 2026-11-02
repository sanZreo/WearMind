# Phase 3 / T1 验收报告：密码哈希依赖与安全工具

- 轮次：ROUND 5
- 起始基线：`HEAD = 5b8b57c`，`origin/main = d6d9e98`，ahead = 9，113 passed
- 结束状态：`HEAD = f03c4da`，ahead = **13**，behind = 0，**127 passed**
- 执行时间：2026-10-25 18:50 – 19:2x（GMT+8）
- 结论：**T1 的密码哈希部分完成**；未 push、未提交本报告；另有一项 T1 计划内工作（邮箱归一化工具）未做，见 §9。

---

## 1. 逐条对照（提示词 §1–§5）

| # | 要求 | 状态 | 证据 |
|---|---|---|---|
| 1.1 | 用 `uv add` 加入 `apps/api` 依赖，不手改 pyproject | ✅ | `uv add --package wearmind-api argon2-cffi` → `argon2-cffi==25.1.0`（§2） |
| 1.2 | 记录实际版本号 | ✅ | `argon2-cffi 25.1.0` / `argon2-cffi-bindings 26.1.0` / `cffi 2.1.1` / `pycparser 3.12` |
| 1.3 | Python 3.13 装不上就停止、不自行换 scrypt | ✅ | 装上了（CPython 3.13.14），未触碰 scrypt 备选 |
| 2 | `security.py` 四个函数 + 语义 | ✅ | `hash_password` / `verify_password` / `needs_rehash` / `dummy_verify`，158 行（§4） |
| 2.4 | `dummy_verify` 必须复用同一组参数、不得空函数/sleep | ✅ | 用同一个模块级 `_hasher` 对固定 PHC 做真实校验；实测耗时比 **1.02**；变异 M1 可杀死（§5） |
| 3.1–3.3 | 实测 `t=3 / m=64MiB / p=4`，≥5 次取中位数 | ✅ | 5 次 hash、9 次 verify；中位数 **72.2 ms**（§3） |
| 3.4 | 写出实测数据与最终参数 | ✅ | 设计文档新增 **§8.2**（提交 `de86e7f` + `f03c4da`） |
| 4 | 策略：12–128、拒纯空白、不强制复杂度、弱密码黑名单 | ✅ | `validate_password`，14 条用例覆盖（§6） |
| 5 | 8 类测试，每条都要能失败 | ✅ | 14 用例 + **7 次变异实验**全部杀死（§5） |
| 5.8 | 超长密码触发失败时，异常消息不含密码 | ✅ | `test_policy_error_never_echoes_the_password` 检查 5 个出口；变异 M6 可杀死 |

---

## 2. 依赖引入

```
$ uv add --package wearmind-api argon2-cffi
Resolved 46 packages in 1.66s
 + argon2-cffi==25.1.0
 + argon2-cffi-bindings==26.1.0
 + cffi==2.1.1
 + pycparser==3.12
 ~ wearmind-api==0.1.0 (from file:///E:/WearMind/apps/api)
```

`uv lock --check` → `Resolved 46 packages in 5ms`，exit 0（锁文件与声明一致）。

### 2.1 必须报告的一个副作用：`uv add` 私自把镜像源写进了项目配置

`uv add` 除了加依赖，还往 `apps/api/pyproject.toml` 追加了：

```toml
[[tool.uv.index]]
url = "https://pypi.tuna.tsinghua.edu.cn/simple"
default = true
```

这**违反**根 `pyproject.toml` 里已经写明的约定：

> 依赖来源固定为官方 PyPI（已验证可达），不写死国内镜像。若日后安装较慢，可在本机
> `~/.config/uv/uv.toml` 配置镜像，而不是把它固化进项目配置 —— 避免不同机器解析出不同来源。

**已手工删除该块**，只保留依赖行。删除后 `uv lock --check` 仍 exit 0，锁文件无需重算。
最终 `apps/api/pyproject.toml` 的 diff 只有一行：`+    "argon2-cffi>=25.1.0",`。

> 附带观察（非本轮引入）：现有 `uv.lock` 里所有 wheel URL **本来就是 tuna 镜像**，
> 说明历史上某次 `uv lock` 是在配置了镜像的环境里跑的。镜像被固化在了锁文件而不是配置里，
> 与根 `pyproject.toml` 的意图不一致。这是既有状态，本轮未改动，仅记录。

---

## 3. 参数定标实测

### 3.1 方法

- 参数：`time_cost=3, memory_cost=65536 KiB (64 MiB), parallelism=4, hash_len=32, salt_len=16`
- hash 5 次、verify 9 次，取**中位数**；单次测一个独立进程
- 峰值内存：后台线程每 2 ms 采样 `GetProcessMemoryInfo().WorkingSetSize`，取相对基线增量

### 3.2 干净测量（无采样线程，定参依据）

```
hash  ms: [74.4, 69.6, 72.8, 69.6, 72.2]  median: 72.2
verify ms: [70.9, 75.0, 72.9, 72.2, 70.4, 63.6, 65.7, 72.4, 74.1]  median: 72.2  min: 63.6  max: 75.0
```

**72.2 ms 落在 50–200 ms 之内 → 沿用设计文档起步值，不调参。**

### 3.3 峰值内存（带采样线程）

| 参数 | 峰值 RSS 增量 |
|---|---|
| `p=4` | **64.1 MiB** |
| `p=1` | **64.0 MiB** |

**这是本轮第二个必须纠正的事实**：提示词写「64 MiB × parallelism=4 的瞬时内存占用要一并估算」，
但 `memory_cost` 是**单次哈希的总内存**，`parallelism` 只决定这 64 MiB 切成几条车道，
**不会倍增**。实测 p=1 与 p=4 的峰值增量完全相同（64.0 vs 64.1 MiB）即为证据。
正确的并发预算是 `并发数 × 64 MiB`：4 并发 = 256 MiB。

### 3.4 机器余量（提示词给的「空闲约 4 GB」与实测不符）

```
TotalGB=15.3
sample1: FreeGB=1.18
sample2: FreeGB=1.17
sample3: FreeGB=1.14
```

可用内存**约 1.14–1.30 GiB**，不是 4 GB。于是：

- `AUTH_HASH_CONCURRENCY=4` → 256 MiB，占最紧可用内存 **≈ 22%**，刚好在 §8.1 的 25% 上限内；
- 若照「4 GB 空闲、占 6%」的误判把并发提到 8，则 512 MiB = **44%**，直接突破 §8.1 自己的验收标准。

**结论：并发上限维持 4，且在这台机器上不得上调。** 已写进设计文档 §8.2 的表格。

### 3.5 测量方法的坑（第一次数据是污染的）

第一版脚本为了取峰值内存，用后台线程每 2 ms 采样 `WorkingSetSize`，**同时**测耗时，得到
`verify` 中位数 **103.1 ms**（样本 95.6–127.3）。干净测量是 **72.2 ms**，相差 **+43%** ——
采样线程自己在抢 GIL 和调度。**耗时与内存必须分两次进程测**，定参只用干净那次。
这条已写进 §8.2，避免下次再拿被污染的数字调参（若当初按 103 ms 调，会误判"接近上限"而降参）。

### 3.6 `dummy_verify` 与真实校验的等时性

同一进程内交替测 5 次：

```
real  ms: [65.3, 65.6, 65.8, 68.8, 66.6]  median: 65.8
dummy ms: [67.9, 66.7, 67.3, 66.4, 67.8]  median: 67.3
ratio: 1.02
```

---

## 4. 模块实现（`apps/api/app/core/security.py`，158 行）

| 函数 | 语义要点 |
|---|---|
| `hash_password(password)` | 先 `validate_password` 再过 Argon2id（写入路径必须合规）；返回 PHC 串 |
| `verify_password(password, phc)` | 返回 `(matched, needs_rehash)`；**不执行密码策略**（否则收紧策略会锁死老用户）；哈希损坏/截断一律 `(False, False)` |
| `needs_rehash(phc)` | `check_needs_rehash`；无法解析的串返回 `True`（强制重算而非放行） |
| `dummy_verify()` | 用**同一个 `_hasher`** 对导入期生成的固定 PHC 做真实校验，不返回、不抛异常 |

三个刻意的设计选择：

1. **`_DUMMY_PHC` 在模块导入时生成，不用懒加载。** 懒加载会让"第一个到达的登录请求"额外付一次
   hash（~72 ms），而那恰好就是攻击者第一次探测所观察的样本 —— 等于把侧信道搬到了最该抹平的时刻。
   代价是每个进程启动多 ~72 ms，可接受。
2. **`verify_password` 不校验策略。** 这是与 `hash_password` 的不对称，且有专门用例守着
   （变异 M7 可杀死）：若登录也校验，将来把最小长度从 12 提到 14，所有 12–13 字符的老用户会永久登录不进来。
3. **`PasswordPolicyError` 的 `details` 只放原因码与静态策略常量**（`reason` / `min_length` / `max_length`），
   永不放用户输入。异常消息固定为「密码不符合要求」，与 §10「响应体不回显用户输入」一致。

`PasswordPolicyError` 继承 `AppError`，`status_code=422`、`code="validation_error"`，
与设计文档 §10 的「密码不合规 → 422 validation_error」一致，T5 路由无需再转换一次。

---

## 5. 先红后绿证据

### 5.1 初次红：模块不存在

```
E   ModuleNotFoundError: No module named 'app.core.security'
1 error in 0.25s
```

**这个红是弱的** —— 它只证明"测试引用了不存在的东西"，不证明任何一条断言有效。
所以真正的证据是 §5.2 的变异实验。

### 5.2 七次变异（每次只改实现一处，跑对应用例，跑完恢复）

| 变异 | 改动 | 结果 |
|---|---|---|
| M1 | `dummy_verify` 立刻 `return`（不做事） | **FAILED** `test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify` |
| M2 | 删掉黑名单判断（`if False`） | **FAILED** `test_common_password_is_rejected` |
| M3 | 最小长度放宽 1（允许 11 字符） | **FAILED** `test_length_boundaries[11-False]` |
| M4 | `needs_rehash` 永远 `False` | **FAILED** `test_needs_rehash_detects_weaker_parameters` |
| M5 | `hash_password` 恒返回同一个串（盐固定） | **FAILED** `test_same_password_hashes_differently_because_salt_is_random` |
| M6 | 异常 `details` 里塞入明文密码 | **FAILED** `test_policy_error_never_echoes_the_password` |
| M7 | `verify_password` 也执行密码策略 | **FAILED** `test_verify_does_not_apply_policy_so_old_passwords_still_work` |

恢复后 `md5(security.py)` 与变异前一致（`647fe064c1b0fe6901d22c4ed4affdff`），逐字节相同。

### 5.3 变异未能覆盖的一条

「盐随机」这条本质由 `argon2-cffi` 保证，M5 只能证明**测试会红**，不能证明"实现自己造了盐"。
实现里没有自造盐（`salt_len=16` 交给库），这一点靠代码审阅而非测试保证。

---

## 6. 测试清单（新增 14 条，总数 113 → 127）

| 用例 | 断言 |
|---|---|
| `test_hash_then_verify_roundtrip` | PHC 前缀 `$argon2id$`；正确密码 `(True, False)`；错误密码 `(False, False)` |
| `test_same_password_hashes_differently_because_salt_is_random` | 两次哈希不同且都能验通 |
| `test_needs_rehash_detects_weaker_parameters` | 低参数 PHC → `True`；当前参数 → `False` |
| `test_verify_flags_rehash_when_stored_hash_is_weak` | 弱哈希验通时返回 `(True, True)` |
| `test_invalid_phc_is_a_mismatch_not_a_crash` | 非法 PHC → `(False, False)`，不抛 |
| `test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify` | `0.5 ≤ dummy/real ≤ 2.0`（实测 1.02） |
| `test_length_boundaries[11/12/128/129]` | 11 拒、12 收、128 收、129 拒 |
| `test_whitespace_only_password_is_rejected` | 12 个空格 → `reason=blank` |
| `test_common_password_is_rejected` | `password123456` → `reason=too_common` |
| `test_policy_error_never_echoes_the_password` | `str` / `repr` / `args` / `message` / `details` 五处都不含密码片段 |
| `test_verify_does_not_apply_policy_so_old_passwords_still_work` | 8 字符历史哈希能验通；`hash_password` 拒绝同串 |

**执行结果**：

```
$ ./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
127 passed in 11.56s            (exit 0)
```

（本轮共跑 3 次全量：11.58s / 13.70s / 11.56s，耗时随机器负载波动，均 127 passed。）

**静态检查**：

```
$ ./.venv/Scripts/python.exe -m ruff check apps/api
All checks passed!              (exit 0)

$ ./.venv/Scripts/python.exe -m ruff format --check apps/api
7 files would be reformatted, 38 files already formatted     (exit 1)

$ ./.venv/Scripts/python.exe -m ruff format --check apps/api/app/core/security.py apps/api/tests/test_security.py
2 files already formatted       (exit 0)
```

`ruff format` 的 7 个欠账是既有问题，**本轮新增的 2 个文件都是格式化干净的**；
未执行 `ruff format`（批量改写既有文件属未决项，见 ROUND 2 报告 §12）。

---

## 7. 提交

| SHA | 标题 | 文件 | 增删 |
|---|---|---|---|
| `050867a` | `chore(deps): add argon2-cffi to api package` | `apps/api/pyproject.toml`, `uv.lock` | +83 / −0 |
| `70d59d3` | `feat(api): add argon2id password hashing and policy` | `apps/api/app/core/security.py`, `apps/api/tests/test_security.py` | +314 / −0 |
| `de86e7f` | `docs: record T1 argon2id measurements` | `docs/design/phase3-auth-design.md` | +17 / −0 |
| `f03c4da` | `docs: correct memory headroom in T1 measurements` | `docs/design/phase3-auth-design.md` | +11 / −1 |

- 拆成 4 个提交而不是 3 个：`de86e7f` 里我先按提示词给的「空闲约 4 GB」写了"占 6%"，随后实测可用内存是
  1.14–1.30 GiB，正确值是 ≈22%。已提交的内容不改写历史，因此补了 `f03c4da` 单独修正。
- 每个提交只含显式 `git add -- <路径>` 的文件，未使用 `git add -A` / `git add .`。

---

## 8. 未执行的操作（逐项声明）

| 操作 | 是否执行 |
|---|---|
| `git push` | ❌ 未执行（ahead 13，远端仍 `d6d9e98`） |
| `git fetch` | ❌ 未执行 |
| `amend` / `rebase` / `reset` / `--force` / `clean` | ❌ 均未执行 |
| 建迁移 / `alembic revision` | ❌ 未执行（迁移仍只有 `6efff137cb6c`） |
| 改 `.env` | ❌ 未执行 |
| 引入 `hashlib.scrypt` 备选 | ❌ 未执行（argon2 装得上，无需备选） |
| 执行 `ruff format`（批量改写） | ❌ 未执行 |
| `npm` / 前端改动 | ❌ 未执行 |
| 读取或回显任何密钥 / 密码 / DSN | ❌ 未执行（`.env` 只被 `tests/conftest.py` 与既有脚本按原方式使用） |
| 修改 `review.md` / `AUDIT_LOG.md` / `PROTOCOL.md` | ❌ 未触碰 |

---

## 9. 偏差与需要你决定的事

### 9.1 提示词在「最后一条」处截断

消息结尾是：

> `| **密码不泄漏** | 构造超长密码触发校验失败，断言**异常消息不含该密码** |`
> `最后一条`

后面没有内容了。我按表格本身实现了这一条（`test_policy_error_never_echoes_the_password`），
**如果「最后一条」后面还有额外要求（比如"必须手写 PHC 或必须覆盖 5 个出口"），请补给我。**

### 9.2 第二个事实纠正：内存不是「64 MiB × parallelism」

见 §3.3。若你希望保留原表述，请告知，我会改回来 —— 但实测数据不支持它。

### 9.3 T1 在设计文档里还包含两个函数，本轮提示词没列，我未实现

设计文档 §15 的 T1 行写的是：

> `app/core/security.py`：`hash_password` / `verify_password` / `needs_rehash` / `dummy_verify`；
> **实测单次耗时 + 并发峰值内存**，据此定参并定 `AUTH_HASH_CONCURRENCY`；`normalize_email()` / `validate_email_shape()`

两个邮箱工具函数不在本轮提示词的清单里，按"不扩大范围"未实现。
`AUTH_HASH_CONCURRENCY` 也未落成配置项（它属于 `Settings`，与本轮的纯工具模块不同层，
且 §8.1 的语义是"信号量"，实现点在 T6 的登录路由）。
**请裁决**：这两个邮箱函数是本轮该补（我给 `security.py` 追加 + 用例），还是留给 T5/T6？

### 9.4 `uv add` 的镜像源副作用

见 §2.1。已手工删除，未提交任何镜像配置。

### 9.5 报告仍未跟踪

本轮报告与之前 4 份报告（`doc-closeout` / `pre-push-audit` / `t1-prereq-fixes` / `s1-renewal-and-decisions`）
全部处于未跟踪状态。累计审计记录已有 ~110 KB 在版本库里缺失，审计链可追溯性依赖这些文件不被误删。
**何时入库需要你决策**（我每轮都被要求"报告不纳入提交"）。

---

## 10. 只读 / 过程性声明（事后不可复现的部分）

以下断言是真实的，但**事后无法从仓库状态复现**，只能依赖本报告：

1. **变异实验的运行过程**：7 次改动 → 跑用例 → 恢复，中间态从未入库，仓库里只有恢复后的最终版本。
2. **`md5(security.py) == 647fe064c1b0fe6901d22c4ed4affdff`**：这是变异前后逐字节一致的证据。
   此后我又改了两处注释（实测数值从 103.1 ms 更正为 72.2 ms），当前 md5 是 `92143892d4429f7e94b9bf9e39e023b7`，
   所以「恢复后一致」这个事实只存在于变异实验的那一刻。
3. **测量数值**：72.2 / 64.1 / 1.14–1.30 GiB 都是 2026-10-25 当晚的瞬时结果，机器负载变化会改变它们；
   唯一稳定的是"落在 50–200 ms"这个结论区间。
4. **`uv add` 的原始输出**：镜像源那三行已被我删除，`git show 050867a` 里看不到它们。
5. **先红后绿的顺序**：无 git 提交记录可证（测试文件与实现在同一个提交里）。

**可复现的部分**（任何人 checkout `f03c4da` 都能验证）：

```
./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider     # 127 passed
./.venv/Scripts/python.exe -m ruff check apps/api                     # All checks passed
uv lock --check                                                       # exit 0
git show --stat 050867a 70d59d3 de86e7f f03c4da
```

---

## 11. 当前状态

- `HEAD = f03c4da`，ahead **13** / behind 0，未推送
- 迁移仍只有 `6efff137cb6c`，数据库 schema 未变
- 测试 127 passed，`ruff check` 全过，`ruff format` 欠账仍为 7（既有）
- 工作区只有 5 份未跟踪报告（本轮新增 1 份）
- **未进入 T2**，未建表、未写路由、未改 `.env`
