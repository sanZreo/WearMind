export type WeatherPlace = { name: string; latitude: number; longitude: number };
export type WeatherSource = "qweather" | "open_meteo" | "met_no";
export type CurrentWeather = { temperature: number; feelsLike: number | null; humidity: number | null; wind: number | null; rain: number | null; code: number; time: number; fetchedAt: number; source: WeatherSource; conditionText: string | null; attribution: string | null };

export const QUICK_CITIES: WeatherPlace[] = [
  { name: "北京", latitude: 39.90, longitude: 116.41 },
  { name: "上海", latitude: 31.23, longitude: 121.47 },
  { name: "广州", latitude: 23.13, longitude: 113.26 },
  { name: "成都", latitude: 30.57, longitude: 104.07 },
  { name: "武汉", latitude: 30.59, longitude: 114.31 },
  { name: "杭州", latitude: 30.27, longitude: 120.15 },
];

export class WeatherError extends Error {}

export async function locateAddress(place: WeatherPlace, signal: AbortSignal): Promise<WeatherPlace> {
  const url = new URL("https://api.bigdatacloud.net/data/reverse-geocode-client");
  url.search = new URLSearchParams({
    latitude: String(place.latitude), longitude: String(place.longitude), localityLanguage: "zh",
  }).toString();
  const response = await fetch(url, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(6500)]),
    credentials: "omit", cache: "no-store", redirect: "error", referrerPolicy: "no-referrer",
  });
  if (!response.ok) throw new WeatherError("已取得定位，暂时无法解析地址");
  const address = await response.json();
  const text = (value: unknown) => (typeof value === "string" && value.trim().length > 0 && value.length <= 80 ? value.trim() : null);
  const city = text(address.city) ?? text(address.principalSubdivision);
  const locality = text(address.locality);
  const country = address.countryCode === "CN" ? null : text(address.countryName);
  // 只保留"城市 · 区县"，国内不再重复写国名，避免"中华人民共和国 · 四川省 · 成都市 · 武侯區"这种冗长串。
  const parts = [country, city, locality === city ? null : locality].filter((part): part is string => part !== null);
  if (!parts.length) throw new WeatherError("已取得定位，暂时无法解析地址");
  return { ...place, name: [...new Set(parts)].join(" · ") };
}

async function json(url: URL, signal: AbortSignal): Promise<unknown> {
  const budget = AbortSignal.any([signal, AbortSignal.timeout(12000)]);
  const params = new URLSearchParams(url.search);
  const kind = url.hostname === "geocoding-api.open-meteo.com" ? "search" : "forecast";
  const relay = new URLSearchParams({ kind });
  for (const key of kind === "search" ? ["name"] : ["latitude", "longitude"]) relay.set(key, params.get(key) ?? "");
  const get = async (target: string) => {
    const response = await fetch(target, { signal: budget, credentials: "omit", referrerPolicy: "no-referrer", cache: "no-store" });
    if (response.status === 429) throw new WeatherError("天气服务请求较多，请稍后再试");
    if (!response.ok) throw new Error("upstream_unavailable");
    return response.json();
  };
  try {
    try { return await get(`/weather-service?${relay}`); }
    catch (error) {
      if (error instanceof WeatherError || budget.aborted) throw error;
      // At most one alternate channel, sharing the same total deadline.
      return await get(url.toString());
    }
  } catch (error) {
    if (signal.aborted) throw error;
    if (error instanceof WeatherError) throw error;
    if (budget.aborted) throw new WeatherError("天气查询超时，请刷新重试或手动选择城市");
    throw new WeatherError("天气连接失败，请检查网络后刷新，或选择其他城市");
  }
}

type RemotePlace = { name: string; admin1?: string; country?: string; latitude: number; longitude: number; population?: number };

async function searchRemote(name: string, signal: AbortSignal): Promise<WeatherPlace[]> {
  const url = new URL("https://geocoding-api.open-meteo.com/v1/search");
  url.search = new URLSearchParams({ name, count: "8", language: "zh", format: "json" }).toString();
  const raw = await json(url, signal) as { results?: RemotePlace[] };
  if (!raw || !Array.isArray(raw.results)) return [];
  return raw.results
    .filter(p => typeof p.name === "string" && validCoords(p))
    // 接口按相关度排序，同名小村可能排在真正的城市前面；按人口重排，避免用户误选。
    .sort((a, b) => (b.population ?? 0) - (a.population ?? 0))
    .map(p => ({ name: [...new Set([p.name, p.admin1, p.country].filter(Boolean))].join(" · "), latitude: p.latitude, longitude: p.longitude }));
}

