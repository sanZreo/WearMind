import data from "./cities-cn.json";

/**
 * 中国城市本地检索表（由 `scripts/build_cities_cn.py` 从 GeoNames 数据生成）。
 *
 * 为什么需要它：Open-Meteo 的地理编码接口按相关度排序，对中文城市名不可靠——
 * 搜"绵阳"只会返回贵州遵义的一个同名村。用户在结果里选中它，天气就会取到
 * 完全错误的地点。这里用同一份 GeoNames 数据，但按行政级别与人口筛选，
 * 中文名与省份经 Open-Meteo 的中文名对齐，保证常见城市名能搜到正确的那个。
 *
 * 字段：n 显示名；p 省份；a 英文/拼音名；s 其它中文写法（"|"分隔）；
 * lat/lon 坐标；pop 人口（补充条目为 0）；id GeoNames ID。
 */
export type CityEntry = { n: string; p: string; a: string; s: string; lat: number; lon: number; pop: number; id: number };

const CITIES = data as CityEntry[];
const ADMIN_TAIL = /[市县区省镇乡]$/;

function normalize(query: string): string {
  const text = query.trim().toLowerCase();
  return text.length >= 3 && ADMIN_TAIL.test(text) ? text.slice(0, -1) : text;
}

function score(entry: CityEntry, query: string): number {
  const name = entry.n.toLowerCase();
  const aliases = entry.s ? entry.s.toLowerCase().split("|") : [];
  const pinyin = entry.a;
  if (name === query) return 100;
  if (aliases.some(alias => alias === query)) return 90;
  if (name.startsWith(query)) return 80;
  if (aliases.some(alias => alias.startsWith(query))) return 70;
  if (pinyin && pinyin === query) return 65;
  if (pinyin && pinyin.startsWith(query)) return 60;
  if (name.includes(query)) return 50;
  if (aliases.some(alias => alias.includes(query))) return 40;
  if (pinyin && pinyin.includes(query)) return 30;
  return 0;
}

export type LocalCity = { name: string; latitude: number; longitude: number; id: number };

/**
 * 在本地表里按中文名、别名或拼音检索城市，按匹配强度、其次人口排序。
 * 结果里的 name 已经是"城市 · 省份"的展示形式。
 */
export function searchLocalCities(query: string, limit = 6): LocalCity[] {
  const text = normalize(query);
  if (text.length < 2) return [];
  const scored: { entry: CityEntry; score: number }[] = [];
  for (const entry of CITIES) {
    const value = score(entry, text);
    if (value > 0) scored.push({ entry, score: value });
  }
  scored.sort((left, right) => right.score - left.score || right.entry.pop - left.entry.pop || left.entry.n.localeCompare(right.entry.n, "zh-CN"));
  return scored.slice(0, limit).map(({ entry }) => ({
    name: entry.p ? `${entry.n} · ${entry.p}` : entry.n,
    latitude: entry.lat,
    longitude: entry.lon,
    id: entry.id,
  }));
}

/** 供界面提示数据来源与规模。 */
export function localCityCount(): number {
  return CITIES.length;
}
