# 购物平台真实接入（联盟 API）— 实施报告

日期：2026-12-16
范围：后端 `apps/api`、前端 `apps/web`、环境变量模板

## 1. 结论

按你选的方式（**联盟 API 真实商品数据**；平台 **淘宝/天猫、京东、拼多多**；位置 **独立页面 + 顾问结果入口**），
购物模块已经从"内置示例目录"扩展为"可接入真实平台"的完整链路：

- 三个平台适配器 + 多平台聚合适配器已写好并通过离线测试；
- 用户原有的筛选能力（价格区间、风格、平台、排序、保存偏好）**全部保留**，并落到平台原生查询参数上；
- 任何一处拿不到真实数据的情况（未配置密钥、平台超时、接口报错、商品缺链接/价格）都会**如实显示**，
  不会用示例商品或编造字段顶替；
- **尚未做真实联调** —— 仓库里没有联盟密钥。拿到密钥后填进 `apps/api/.env` 即可启用。

## 2. 接入方式与接口

| 平台 | 搜索接口 | 网关 | 签名 | 关键业务参数 |
|---|---|---|---|---|
| 淘宝 / 天猫 | `taobao.tbk.dg.material.optional.upgrade` | `https://eco.taobao.com/router/rest` | MD5（`secret + 按参数名排序的 key+value 拼接 + secret`，十六进制大写） | `q`、`start_price`/`end_price`（元，预估到手价）、`is_tmall`、`sort`、`adzone_id`、`material_id`、`page_no`/`page_size` |
| 京东 | `jd.union.open.goods.query` | `https://router.jd.com/api`（可配置） | 同上 | `goodsReqDTO`（JSON 字符串）：`keyword`、`pricefrom`/`priceto`、`sortName`/`sort`、`pageIndex`/`pageSize`、`pid`；**必须带 `access_token`** |
| 拼多多 | `pdd.ddk.goods.search`（可选 `pdd.ddk.goods.promotion.url.generate` 转链） | `https://gw-api.pinduoduo.com/api/router` | 同上（官方文档明确仅支持 MD5） | `keyword`、`range_list`（JSON，`range_id=0` 为最小成团价，单位分）、`sort_type`、`page`/`page_size`、`pid` |

签名实现用**淘宝开放平台官方文档给出的样例向量**钉死（`secret=helloworld` 的那组参数 →
`66987CB115214E59E6EC978214934FB8`），测试里逐字断言。

## 3. 筛选条件怎么落到平台上

| 我们的条件 | 平台侧 | 说明 |
|---|---|---|
| 价格区间 | 平台原生价格区间参数 | **硬条件**，由平台过滤；展示价与筛选口径一致（淘宝=预估到手价、京东=京东价、拼多多=最小成团价） |
| 购物平台 | 选对应适配器；淘宝/天猫用 `is_tmall` 区分 | 未接入的平台不会出现在筛选器里 |
| 类别 | 拼进关键词（"上衣/下装/外套/连衣裙/鞋/配饰"） | 三家都没有可靠的"我们的类别 ↔ 平台类目 ID"映射，编 ID 只会搜出别的东西 |
| 颜色 | 拼进关键词 | 平台不返回结构化颜色，因此**商品不会显示颜色标签** |
| 风格 | 拼进关键词 | 平台**没有**风格字段，因此**商品不会显示风格标签**（只影响检索词） |
| 排序 | 平台 `sort` / `sortName` / `sort_type` | "综合相关度"不下发排序参数，用平台默认 |
| 分页 | 平台页码 + 本地切片 | 多平台聚合时每家取第一页，合并后本地分页 |

多平台聚合规则：相关度采用**轮转合并**（各家按自己的顺序交替出现，不假装算得出跨平台相关度）；
价格排序是全局排序；`total` 是各家回报总数之和。

## 4. 如实性设计（重点）

1. `data_source=affiliate_api`，`disclaimer` 随每次响应下发并在界面展示；未接入任何平台时仍是
   `demo_catalog` 并标注"示例数据：非真实库存"。
2. 响应新增 `notes`：某个平台本轮没查成（超时/限流/密钥失效）、或部分商品因缺少可验证链接/价格被跳过，
   都会写明。界面用琥珀色区块展示。
3. **拿不到链接的商品直接丢弃**：淘宝未返回推广链接（常见于缺少"消费者比价场景 ID2 权限"）、
   拼多多只有加密 `goods_sign` 且未配 `pid` 时，都不拼一个可能打不开的地址冒充商品链接。
4. 穿搭同款推荐：上游失败时**不再"放宽条件重试"**（那只会把同一次失败重复四遍），
   分组说明改为"购物平台查询未完成"。
5. 配置了任意一个真实平台后，**不再混入示例商品**；一个都没配时可保持示例目录
   （`SHOPPING_DEMO_FALLBACK=true`），也可关掉让页面如实显示"未配置"。
