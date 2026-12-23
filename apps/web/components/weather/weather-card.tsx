"use client";

import { useEffect, useRef, useState } from "react";
import { QUICK_CITIES, clothingTip, searchCities, weatherLabel, type WeatherPlace } from "@/lib/weather";
import { useWeather } from "./weather-provider";

export function WeatherCard({ compact = false, onChoose }: { compact?: boolean; onChoose?: () => void }) {
  const { place, weather, pending, error, locating, location, locationError, locationAccuracy, choose, locate, cancelLocation, clear, refresh } = useWeather();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<WeatherPlace[]>([]);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [editing, setEditing] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const seq = useRef(0);
  useEffect(() => () => { ++seq.current; controller.current?.abort(); }, []);
  const select = (p: WeatherPlace) => { ++seq.current; controller.current?.abort(); setSearching(false); setResults([]); setSearchError(null); setEditing(false); void choose(p); onChoose?.(); };
  const sourceLink = weather?.source === "qweather"
    ? { href: "https://www.qweather.com/", label: "和风天气（实况）" }
    : weather?.source === "met_no"
      ? { href: "https://www.met.no/", label: "挪威气象局 MET Norway（备用源）" }
      : { href: "https://open-meteo.com/", label: "Open-Meteo" };
  // 和风天气要求把返回的归因信息与数据一起展示；只渲染合法的 https 链接。
  const attributions = (weather?.attribution ?? "").split(" · ").flatMap(item => {
    if (!item.startsWith("https://")) return [];
    try {
      const url = new URL(item);
      return [{ href: url.href, label: url.hostname }];
    } catch {
      return [];
    }
  });
  return <section className="wm-weather" aria-label="当地天气">
    {!compact && <div className="wm-weather-heading"><div><span className="wm-page-kicker">DRESS FOR THE DAY</span><h2>先看看天气，再决定怎么穿。</h2></div><svg className="wm-weather-symbol" viewBox="0 0 64 64" fill="none" aria-hidden="true"><circle cx="32" cy="32" r="13" stroke="currentColor" strokeWidth="1.5"/><path d="M32 3v9m0 40v9M3 32h9m40 0h9M11 11l7 7m28 28 7 7m0-42-7 7M18 46l-7 7" stroke="currentColor" strokeWidth="1.5"/></svg></div>}
    <p className="wm-weather-privacy">确认的城市会保留在当前浏览器标签页，刷新后自动更新天气，可随时清除。使用定位时，浏览器会将定位坐标发给 BigDataCloud 查询地址。生成 AI 搭配时仅使用天气数值。</p>
    {(place || pending) && <div className="wm-weather-current" aria-live="polite" aria-busy={pending}>
      <div><span className="wm-weather-city">{place?.name ?? "正在定位…"}</span>{weather ? <><p className="wm-weather-temperature">{Math.round(weather.temperature)}<span>°C</span><small>{weather.conditionText ?? weatherLabel(weather.code)}</small></p><p className="wm-weather-metrics">体感 {weather.feelsLike === null ? "—" : Math.round(weather.feelsLike)}°C <span>湿度 {weather.humidity === null ? "—" : Math.round(weather.humidity)}%</span> 风速 {weather.wind === null ? "—" : Math.round(weather.wind)} km/h</p></> : <p className="wm-weather-wait">{pending ? "正在获取天气…" : "暂无天气数据"}</p>}</div>
      {weather && !compact && <div className="wm-weather-tip"><span>出门穿衣参考</span><p>{clothingTip(weather)}</p></div>}
    </div>}
    {weather && <p className="wm-weather-timestamp">数据时间 {new Date(weather.time).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}（本机时区） · 页面可见时每 15 分钟更新{weather.fetchedAt - weather.time > 90 * 60 * 1000 ? " · 数据较旧，请谨慎参考" : ""}</p>}
    {error && <p role="status" className="wm-weather-error">{error}</p>}
    {locationError && <p role="status" className="wm-weather-error">{locationError}</p>}
    <div className="wm-weather-actions"><button type="button" onClick={() => setEditing(v => !v)} aria-expanded={!place || editing}>{place ? "更换城市" : "选择城市"}</button><button type="button" onClick={locate} disabled={locating}>{locating ? "正在定位和查询地址…" : "◎ 使用当前位置"}</button>{place && <><button type="button" onClick={refresh} disabled={pending}>刷新天气</button><button type="button" onClick={clear}>清除位置</button></>}</div>
    {location && <div className="wm-location-confirm">
      <p role="status">定位地址 <strong>{location.name}</strong></p>
      {locationAccuracy !== null && <p role="status" className={locationAccuracy > 2000 ? "wm-weather-error" : undefined}>
        {locationAccuracy > 2000
          ? `定位精度约 ${Math.round(locationAccuracy / 1000)} 公里，可能不是准确位置，建议改选城市。`
          : `定位精度约 ${Math.max(10, Math.round(locationAccuracy / 10) * 10)} 米。`}
      </p>}
      <div className="wm-weather-actions">
        <button type="button" onClick={() => select(location)}>确认使用此位置</button>
        <button type="button" onClick={() => { cancelLocation(); setEditing(true); }}>改选城市</button>
      </div>
    </div>}
    {(!place || editing) && <div className="wm-weather-picker"><form onSubmit={async e => {
      e.preventDefault(); const name = query.trim(); if (name.length < 2) { setSearchError("请输入至少两个字，例如上海、杭州或 London"); return; }
      const id = ++seq.current; controller.current?.abort(); const abort = new AbortController(); controller.current = abort; setSearching(true); setSearchError(null); setResults([]);
      try { const matches = await searchCities(name, abort.signal); if (id === seq.current) { setResults(matches); if (!matches.length) setSearchError("没有找到城市，试试去掉“市”或使用拼音 / 英文名称"); } }
      catch { if (id === seq.current) setSearchError("城市搜索暂时不可用，可选择下方常用城市"); }
      finally { if (id === seq.current) setSearching(false); }
    }}><label htmlFor="weather-city-query">城市 / 区县</label><div className="wm-weather-search"><input id="weather-city-query" value={query} onChange={e => { ++seq.current; controller.current?.abort(); setSearching(false); setResults([]); setSearchError(null); setQuery(e.target.value); }} maxLength={80} placeholder="搜索城市，例如：上海 / 杭州" autoComplete="off"/><button type="submit" disabled={searching}>{searching ? "搜索中…" : "搜索城市"}</button></div></form>
      {searchError && <p role="status" className="wm-weather-error">{searchError}</p>}
      {results.length > 0 && <ul className="wm-weather-results" aria-label="城市搜索结果">{results.map((p, i) => <li key={`${p.latitude}:${p.longitude}:${i}`}><button type="button" onClick={() => select(p)}>{p.name}<span>选择 ↗</span></button></li>)}</ul>}
      <div className="wm-weather-quick" aria-label="常用城市">{QUICK_CITIES.map(p => <button key={p.name} type="button" onClick={() => select(p)}>{p.name}</button>)}</div>
    </div>}
    <p className="wm-weather-source">{weather?.source === "qweather" ? "当前天气为实况数据，分钟级更新。" : "当前天气为模式估算，可能与当地实况有差异。"} <a href={sourceLink.href} target="_blank" rel="noreferrer">天气：{sourceLink.label}</a> · <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noreferrer">CC BY 4.0</a> · 城市：GeoNames（内置中国城市表 + 接口检索）{attributions.map(item => <> · <a key={item.href} href={item.href} target="_blank" rel="noreferrer">{item.label}</a></>)}</p>
  </section>;
}
