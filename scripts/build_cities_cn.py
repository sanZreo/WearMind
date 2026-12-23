"""从 GeoNames 数据生成"中国城市本地检索表"。

为什么需要它：城市搜索原先完全依赖 Open-Meteo 的 GeoNames 检索接口，该接口按相关度
排序，对中文名极不可靠——例如搜"绵阳"只返回贵州遵义的一个同名村（27.54, 106.44），
用户一旦选中，天气就会取到完全错误的地点。本地表用同一份 GeoNames 数据，但按行政级别
与人口筛选并排序，保证中文城市名能搜到正确的那个。

用法（在仓库根目录）：

    uv run --with zhconv python scripts/build_cities_cn.py \
        <cities5000.txt> apps/web/lib/cities-cn.json

数据来源：
    - 坐标、人口、行政级别：https://download.geonames.org/export/dump/cities5000.zip
    - 中文名与省份：Open-Meteo 地理编码接口（同一份 GeoNames 数据，按 geonameid 或距离对齐）
两者均为 GeoNames 数据，CC BY 4.0。生成结果已随仓库提交，仅在需要刷新数据时重新运行。
"""

from __future__ import annotations

import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import zhconv

CJK = re.compile(r"^[\u4e00-\u9fff·]{2,14}$")
ADMIN_TAIL = ("市", "县", "区", "省", "镇", "乡")
KEEP_CODES = {"PPLA", "PPLA2", "PPLA3"}
MIN_POPULATION = 100_000
MAX_ALIASES = 4
MATCH_RADIUS_KM = 30.0
GEOCODING = "https://geocoding-api.open-meteo.com/v1/search"
USER_AGENT = "WearMind-city-table/1.0"

# GeoNames 一级行政区代码（与 admin1CodesASCII.txt 的 CN.* 一致）→ 中文简称。
# 仅在接口没给出省份时兜底；GeoNames 的代码不是国标代码（四川是 CN.32，不是 51）。
PROVINCES = {
    "01": "安徽", "02": "浙江", "03": "江西", "04": "江苏", "05": "吉林",
    "06": "青海", "07": "福建", "08": "黑龙江", "09": "河南", "10": "河北",
    "11": "湖南", "12": "湖北", "13": "新疆", "14": "西藏", "15": "甘肃",
    "16": "广西", "18": "贵州", "19": "辽宁", "20": "内蒙古", "21": "宁夏",
    "22": "北京", "23": "上海", "24": "山西", "25": "山东", "26": "陕西",
    "28": "天津", "29": "云南", "30": "广东", "31": "海南", "32": "四川",
    "33": "重庆",
}


def strip_tail(name: str) -> str:
    return name[:-1] if len(name) >= 3 and name[-1] in ADMIN_TAIL else name


def cjk_candidates(alternates: str, name: str) -> list[str]:
    """把候选名转成简体并去重（保留出现顺序）。"""
    names: list[str] = []
    for raw in [*alternates.split(","), name]:
        text = zhconv.convert(raw.strip(), "zh-cn")
        if CJK.match(text) and text not in names:
            names.append(text)
    return names


def vote_name(names: list[str]) -> str | None:
    """没有权威中文名时的兜底：按"核心名"出现次数投票，同票取短。"""

    def core(text: str) -> str:
        changed = True
        while changed:
            changed = False
            for suffix in ADMIN_TAIL:
                if text.endswith(suffix) and len(text) - len(suffix) >= 2:
                    text = text[:-1]
                    changed = True
                    break
        return text

    if not names:
        return None
    votes = Counter(core(name) for name in names)
    first_seen: dict[str, int] = {}
    for index, name in enumerate(names):
        first_seen.setdefault(core(name), index)
    best = max(votes, key=lambda key: (votes[key], -len(key), -first_seen[key]))
    same = [name for name in names if core(name) == best]
    return strip_tail(min(same, key=len))


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(a))