6. 密钥只配一半会让应用**启动失败并指出缺哪一项**（错误消息不回显值）；网关必须是 https。
7. **商品图片**：三家平台的商品主图都会带回来（淘宝白底图/主图、京东 `imageList` 首图、拼多多缩略图）。
   图片地址只接受 `https://`（淘宝常见的无协议 `//img.alicdn.com/...` 会补成 https）；
   平台没给图或地址不合规时**商品照常展示**，只是退回品类图标 —— 不用占位图冒充商品图。
   自定义目录也可以给商品配 `image_url`（必填时校验 https，配错在加载时报错）。

## 5. 变更文件

新增（后端）：

- `app/shopping/http.py` — 联盟通用签名、GET 传输（不跟随重定向、不用环境代理、响应字节上限、进程内 TTL 缓存）
- `app/shopping/affiliate.py` — 关键词拼接、价格换算、链接校验、商品构造（不伪造风格/颜色）
- `app/shopping/taobao.py` / `jd.py` / `pdd.py` — 三个平台适配器
- `app/shopping/composite.py` — 多平台聚合 + "未配置"占位
- `tests/test_shopping_affiliate.py` — 39 个离线用例

修改：

- `app/shopping/base.py`（`ShoppingPage.notes`、`ProductOffer.image_url`）、`app/shopping/factory.py`（按配置选择）
- `app/shopping/catalog.py`（目录商品可选 `image_url`）
- `app/core/config.py`（联盟配置项 + 构造期校验 + `safe_summary` 只报平台名）
- `app/services/shopping_service.py`、`app/api/v1/schemas/shopping.py`、`app/api/v1/routes/shopping.py`（透传 `notes`）
- `apps/web/lib/api.ts`、`apps/web/components/shopping/shopping-explorer.tsx`（展示 `notes`、数据来源标签、
  商品图片；真实数据时按钮从"搜同款"改为"查看商品"）
- `.env.example`、`deploy/.env.example`（联盟配置说明）

## 6. 验证结果

- 后端：`ruff check app tests` 全绿；`pytest tests/test_shopping_affiliate.py` **43 个用例全部通过**；
  既有购物/配置测试无回归。
- 前端：`tsc --noEmit`、`eslint`、`next build` 全部通过。
- 端到端（本机实测）：
  - 未配置密钥的实例：`data_source=demo_catalog`，`notes=[]`，页面与改动前一致；
  - 用假淘宝密钥的实例：自动选中"淘宝/天猫"，真实请求到达淘宝网关并返回
    `Invalid app Key`（code 29），被如实写进 `notes`（"淘宝联盟查询未完成：接口返回错误（29）：Invalid app Key。"）；
  - 界面截图确认"真实商品数据"标签与 `notes` 区块正常渲染；
  - 商品图片：用临时目录（已删除，未入库）验证 —— 有图的商品显示图片、没有图的商品仍显示品类图标。
- 未做任何 Git 提交；验证用的临时进程已全部关闭。

## 7. 需要你提供 / 尚未实现

1. **联盟密钥**（填进 `apps/api/.env`，不要贴到聊天里）：
   - 淘宝联盟：`TAOBAO_UNION_APP_KEY` / `TAOBAO_UNION_APP_SECRET` / `TAOBAO_UNION_ADZONE_ID`
   - 京东联盟：`JD_UNION_APP_KEY` / `JD_UNION_APP_SECRET` / `JD_UNION_ACCESS_TOKEN`（会过期）/ `JD_UNION_PID`
   - 多多进宝：`PDD_DDK_CLIENT_ID` / `PDD_DDK_CLIENT_SECRET` / `PDD_DDK_PID`
2. **京东未实现转链**：当前链接是京东商品页，**不带推广归因**（需要 `jd.union.open.promotion.common.get`）。
3. **淘宝比价权限**：未申请"消费者比价场景 ID2 权限"时，部分搜索结果没有推广链接，会被丢弃并在 `notes` 说明。
4. **拼多多不配 `pid`**：只有加密 `goods_sign` 的商品拿不到可验证链接，会被丢弃。
5. 京东网关/协议版本、拼多多时间戳格式按公开文档实现，**未经真实密钥联调**；联调若报错，错误会出现在 `notes` 里。
6. **没有"账号密码登录"式的接入**：联盟接口只认开放平台应用凭据（`app_key`/`secret`/推广位），
   不接受也不应该接受你的淘宝/京东账号密码 —— 模拟登录抓取违反平台协议且会被风控拦截，本项目不实现。
   唯一带"授权"的一步是京东：在联盟后台用你的账号完成一次 OAuth 授权，把得到的 `access_token` 填进配置。

## 8. 下一步建议

1. 拿到密钥后做一次真实联调：一次搜索 + 一次穿搭同款，核对价格口径与链接可打开性。
2. 视需要接京东转链，让京东链接也带推广归因。
3. 给联盟调用加监控（目前只有日志）：失败率、耗时、缓存命中率。
