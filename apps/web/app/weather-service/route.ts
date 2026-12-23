// Fixed upstreams only. Never relay cookies, credentials or user-supplied URLs.
import { fetchQWeatherCurrent, readQWeatherConfig } from "./qweather";

const headers = { "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff" };
// 按客户端分桶限流：进程级共享计数时，一个客户端打满额度会让所有人都收到 429。
const RATE_LIMIT_PER_MINUTE = 120;
const RATE_BUCKET_LIMIT = 512;
const rateBuckets = new Map<string, { count: number; resetAt: number }>();
function clientKey(request: Request): string {
  const forwarded = request.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
  const realIp = request.headers.get("x-real-ip")?.trim();
  return (forwarded || realIp || "unknown").slice(0, 64);
}
function overRateLimit(request: Request, now: number): boolean {
  if (rateBuckets.size >= RATE_BUCKET_LIMIT) {
    for (const [key, bucket] of rateBuckets) if (bucket.resetAt <= now) rateBuckets.delete(key);
    // 桶满且都未过期：拒绝新 key，不让内存随来源数无限增长。
    if (rateBuckets.size >= RATE_BUCKET_LIMIT) return true;
  }
  const key = clientKey(request);
  const bucket = rateBuckets.get(key);
  if (!bucket || bucket.resetAt <= now) {
    rateBuckets.set(key, { count: 1, resetAt: now + 60_000 });
    return false;
  }
  bucket.count += 1;
  return bucket.count > RATE_LIMIT_PER_MINUTE;
}
const fallbackCache = new Map<string, { expires: number; data: unknown }>();
const fail = (code: string, status: number) => Response.json({ error: code }, { status, headers });