def search(name: str) -> list[dict]:
    query = urllib.parse.urlencode({"name": name, "count": "10", "language": "zh", "format": "json"})
    for attempt in range(3):
        try:
            request = urllib.request.Request(f"{GEOCODING}?{query}", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return [item for item in (payload.get("results") or []) if item.get("country_code") == "CN"]
        except Exception:
            if attempt == 2:
                return []
            time.sleep(1.5 * (attempt + 1))
    return []


def resolve(row: dict) -> tuple[str, str]:
    """返回 (中文名, 省份)；中文名为空表示没找到。"""
    for query in (row["name"], row["ascii"]):
        if not query:
            continue
        for item in search(query):
            if item.get("id") == row["id"]:
                return str(item.get("name") or ""), str(item.get("admin1") or "")
    for candidate in row["candidates"][:6]:
        for item in search(candidate):
            if not CJK.match(str(item.get("name") or "")):
                continue
            if distance_km(row["lat"], row["lon"], item["latitude"], item["longitude"]) <= MATCH_RADIUS_KM:
                return str(item["name"]), str(item.get("admin1") or "")
    return "", ""


def harvest(row: dict, display: str) -> list[dict]:
    """补充"行政区名"条目。

    GeoNames 记录的是行政驻地（例如佛山顺德区记成"大良"），而用户搜的是"顺德"。
    这里对带行政区后缀、且去掉后缀后与显示名不同的候选名再查一次，
    命中 30 公里内的同名地点就作为独立条目补进来，不改动原有条目。
    """
    extras: list[dict] = []
    for candidate in row["candidates"][:6]:
        if not candidate.endswith(ADMIN_TAIL):
            continue
        base = strip_tail(candidate)
        if base == display or len(base) < 2:
            continue
        for item in search(base):
            name = str(item.get("name") or "")
            if not CJK.match(name) or item.get("id") == row["id"]:
                continue
            if distance_km(row["lat"], row["lon"], item["latitude"], item["longitude"]) > MATCH_RADIUS_KM:
                continue
            extras.append(
                {
                    "n": strip_tail(name),
                    "p": str(item.get("admin1") or ""),
                    "a": "",
                    "s": "",
                    "lat": round(float(item["latitude"]), 3),
                    "lon": round(float(item["longitude"]), 3),
                    "pop": 0,
                    "id": int(item["id"]),
                }
            )
            break
    return extras


def build(source: Path) -> tuple[list[dict], int, int]:
    rows: list[dict] = []
    for line in source.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) < 19 or parts[8] != "CN" or parts[6] != "P":
            continue
        code, population = parts[7], int(parts[14] or 0)
        if code not in KEEP_CODES and population < MIN_POPULATION:
            continue
        if not parts[1].strip():
            continue
        rows.append(
            {
                "id": int(parts[0]),
                "name": parts[1].strip(),
                "ascii": parts[2].strip(),
                "admin1": parts[10],
                "candidates": cjk_candidates(parts[3], parts[1]),
                "lat": round(float(parts[4]), 3),
                "lon": round(float(parts[5]), 3),
                "pop": population,
            }
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        resolved = list(pool.map(resolve, rows))

    entries: list[dict] = []
    pairs: list[tuple[dict, str]] = []
    missing, fallback = 0, 0
    for row, (official, province) in zip(rows, resolved):
        if official and CJK.match(official):
            display = strip_tail(official)
        else:
            display = vote_name(row["candidates"])
            fallback += 1
        if display is None:
            missing += 1
            continue
        province = province or PROVINCES.get(row["admin1"], "")
        aliases = [name for name in row["candidates"] if name != display][:MAX_ALIASES]
        pairs.append((row, display))
        entries.append(
            {
                "n": display,
                "p": "" if province == display else province,
                "a": row["ascii"].lower(),
                "s": "|".join(aliases),
                "lat": row["lat"],
                "lon": row["lon"],
                "pop": row["pop"],
                "id": row["id"],
            }
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        harvested = list(pool.map(lambda pair: harvest(pair[0], pair[1]), pairs))

    known_ids = {entry["id"] for entry in entries}
    known_names = {entry["n"] for entry in entries}
    for group in harvested:
        for extra in group:
            if extra["id"] in known_ids or extra["n"] in known_names:
                continue
            known_ids.add(extra["id"])
            known_names.add(extra["n"])
            entries.append(extra)

    entries.sort(key=lambda item: (-item["pop"], item["n"]))
    return entries, missing, fallback


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    entries, missing, fallback = build(source)
    target.write_text(
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(f"写入 {target}，共 {len(entries)} 条，{target.stat().st_size} 字节")
    print(f"无中文名被跳过 {missing} 条；未取到权威中文名、走兜底投票 {fallback} 条")
    print("人口前 12 条：")
    for item in entries[:12]:
        print(f"  {item['n']} · {item['p'] or '—'} · {item['a']} · {item['lat']},{item['lon']} · 别名 {item['s'] or '—'}")
    print("抽查：")
    for keyword in ("绵阳", "张家界", "满洲里", "顺德", "鄂尔多斯", "乌鲁木齐", "延吉", "义乌", "大理"):
        hit = [item for item in entries if keyword in item["n"] or keyword in item["s"]][:2]
        print(f"  {keyword}: " + ("；".join(f"{i['n']}({i['p'] or '—'}) {i['lat']},{i['lon']}" for i in hit) or "无"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