/**
 * 城市检索：先查本地中国城市表（准确、可离线），再合并 Open-Meteo 的结果。
 * 本地表覆盖常见中文城市；查不到或想找国外城市时仍由接口兜底。
 * 只要本地有结果，接口失败就不算失败。
 */
export async function searchCities(name: string, signal: AbortSignal): Promise<WeatherPlace[]> {
  const { searchLocalCities } = await import("./cities-cn");
  const merged: WeatherPlace[] = searchLocalCities(name);
  let remoteError: unknown = null;
  try {
    for (const place of await searchRemote(name, signal)) {
      if (merged.some(existing => existing.name === place.name)) continue;
      if (merged.some(existing => Math.abs(existing.latitude - place.latitude) < 0.05 && Math.abs(existing.longitude - place.longitude) < 0.05)) continue;
      merged.push(place);
    }
  } catch (error) {
    if (signal.aborted) throw error;
    remoteError = error;
  }
  if (merged.length === 0 && remoteError) throw remoteError;
  return merged.slice(0, 8);
}

function validCoords(p: { latitude: number; longitude: number }) {
  return Number.isFinite(p.latitude) && Math.abs(p.latitude) <= 90 && Number.isFinite(p.longitude) && Math.abs(p.longitude) <= 180;
}

export async function fetchWeather(place: WeatherPlace, signal: AbortSignal): Promise<CurrentWeather> {
  if (!validCoords(place)) throw new Error("位置信息无效，请重新选择城市");
  const url = new URL("https://api.open-meteo.com/v1/forecast");
  url.search = new URLSearchParams({ latitude: place.latitude.toFixed(2), longitude: place.longitude.toFixed(2), current: "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,precipitation,weather_code", timezone: "auto", timeformat: "unixtime", forecast_days: "1" }).toString();
  const raw = await json(url, signal) as { source?: string; current?: Record<string, number | null>; condition_text?: unknown; attribution?: unknown };
  const c = raw?.current;
  if (!c || !["temperature_2m", "weather_code", "time"].every(k => typeof c[k] === "number" && Number.isFinite(c[k]))) throw new WeatherError("天气数据不完整，请刷新重试");
  const source: WeatherSource = raw.source === "qweather" || raw.source === "met_no" ? raw.source : "open_meteo";
  return {
    temperature: c.temperature_2m!,
    feelsLike: optional(c.apparent_temperature),
    humidity: optional(c.relative_humidity_2m),
    wind: optional(c.wind_speed_10m),
    rain: optional(c.precipitation),
    code: c.weather_code!,
    time: c.time! * 1000,
    fetchedAt: Date.now(),
    source,
    conditionText: typeof raw.condition_text === "string" ? raw.condition_text : null,
    attribution: typeof raw.attribution === "string" ? raw.attribution : null,
  };
}

function optional(value: number | null | undefined): number | null { return typeof value === "number" && Number.isFinite(value) ? value : null; }

export function weatherLabel(code: number): string {
  if (code === 0) return "晴";
  if ([1, 2].includes(code)) return "晴间多云";
  if (code === 3) return "阴";
  if ([45, 48].includes(code)) return "雾";
  if ([51, 53, 55, 56, 57].includes(code)) return "毛毛雨";
  if ([61, 63, 65, 66, 67, 80, 81, 82].includes(code)) return "雨";
  if ([71, 73, 75, 77, 85, 86].includes(code)) return "雪";
  if ([95, 96, 99].includes(code)) return "雷雨";
  return "天气状况未知";
}

export function clothingTip(w: CurrentWeather): string {
  const temp = w.feelsLike ?? w.temperature;
  const layers = temp < 5 ? "体感偏冷，考虑保暖内层与厚外套。" : temp < 15 ? "体感较凉，考虑长袖叠穿与外套。" : temp < 23 ? "体感温和，可以薄层叠穿，方便增减。" : "体感偏暖，考虑轻薄、透气的衣物。";
  const rain = (w.rain !== null && w.rain > 0) || [51,53,55,56,57,61,63,65,66,67,80,81,82,95,96,99].includes(w.code);
  return (w.feelsLike === null ? layers.replaceAll("体感", "气温") : layers) + (rain ? " 有降水可能，出门记得雨具，注意鞋履防水。" : "") + (w.wind !== null && w.wind >= 25 ? " 风较大，可考虑防风外层。" : "");
}
