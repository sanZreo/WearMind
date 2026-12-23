// 和风天气（QWeather）实时天气适配器。只在服务端调用，密钥不会发到浏览器。
//
// 选型依据（官方文档，2026-12-17 核对）：
// - 端点 GET https://{API Host}/weather/v1/current/{latitude}/{longitude}，
//   1 公里分辨率、分钟级更新；v7 的 /v7/weather/now 已标注"即将弃用"。
// - 认证：请求头 X-QW-Api-Key（也支持 JWT，但 JWT 有效期最长 24 小时，不适合放静态配置）。
// - API Host 是**每个账号自己的**（形如 abcxyz.qweatherapi.com），所以必须可配置。
// - 返回的 metadata.attributions 要求"必须与当前数据共同显示"，因此原样透传给界面。
//
// 文档：https://dev.qweather.com/docs/api/weather/weather-current/
//      https://dev.qweather.com/docs/api/weather/weather-conditions/

/** 和风天气现象代码 → WMO 天气代码（本项目既有的穿衣与展示逻辑都按 WMO 码工作）。 */
const CODE_TO_WMO: Record<string, number> = {
  "100": 0, "101": 2, "102": 1, "103": 2, "104": 3,
  "300": 80, "301": 81, "302": 95, "303": 96, "304": 99,
  "305": 61, "306": 63, "307": 65, "308": 65, "309": 51,
  "310": 65, "311": 65, "312": 65, "313": 66, "314": 61,
  "315": 63, "316": 65, "317": 65, "318": 65, "399": 61,
  "400": 71, "401": 73, "402": 75, "403": 75, "404": 73,
  "405": 73, "406": 85, "407": 85, "408": 71, "409": 73,
  "410": 75, "499": 73,
  // 雾、霾、沙尘同属"视程受限、非降水"，统一按雾处理；界面显示的是接口给的原文。
  "500": 45, "501": 45, "502": 45, "503": 45, "504": 45,
  "507": 45, "508": 45, "509": 45, "510": 45, "511": 45,
  "512": 45, "513": 45, "514": 45, "515": 45,
  "900": 0, "901": 0,
  "999": -1,
};

export type QWeatherCurrent = {
  source: "qweather";
  current: {
    time: number;
    temperature_2m: number;
    apparent_temperature: number | null;
    relative_humidity_2m: number | null;
    wind_speed_10m: number | null;
    precipitation: number | null;
    weather_code: number;
  };
  condition_text: string | null;
  attribution: string | null;
};

const CACHE_TTL_MS = 5 * 60 * 1000;
const CACHE_LIMIT = 128;
const cache = new Map<string, { expires: number; data: QWeatherCurrent }>();

export type QWeatherConfig = { host: string; key: string };

/**
 * 读取配置；没配或不合规都返回 null（= 不启用，继续用 Open-Meteo）。
 * Host 只接受和风天气的域名，避免把请求引到任意地址。
 */
export function readQWeatherConfig(env: Record<string, string | undefined> = process.env): QWeatherConfig | null {
  const rawHost = (env.QWEATHER_API_HOST ?? "").trim().replace(/^https:\/\//i, "").replace(/\/+$/, "");
  const key = (env.QWEATHER_API_KEY ?? "").trim();
  if (!rawHost || !key) return null;
  if (!/^[a-z0-9-]+(\.[a-z0-9-]+)+$/i.test(rawHost)) return null;
  if (!/(^|\.)(qweatherapi\.com|qweather\.com)$/i.test(rawHost)) return null;
  // 密钥只允许出现在请求头里：含换行或空白一律视为配置错误。
  if (key.length > 128 || /[\s"']/.test(key)) return null;
  return { host: rawHost, key };
}

function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function measured(value: unknown, unit: string): number | null {
  const item = value as { value?: unknown; unit?: unknown } | null | undefined;
  if (!item || typeof item !== "object") return null;
  const amount = number(item.value);
  if (amount === null || item.unit !== unit) return null;
  return amount;
}

/** 把接口返回体转成项目内部的天气结构；任何关键字段缺失都抛错，绝不编造数值。 */
export function normalizeQWeather(payload: unknown): QWeatherCurrent {
  const body = payload as {
    validTime?: unknown;
    condition?: { code?: unknown; text?: unknown };
    temperature?: unknown;
    feelsLike?: unknown;
    humidity?: unknown;
    wind?: { speed?: unknown };
    precipitation?: { amount?: unknown };
    metadata?: { attributions?: unknown };
  } | null;
  if (!body || typeof body !== "object") throw new Error("invalid_response");
  const time = typeof body.validTime === "string" ? Date.parse(body.validTime) : NaN;
  const temperature = measured(body.temperature, "°C");
  if (!Number.isFinite(time) || temperature === null) throw new Error("invalid_response");

  const humidity = number(body.humidity);
  const wind = body.wind?.speed as { value?: unknown; unit?: unknown } | undefined;
  const windValue = wind && typeof wind === "object" ? number(wind.value) : null;
  const windKmh = windValue === null ? null : wind?.unit === "m/s" ? windValue * 3.6 : wind?.unit === "km/h" ? windValue : null;

  const code = typeof body.condition?.code === "string" ? body.condition.code : "";
  const text = typeof body.condition?.text === "string" && body.condition.text.trim() ? body.condition.text.trim().slice(0, 40) : null;
  const attributions = Array.isArray(body.metadata?.attributions)
    ? (body.metadata?.attributions as unknown[]).filter((item): item is string => typeof item === "string" && item.length <= 200)
    : [];

  return {
    source: "qweather",
    current: {
      time: Math.round(time / 1000),
      temperature_2m: temperature,
      apparent_temperature: measured(body.feelsLike, "°C"),
      relative_humidity_2m: humidity !== null && humidity >= 0 && humidity <= 1 ? Math.round(humidity * 1000) / 10 : null,
      wind_speed_10m: windKmh === null ? null : Math.round(windKmh * 10) / 10,
      precipitation: measured(body.precipitation?.amount, "mm"),
      weather_code: code in CODE_TO_WMO ? CODE_TO_WMO[code] : -1,
    },
    condition_text: text,
    attribution: attributions.length ? attributions.join(" · ") : null,
  };
}

/** 拉取实时天气；坐标由调用方保证最多两位小数（接口的限制）。 */
export async function fetchQWeatherCurrent(
  config: QWeatherConfig,
  latitude: string,
  longitude: string,
  signal: AbortSignal,
): Promise<QWeatherCurrent> {
  const key = `${latitude},${longitude}`;
  const now = Date.now();
  for (const [entry, value] of cache) if (value.expires <= now) cache.delete(entry);
  const cached = cache.get(key);
  if (cached) return cached.data;

  const url = new URL(`https://${config.host}/weather/v1/current/${latitude}/${longitude}`);
  url.search = new URLSearchParams({ lang: "zh" }).toString();
  const response = await fetch(url, {
    signal,
    redirect: "error",
    cache: "no-store",
    credentials: "omit",
    headers: { Accept: "application/json", "X-QW-Api-Key": config.key, "User-Agent": "WearMind-weather/1.0" },
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("upstream_unavailable");
  }
  const data = normalizeQWeather(await response.json());
  if (cache.size >= CACHE_LIMIT) cache.delete(cache.keys().next().value!);
  cache.set(key, { data, expires: now + CACHE_TTL_MS });
  return data;
}
