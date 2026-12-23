import type { ItemCategory, OutfitOccasion } from "./api";
import type { CurrentWeather } from "./weather";
import { weatherLabel } from "./weather";

// Coordinated style families for the public catalogue. No personal item IDs.
type Style = readonly [name: string, top: string, light: string, warm: string, bottom: string, shoes: string, coat: string];
const styles = {
  tailoring: ["利落剪裁", "雾蓝衬衫", "亚麻短袖衬衫", "炭灰高领针织衫", "海军蓝直筒西裤", "黑色德比鞋", "羊毛翻领大衣"],
  classic: ["柔和通勤", "米白针织上衣", "白色短袖针织衫", "米色羊毛衫", "深灰垂感长裤", "棕色乐福鞋", "驼色外套"],
  denim: ["蓝白日常", "条纹长袖上衣", "白色棉质短袖", "海军蓝绞花毛衣", "水洗蓝牛仔裤", "帆布鞋", "藏蓝夹克"],
  relaxed: ["宽松叠搭", "浅灰卫衣", "薄荷绿宽松短袖", "加绒连帽衫", "米色宽腿裤", "复古运动鞋", "短款棉服"],
  soft: ["轻柔层次", "浅蓝垂感衬衫", "奶油色无袖上衣", "柔粉色羊毛针织衫", "藏蓝百褶半裙", "玛丽珍鞋", "米白长大衣"],
  evening: ["微光夜色", "缎面墨绿衬衫", "缎面短袖上衣", "黑色细绒高领衫", "黑色阔腿裤", "黑色短靴", "黑色长外套"],
  track: ["轻快运动", "速干长袖", "透气运动短袖", "保暖运动打底衫", "弹力训练裤", "训练鞋", "运动防风夹克"],
  trail: ["户外机能", "速干拼色上衣", "轻量速干短袖", "抓绒上衣", "轻量户外长裤", "防滑徒步鞋", "带帽冲锋衣"],
} as const satisfies Record<string, Style>;

const rotations: Record<OutfitOccasion, readonly (keyof typeof styles)[]> = {
  casual: ["denim", "relaxed", "classic"], work: ["tailoring", "classic"],
  date: ["soft", "classic", "evening"], party: ["evening", "soft"],
  sport: ["track", "trail"], travel: ["trail", "denim", "relaxed"],
  formal: ["tailoring", "evening"], other: ["relaxed", "classic", "denim"],
};

export type OpenLook = {
  name: string;
  pieces: { category: ItemCategory; name: string }[];
  context: string;
};

export function openLooks(occasion: OutfitOccasion, weather: CurrentWeather | null, city: string): OpenLook[] {
  const temperature = weather && (weather.feelsLike ?? weather.temperature);
  const cold = temperature !== null && temperature < 16;
  const hot = temperature !== null && temperature >= 25;
  const wetCodes = [51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99];
  const wet = weather !== null && ((weather.rain ?? 0) > 0 || wetCodes.includes(weather.code));
  const windy = (weather?.wind ?? 0) >= 25;

  return rotations[occasion].map(key => {
    const [name, top, light, warm, bottom, shoes, coat] = styles[key];
    const pieces: OpenLook["pieces"] = [
      { category: "top", name: cold ? warm : hot ? light : top },
      { category: "bottom", name: bottom },
      { category: "shoes", name: wet ? (key === "track" || key === "trail" ? "防水防滑运动鞋" : "防水短靴") : shoes },
    ];
    if (wet || cold || (!hot && windy)) pieces.push({ category: "outerwear", name: wet ? (hot ? "轻薄防雨外套" : "防风防雨外套") : windy ? "防风外套" : coat });
    if (wet) pieces.push({ category: "accessory", name: "折叠雨伞" });
    const context = weather
      ? [city, `${Math.round(weather.temperature)}°C · ${weatherLabel(weather.code)}`, cold ? "保暖叠穿" : hot ? "轻薄搭配" : "常温搭配", wet ? "随身带伞" : ""].filter(Boolean).join(" · ")
      : "按所选场合搭配";
    return { name, pieces, context };
  });
}
