"""Optional, location-free weather snapshot used only by wardrobe rules."""

from datetime import date, datetime, timedelta, timezone

from pydantic import BaseModel, ConfigDict, Field


class OutfitWeather(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)

    temperature: float = Field(ge=-100, le=80)
    feels_like: float | None = Field(default=None, ge=-120, le=100)
    code: int = Field(ge=-1, le=99)
    rain: float | None = Field(default=None, ge=0, le=1000)
    wind: float | None = Field(default=None, ge=0, le=500)
    observed_at: int = Field(ge=0, le=4102444800)
    utc_offset_minutes: int = Field(ge=-720, le=840)

    def applies_to(self, worn_on: date, now: datetime) -> bool:
        local_zone = timezone(timedelta(minutes=self.utc_offset_minutes))
        age = now.timestamp() - self.observed_at
        # The hourly fallback can return the nearest forecast point, slightly in the future.
        return -1800 <= age <= 5400 and worn_on == now.astimezone(local_zone).date()

    @property
    def degrees(self) -> float:
        return self.temperature if self.feels_like is None else self.feels_like

    @property
    def wet(self) -> bool:
        return (self.rain or 0) > 0 or self.code in {
            51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99
        }

    @property
    def layer(self) -> bool | None:
        if self.degrees >= 25:
            return False
        if self.degrees < 16 or self.wet or (self.wind or 0) >= 25:
            return True
        return None

    def garment_score(self, name: str) -> float:
        score = 0.0
        if self.degrees < 16 or self.degrees >= 25:
            warm = any(word in name for word in ("羽绒", "毛衣", "加绒", "保暖", "羊毛"))
            light = any(word in name for word in ("短袖", "背心", "短裤", "轻薄"))
            score += (int(warm) - int(light)) * (1 if self.degrees < 16 else -1)
        if self.wet and any(word in name for word in ("雨衣", "雨靴", "防水")):
            score += 1
        if (self.wind or 0) >= 25 and "防风" in name:
            score += 1
        return score

    def summary(self, has_layer: bool) -> str:
        parts = [f"气温 {self.temperature:g}°C"]
        if self.feels_like is not None and self.feels_like != self.temperature:
            parts.append(f"体感 {self.feels_like:g}°C")
        if self.wet:
            parts.append("有降水，优先考虑衣柜中标有防水的单品")
        if (self.wind or 0) >= 25:
            parts.append("风较大，出门留意防风")
        if self.layer is True:
            parts.append("已搭配外套" if has_layer else "建议加一层，当前衣柜缺少外套")
        elif self.layer is False:
            parts.append("优先轻装，省去外套")
        else:
            parts.append("温度适中，外套按原有搭配选择")
        return " · ".join(parts)
