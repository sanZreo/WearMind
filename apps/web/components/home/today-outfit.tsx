"use client";

/**
 * 首页「今日推荐」卡片：用现有规则推荐接口 + 当前天气，给已登录用户一套今日搭配。
 *
 * 刻意只用规则版（`use_model: false`）：首页是自动发起的请求，不该在用户没有
 * 明确同意时把衣物信息发给在线模型；需要模型增强请到顾问页显式勾选。
 * 天气只在"今天的、足够新鲜"时随请求发送；过期时服务端会忽略它，这里也不发。
 */

import Link from "next/link";
import { useEffect, useState } from "react";

import { EmptyHint, SectionCard } from "@/components/ui/blocks";
import { useWeather } from "@/components/weather/weather-provider";
import { categoryLabel, request, type Recommendation } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { weatherLabel } from "@/lib/weather";

/** 与后端 `recommendation_workflow.MAX_VARIANT` 保持一致。 */
const MAX_VARIANT = 20;

function isFreshWeather(time: number) {
  const now = Date.now();
  return now - time <= 90 * 60_000 && time - now <= 30 * 60_000;
}

function weatherPayload(weather: NonNullable<ReturnType<typeof useWeather>["weather"]>) {
  return {
    temperature: weather.temperature,
    feels_like: weather.feelsLike,
    code: weather.code,
    wind: weather.wind,
    rain: weather.rain,
    observed_at: Math.floor(weather.time / 1000),
    utc_offset_minutes: -new Date().getTimezoneOffset(),
  };
}

type Settled =
  | { key: string; kind: "error" }
  | { key: string; kind: "ready"; result: Recommendation };

export function TodayOutfitCard() {
  const { status } = useAuth();
  const { place, weather } = useWeather();
  const [variant, setVariant] = useState(0);
  const [reload, setReload] = useState(0);
  const [settled, setSettled] = useState<Settled | null>(null);

  const freshWeather = weather && isFreshWeather(weather.time) ? weather : null;
  // 用请求标识判断"当前展示的是不是这次请求的结果"：依赖一变就自动回到加载态，
  // 不需要在 effect 里同步 setState（React 19 的 lint 规则会报错）。
  const requestKey = `${variant}:${reload}:${freshWeather?.time ?? 0}`;
  const current = settled !== null && settled.key === requestKey ? settled : null;

  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    const controller = new AbortController();
    const key = `${variant}:${reload}:${freshWeather?.time ?? 0}`;
    request<Recommendation>("/recommendations", {
      method: "POST",
      body: JSON.stringify({
        occasion: "casual",
        variant,
        use_model: false,
        ...(freshWeather ? { weather: weatherPayload(freshWeather) } : {}),
      }),
      signal: controller.signal,
    })
      .then((result) => {
        if (!controller.signal.aborted) {
          setSettled({ key, kind: "ready", result });
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setSettled({ key, kind: "error" });
        }
      });
    return () => controller.abort();
  }, [status, variant, reload, freshWeather]);

  if (status !== "authenticated") {
    return null;
  }

  const candidate =
    current?.kind === "ready" && current.result.status === "ok"
      ? current.result.candidates[0] ?? null
      : null;
  const weatherLine =
    current?.kind === "ready" && current.result.weather.available && freshWeather
      ? [place?.name, `${Math.round(freshWeather.temperature)}°C ${weatherLabel(freshWeather.code)}`]
          .filter(Boolean)
          .join(" · ")
      : null;

  const action = (
    <div className="flex items-center gap-3 text-[12px]">
      <button
        type="button"
        onClick={() => setVariant((value) => (value >= MAX_VARIANT ? 0 : value + 1))}
        disabled={current === null}
        className="underline underline-offset-2 disabled:opacity-50"
      >
        换一套
      </button>
      <Link href="/advisor" className="underline underline-offset-2">
        去调整
      </Link>
    </div>
  );

  return (
    <SectionCard kicker="TODAY'S OUTFIT" title="今日推荐" action={action}>
      {current === null ? (
        <p className="wm-section-note">正在为今天挑选搭配…</p>
      ) : null}

      {current?.kind === "error" ? (
        <EmptyHint title="今日推荐暂时读不出来">
          <button
            type="button"
            className="underline underline-offset-2"
            onClick={() => setReload((count) => count + 1)}
          >
            重试
          </button>
        </EmptyHint>
      ) : null}

      {current?.kind === "ready" ? (
        current.result.status !== "ok" || !candidate ? (
          <EmptyHint
            title={
              current.result.status === "empty_wardrobe"
                ? "衣柜里还没有衣物，先录入几件再来看看"
                : "衣柜里的衣物暂时凑不出一套搭配"
            }
          >
            <Link href="/wardrobe" className="underline underline-offset-2">
              去整理衣柜
            </Link>
          </EmptyHint>
        ) : (
          <>
            {weatherLine ? <p className="wm-section-note">{weatherLine} · 已参考天气</p> : null}
            <ul className="mt-3 space-y-1.5 text-[13px]">
              {candidate.items.map((item) => (
                <li key={item.item_id} className="flex items-baseline justify-between gap-2">
                  <span className="truncate">{item.name}</span>
                  <span className="shrink-0 text-[11px] text-stone-400">
                    {categoryLabel(item.category)}
                    {item.color ? ` · ${item.color}` : ""}
                  </span>
                </li>
              ))}
            </ul>
            {candidate.reasons.length > 0 ? (
              <p className="mt-3 text-[12px] leading-5 text-stone-500 dark:text-stone-400">
                {candidate.reasons.slice(0, 2).join("；")}
              </p>
            ) : null}
          </>
        )
      ) : null}
    </SectionCard>
  );
}