export async function GET(request: Request) {
  const query = new URL(request.url).searchParams;
  const kind = query.get("kind");
  let upstream: URL;
  if (kind === "forecast") {
    const latitude = query.get("latitude") ?? "";
    const longitude = query.get("longitude") ?? "";
    const coordinate = /^-?\d{1,3}(\.\d{1,2})?$/;
    if (!coordinate.test(latitude) || !coordinate.test(longitude) || Math.abs(Number(latitude)) > 90 || Math.abs(Number(longitude)) > 180) return fail("invalid_query", 400);
    upstream = new URL("https://api.open-meteo.com/v1/forecast");
    upstream.search = new URLSearchParams({ latitude, longitude, current: "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,precipitation,weather_code", timezone: "auto", timeformat: "unixtime", forecast_days: "1" }).toString();
  } else if (kind === "search") {
    const name = (query.get("name") ?? "").trim();
    if (name.length < 2 || name.length > 80) return fail("invalid_query", 400);
    upstream = new URL("https://geocoding-api.open-meteo.com/v1/search");
    upstream.search = new URLSearchParams({ name, count: "6", language: "zh", format: "json" }).toString();
  } else return fail("invalid_query", 400);
  // A bounded per-client allowance plus a process-wide cap only through bucket eviction.
  const now = Date.now();
  if (overRateLimit(request, now)) return fail("rate_limited", 429);
  const budget = AbortSignal.any([request.signal, AbortSignal.timeout(9000)]);
  // 配了和风天气就先取实况（1 公里分辨率、分钟级）；失败或没配都继续走下面的免费源。
  if (kind === "forecast") {
    const qweather = readQWeatherConfig();
    if (qweather) {
      try {
        const data = await fetchQWeatherCurrent(
          qweather,
          query.get("latitude") ?? "",
          query.get("longitude") ?? "",
          AbortSignal.any([budget, AbortSignal.timeout(4000)]),
        );
        return Response.json(data, { headers });
      } catch (error) {
        // 回退要留痕，否则排障只剩"来源变了"；只记错误类名，绝不记密钥或请求头。
        console.warn("[weather] qweather fallback:", error instanceof Error ? error.name : "unknown");
      }
    }
  }
  const read = async (url: URL, ms: number) => {
    const response = await fetch(url, { signal: AbortSignal.any([budget, AbortSignal.timeout(ms)]), redirect: "error", cache: "no-store", credentials: "omit", headers: { Accept: "application/json", "User-Agent": "WearMind-local-weather/1.0" } });
    if (!response.ok) { await response.body?.cancel(); throw new Error("upstream_unavailable"); }
    const reader = response.body?.getReader();
    if (!reader) throw new Error("invalid_response");
    let size = 0;
    const chunks: Uint8Array[] = [];
    try {
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        size += chunk.value.byteLength;
        if (size > 128 * 1024) { await reader.cancel(); throw new Error("invalid_response"); }
        chunks.push(chunk.value);
      }
    } finally { reader.releaseLock(); }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    return { data: JSON.parse(new TextDecoder().decode(bytes)), expires: Date.parse(response.headers.get("expires") ?? "") };
  };
  try {
    // Open-Meteo 在国内访问常常超过 2.5 秒；给足时间，避免动不动就退到更粗的备用源。
    const value = await read(upstream, kind === "forecast" ? 6000 : 8000);
    if (kind === "forecast" && typeof value.data?.current?.temperature_2m !== "number") throw new Error("invalid_response");
    return Response.json({ ...value.data, source: "open_meteo" }, { headers });
  } catch (error) {
    console.warn("[weather] open_meteo fallback:", error instanceof Error ? error.name : "unknown");
    if (kind !== "forecast" || budget.aborted) return fail("upstream_unavailable", 502);
  }
  // Independent fixed source when Open-Meteo is unreachable. No arbitrary URL input.
  const key = upstream.searchParams.get("latitude") + ":" + upstream.searchParams.get("longitude");
  for (const [k, value] of fallbackCache) if (value.expires <= now) fallbackCache.delete(k);
  const cached = fallbackCache.get(key);
  if (cached) return Response.json(cached.data, { headers });
  try {
    const met = new URL("https://api.met.no/weatherapi/locationforecast/2.0/compact");
    met.search = new URLSearchParams({ lat: upstream.searchParams.get("latitude")!, lon: upstream.searchParams.get("longitude")! }).toString();
    const value = await read(met, 5000);
    type Period = { summary?: { symbol_code?: string }; details?: { precipitation_amount?: number } };
    type Entry = { time: string; data: { instant: { details: { air_temperature: number; relative_humidity?: number; wind_speed?: number } }; next_1_hours?: Period } };
    const series: Entry[] = value.data?.properties?.timeseries;
    if (!Array.isArray(series) || series.length === 0) throw new Error("invalid_response");
    const entry = series.reduce((a, b) => Math.abs(Date.parse(a.time) - now) <= Math.abs(Date.parse(b.time) - now) ? a : b);
    const d = entry.data.instant.details;
    const symbol = entry.data.next_1_hours?.summary?.symbol_code ?? "";
    const code = symbol.includes("thunder") ? 95 : symbol.includes("snow") || symbol.includes("sleet") ? 73 : symbol.includes("rain") ? 63 : symbol.includes("fog") ? 45 : symbol.startsWith("clearsky") ? 0 : symbol.startsWith("fair") ? 1 : symbol.startsWith("partlycloudy") ? 2 : symbol.startsWith("cloudy") ? 3 : -1;
    if (!Number.isFinite(d.air_temperature) || !Number.isFinite(Date.parse(entry.time))) throw new Error("invalid_response");
    const data = { source: "met_no", current: { time: Date.parse(entry.time) / 1000, temperature_2m: d.air_temperature, apparent_temperature: null, relative_humidity_2m: d.relative_humidity ?? null, wind_speed_10m: d.wind_speed == null ? null : d.wind_speed * 3.6, precipitation: entry.data.next_1_hours?.details?.precipitation_amount ?? null, weather_code: code } };
    if (fallbackCache.size >= 128) fallbackCache.delete(fallbackCache.keys().next().value!);
    fallbackCache.set(key, { data, expires: Number.isFinite(value.expires) && value.expires > now ? value.expires : now + 15 * 60 * 1000 });
    return Response.json(data, { headers });
  } catch { return fail("upstream_unavailable", 502); }
}
