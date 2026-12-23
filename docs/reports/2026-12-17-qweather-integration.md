# 接入实况天气：和风天气（2026-12-17）

## 做了什么

把天气从"模式估算"升级为"实况数据"的能力接进现有的天气通道：配了凭据就用和风天气的实时天气，没配或失败时行为与现在完全一致。

## 选型依据（官方文档核对）

- 端点 `GET https://{API Host}/weather/v1/current/{latitude}/{longitude}`：1 公里分辨率、分钟级更新，正适合本项目按经纬度取数。
- v7 的 `/v7/weather/now` 官方已标注"即将弃用"，所以没有采用。
- 认证用请求头 `X-QW-Api-Key`（JWT 有效期最长 24 小时，不适合放静态配置）。
- API Host 是每个账号自己的（形如 `abcxyz.qweatherapi.com`），必须可配置。

## 实现

| 文件 | 改动 |
| --- | --- |
| `apps/web/app/weather-service/qweather.ts` | 新增：配置校验、请求、响应归一化、5 分钟进程内缓存 |
| `apps/web/app/weather-service/route.ts` | 天气请求先试和风（4 秒预算），失败或未配则继续走 Open-Meteo → MET Norway |
| `apps/web/lib/weather.ts` | 数据源类型增加 `qweather`，透传天气现象原文与归因信息 |
| `apps/web/components/weather/weather-card.tsx` | 显示接口原文（如"霾"）、实况来源说明与归因链接 |
| `apps/web/.env.example`、`deploy/.env.example`、`deploy/compose.yaml` | 新增 `QWEATHER_API_HOST` / `QWEATHER_API_KEY` 说明与透传 |

几个刻意的约束：

- **不编造数值**：温度单位必须是 `°C`、湿度必须在 `[0,1]`、风速按 `unit` 换算、降水量取 `mm`；任何关键字段缺失或单位不符都判为无效并回退到免费源。
- **密钥不出服务器**：只在路由里使用；Host 限定为和风天气域名，避免请求被引到别处；含空白或超长的 Key 视为配置错误。
- **归因合规**：和风要求返回的 `metadata.attributions` 与数据共同显示，已原样透传并在界面渲染。
- **现象代码映射**：和风代码映射为项目既有的 WMO 码（穿衣建议与后端校验都按 WMO 码工作），同时显示接口原文，避免把霾显示成雾。

## 验证

- 官方样例报文离线解析：31.71°C、体感 33.64、湿度 0.69 → 69%、风速 4.74 m/s → 17.1 km/h、降水 0 mm、"少云" → WMO 1、归因链接保留。
- 非法输入全部被拒：空报文、华氏温度、非法时间、未知现象代码（映射为 `-1`）、非和风域名的 Host、含空白的 Key。
- 用假密钥请求真实和风域名返回 401，路由自动回退到 Open-Meteo（`source=open_meteo`），响应体不含密钥。
- 未配置凭据时行为与接入前一致（1.3 秒返回 Open-Meteo 数据），城市搜索通道不受影响。
- `tsc --noEmit`、`eslint`、`next build` 全部通过。

## 真实凭据联调（2026-12-17 晚，已完成）

用户注册并创建凭据后，用真实 API Host 与 API Key 完成端到端验证：

- 直连和风：`GET https://{API Host}/weather/v1/current/31.47/104.68?lang=zh` 返回 200，`condition` 为 `{"text":"阴","code":"104"}`，温度 6.11 °C、体感 2.26 °C、湿度 0.67、风速 4.08 m/s、降水 0 mm，`metadata.attributions` 存在。
- 经本机路由：`/weather-service?kind=forecast&latitude=31.47&longitude=104.68` 返回 `source=qweather`、温度 6.11、体感 2.26、湿度 67、风速 14.7 km/h（4.08 m/s × 3.6）、WMO 码 3（阴）、`condition_text="阴"`、归因链接保留；响应体不含密钥。
- 界面实测（成都 30.5728, 104.0668）：卡片显示"成都 · 四川 / 6°C 阴 / 体感 4°C / 湿度 73% / 风速 10 km/h"，底部标注"当前天气为实况数据，分钟级更新。天气：和风天气（实况）"，并带 `developer.qweather.com` 归因链接。
- 真实报文与适配器假设一致，无需调整字段；`condition.code` 确为字符串，已按字符串解析。

凭据写在 `apps/web/.env.local`（`.env*` 已被 `.gitignore` 排除，未提交）。

## 你需要做的（已完成）

1. ~~注册和风天气开发者账号，在控制台创建项目并添加 **API Key** 凭据。~~
2. ~~在控制台-设置里找到你的 **API Host**。~~
3. ~~复制 `apps/web/.env.example` 为 `apps/web/.env.local`，填入两项后重启前端。~~

## 限制

- 认证方式是 API KEY。官方说明自 **2027 年 2 月 1 日**起逐步限制 API KEY 的每日请求量，届时可改为 JWT（需 Ed25519 签名），接口与界面都不用动。
- 免费额度：天气类接口每月前 50,000 次请求免费，超出 0.0007 元/次。本项目有 5 分钟缓存、页面每 15 分钟刷新一次，个人使用远低于免费额度。
- 密钥曾出现在对话中；如担心泄露，可在控制台删除该凭据并重新添加，再更新 `.env.local`。
- 城市定位与城市搜索仍沿用上一轮的方案，不在本次改动范围内。

## 后续加固（2026-12-17 16:30）

- `apps/web/app/weather-service/route.ts`：和风或 Open-Meteo 失败回退时在服务端记一行
  `console.warn`（只记错误类名，不记密钥/请求头），排障不再只剩"来源变了"。
- 限流从进程级共享计数改为**按客户端 IP 分桶**（每 IP 120 次/分钟，桶数上限 512，
  过期桶按需清理）；单个客户端打满额度不会再让所有用户收到 429。
