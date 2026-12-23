"use client";

/**
 * 历史页的"日历 + 统计"。
 *
 * 口径：日历与统计都只基于**已加载**的记录（列表分页 20 条 + "加载更多"）。
 * 所以卡片上始终写明"已加载 N 条"，不把局部数据说成全量。
 * 刻意不统计任何"接受率 / 采纳率"之类的指标 —— 那类数字会反过来影响用户怎么想。
 */

import { useState } from "react";

import { BarList, ChipRow, EmptyHint, SectionCard, StatTile, type BarRow, type Chip } from "@/components/ui/blocks";
import { OUTFIT_OCCASIONS, occasionLabel, type OutfitSummary } from "@/lib/api";

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"] as const;

function shiftMonth(month: string, delta: number): string {
  const [year, mon] = month.split("-").map(Number);
  const date = new Date(year, mon - 1 + delta, 1);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}`;
}

export function OutfitInsights({
  outfits,
  total,
  today,
  selectedId,
  onSelect,
}: {
  outfits: OutfitSummary[];
  total: number;
  /** 本地"今天"（`YYYY-MM-DD`）。水合前是空串，此时只渲染占位。 */
  today: string;
  selectedId: number | null;
  onSelect: (id: number) => void;
}) {
  const [month, setMonth] = useState("");
  const currentMonth = today ? today.slice(0, 7) : "";
  const activeMonth = month || currentMonth;

  if (!activeMonth) {
    return (
      <div className="wm-history-insights">
        <SectionCard kicker="CALENDAR" title="穿搭日历">
          <p className="wm-section-note">正在读取日期…</p>
        </SectionCard>
      </div>
    );
  }

  const [year, mon] = activeMonth.split("-").map(Number);
  // 周一为一周的第一天：`getDay()` 里周日是 0，先挪成 6。
  const firstWeekday = (new Date(year, mon - 1, 1).getDay() + 6) % 7;
  const dayCount = new Date(year, mon, 0).getDate();

  const byDate = new Map<string, OutfitSummary>();
  for (const entry of outfits) {
    if (entry.worn_on.startsWith(activeMonth) && !byDate.has(entry.worn_on)) {
      byDate.set(entry.worn_on, entry);
    }
  }
  const monthRecords = byDate.size;

  const occasionCounts = new Map<string, number>();
  const itemCounts = new Map<string, number>();
  for (const entry of outfits) {
    occasionCounts.set(entry.occasion, (occasionCounts.get(entry.occasion) ?? 0) + 1);
    for (const name of entry.preview) {
      itemCounts.set(name, (itemCounts.get(name) ?? 0) + 1);
    }
  }
  const occasionRows: BarRow[] = OUTFIT_OCCASIONS.filter(
    (entry) => (occasionCounts.get(entry.value) ?? 0) > 0,
  )
    .map((entry) => ({
      key: entry.value,
      label: entry.label,
      value: occasionCounts.get(entry.value) ?? 0,
      max: outfits.length,
    }))
    .sort((a, b) => b.value - a.value);
  const topItems: Chip[] = [...itemCounts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 6)
    .map(([label, count]) => ({ key: label, label, count }));

  return (
    <div className="wm-history-insights">
      <SectionCard
        kicker="CALENDAR"
        title="穿搭日历"
        action={
          <div className="wm-calendar-nav">
            <button type="button" onClick={() => setMonth(shiftMonth(activeMonth, -1))} aria-label="上个月">
              ‹ 上个月
            </button>
            <span>{activeMonth}</span>
            <button
              type="button"
              onClick={() => setMonth(shiftMonth(activeMonth, 1))}
              disabled={activeMonth >= currentMonth}
              aria-label="下个月"
            >
              下个月 ›
            </button>
          </div>
        }
      >
        <div className="wm-calendar-head" aria-hidden="true">
          {WEEKDAYS.map((day) => (
            <span key={day}>{day}</span>
          ))}
        </div>
        <div className="wm-calendar" role="group" aria-label={`${activeMonth} 的穿搭记录`}>
          {Array.from({ length: firstWeekday }, (_, index) => (
            <span key={`pad-${index}`} className="wm-calendar-day" data-empty="true" aria-hidden="true" />
          ))}
          {Array.from({ length: dayCount }, (_, index) => {
            const day = index + 1;
            const date = `${activeMonth}-${String(day).padStart(2, "0")}`;
            const entry = byDate.get(date);
            const isToday = date === today;
            if (!entry) {
              return (
                <span
                  key={date}
                  className="wm-calendar-day"
                  data-empty="true"
                  data-today={isToday ? "true" : undefined}
                >
                  {day}
                </span>
              );
            }
            return (
              <button
                key={date}
                type="button"
                className="wm-calendar-day"
                data-has="true"
                data-today={isToday ? "true" : undefined}
                aria-current={entry.id === selectedId ? "true" : undefined}
                onClick={() => onSelect(entry.id)}
                title={`${date} · ${occasionLabel(entry.occasion)}`}
                aria-label={`${date}，${occasionLabel(entry.occasion)}，共 ${entry.item_count} 件`}
              >
                {day}
              </button>
            );
          })}
        </div>
        <p className="wm-section-note mt-3">
          本月 {monthRecords} 天有记录。点高亮的日子可以查看当天那套；只统计已加载的 {outfits.length} 条。
        </p>
      </SectionCard>

      <SectionCard kicker="STATS" title="记录统计">
        {outfits.length === 0 ? (
          <EmptyHint title="还没有记录">记下第一套穿搭后，这里会出现场合分布与常穿单品。</EmptyHint>
        ) : (
          <>
            <div className="wm-stat-grid">
              <StatTile label="记录总数" value={total} />
              <StatTile label="本月" value={monthRecords} hint="已加载记录里" />
              <StatTile label="已加载" value={outfits.length} hint={total > outfits.length ? "还有更多" : undefined} />
            </div>
            {occasionRows.length > 0 ? (
              <>
                <p className="wm-section-note mt-4">场合分布</p>
                <BarList rows={occasionRows} />
              </>
            ) : null}
            {topItems.length > 0 ? (
              <>
                <p className="wm-section-note mt-4">最常出现的单品</p>
                <ChipRow items={topItems} />
              </>
            ) : null}
          </>
        )}
      </SectionCard>
    </div>
  );
}
