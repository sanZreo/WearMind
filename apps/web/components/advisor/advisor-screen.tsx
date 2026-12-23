"use client";

/**
 * 穿搭顾问页（Phase 8）。
 *
 * 页面首先是**诚实的**，其次才是好看的：
 *
 * - 结果卡片必须显示来源（规则 / 模型）与降级原因，不允许把规则结果说成"AI 生成"；
 * - 当日推荐可参考所选地点的天气；展示生成时的快照；
 * - 空衣柜、缺类别时给下一步动作（去衣柜添加），不给一套不存在的搭配；
 * - 生成推荐**不写历史**；保存必须由用户点一次"保存为穿搭记录"。
 *
 * 并发：连续点击"生成 / 换一批"时，旧请求会被 abort，且带序号比对 ——
 * 慢的那个响应回来后不会覆盖新的结果。
 */

import { WeatherCard } from "@/components/weather/weather-card";
import { useWeather } from "@/components/weather/weather-provider";
import { weatherLabel } from "@/lib/weather";
import { openLooks, type OpenLook } from "@/lib/open-outfits";
import { GarmentIcon } from "@/components/garment-icon";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { ExecutionTrace } from "@/components/advisor/execution-trace";
import { FeedbackBar } from "@/components/advisor/feedback-bar";
import { ItemImage } from "@/components/wardrobe/item-image";
import { ShoppingExplorer } from "@/components/shopping/shopping-explorer";
import {
  ApiError,
  NetworkError,
  OUTFIT_OCCASIONS,
  billingNote,
  categoryLabel,
  fallbackLabel,
  occasionLabel,
  request,
  type Feedback,
  type ModelsOverview,
  type Outfit,
  type OutfitOccasion,
  type Recommendation,
  type RecommendationCandidate,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { todayLocal, useToday } from "@/lib/today";

const MAX_VARIANT = 20;

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

type Notice = { tone: "error" | "info"; text: string; retry?: boolean };
type OpenModelResult = {
  look: Omit<OpenLook, "context"> & { reason: string };
  provider: string;
  model: string;
  weather_used: boolean;
};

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

function isFreshWeather(time: number) {
  const now = Date.now();
  return now - time <= 90 * 60_000 && time - now <= 30 * 60_000;
}

function ModeLinks({ free }: { free: boolean }) {
  return <nav className="wm-mode-links" aria-label="搭配范围">
    <Link href="/advisor/free" aria-current={free ? "page" : undefined}>全服装搭配</Link>
    <Link href="/advisor" aria-current={free ? undefined : "page"}>按我的衣柜搭配</Link>
  </nav>;
}

export function AdvisorScreen({ mode = "wardrobe" }: { mode?: "wardrobe" | "free" }) {
  const free = mode === "free";
  const [openResult, setOpenResult] = useState<{
    looks: OpenLook[]; date: string; occasion: OutfitOccasion;
    model?: { label: string; owner: string; weather: string | null };
  } | null>(null);
  const [openIndex, setOpenIndex] = useState(0);
  const { status, me, connectionError, retry, refresh } = useAuth();
  const owner = me?.public_id;
  const [modelList, setModelList] = useState<{ owner: string; data: ModelsOverview | null }>();
  const [modelLoadAttempt, setModelLoadAttempt] = useState(0);
  const [modelChoice, setModelChoice] = useState({ owner: "", id: "" });
  const configId = modelChoice.owner === owner ? modelChoice.id : "";
  const [style, setStyle] = useState("");
  const [usePreferences, setUsePreferences] = useState(true);

  useEffect(() => {
    if (!free || status !== "authenticated" || !owner) return;
    const abort = new AbortController();
    request<ModelsOverview>("/models", { signal: abort.signal }).then(
      data => { if (!abort.signal.aborted) setModelList({ owner, data }); },
      () => { if (!abort.signal.aborted) setModelList({ owner, data: null }); },
    );
    return () => abort.abort();
  }, [free, status, owner, modelLoadAttempt]);

  const models = modelList?.owner === owner ? modelList?.data : undefined;
  const availableModels = models?.personal_keys_enabled ? models.configs.filter(config =>
    config.enabled && config.key_configured && models.providers.some(provider =>
      provider.id === config.provider_id && provider.models.some(model => model.model_key === config.model_key)
    )
  ) : [];
  const activeOpenResult = openResult?.model && openResult.model.owner !== owner ? null : openResult;

  const today = useToday();
  const { place, weather, pending: weatherPending, error: weatherError } = useWeather();
  const [resultCity, setResultCity] = useState("");
  const locationPanel = useRef<HTMLDetailsElement>(null);
  const [wornOn, setWornOn] = useState("");
  const [occasion, setOccasion] = useState<OutfitOccasion>("casual");
  const [note, setNote] = useState("");
  const [useModel, setUseModel] = useState(false);

  const [variant, setVariant] = useState(0);
  const [result, setResult] = useState<Recommendation | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [shoppingOpen, setShoppingOpen] = useState(true);
  const [busy, setBusy] = useState<null | "generate" | "save">(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [savedId, setSavedId] = useState<number | null>(null);
  const [savedInspiration, setSavedInspiration] = useState<number | null>(null);

  async function generateOpen() {
    const date = wornOn || todayLocal();
    const freshWeather = date === todayLocal() && weather && isFreshWeather(weather.time) ? weather : null;
    setNotice(null);
    setOpenIndex(0);
    setSavedInspiration(null);
    if (!configId) {
      setOpenResult({ looks: openLooks(occasion, freshWeather, place?.name ?? ""), date, occasion });
      return;
    }
    if (!owner || busy) return;
    setOpenResult(null);
    setBusy("generate");
    try {
      const result = await request<OpenModelResult>("/recommendations/free", {
        method: "POST",
        body: JSON.stringify({
          config_id: Number(configId), worn_on: date, occasion, style, use_preferences: usePreferences,
          weather: freshWeather ? weatherPayload(freshWeather) : null,
        }),
      });
      const weatherText = result.weather_used && freshWeather
        ? [place?.name, `${Math.round(freshWeather.temperature)}°C`, weatherLabel(freshWeather.code)].filter(Boolean).join(" · ")
        : null;
      setOpenResult({
        looks: [{ ...result.look, context: result.look.reason }], date, occasion,
        model: { label: `${result.provider} / ${result.model}`, owner, weather: weatherText },
      });
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "";
      if (error instanceof ApiError && error.isUnauthorized) {
        void refresh().catch(() => undefined);
      }
      const message = error instanceof ApiError && error.isUnauthorized ? "登录已失效，请重新登录"
        : error instanceof ApiError && error.status === 429 ? "请求太频繁，请稍后再试"
        : code === "open_outfit_auth_failed" ? "个人模型认证失败，请到设置检查 API Key"
        : code === "open_outfit_timeout" ? "个人模型响应超时，请稍后再试"
        : code === "open_outfit_invalid_output" || code === "open_outfit_truncated" || code === "open_outfit_empty_output" ? "模型未返回完整的搭配，请重试或更换模型"
        : error instanceof ApiError ? error.message : "连接失败，请稍后再试";
      setNotice({ tone: "error", text: message, retry: !(error instanceof ApiError && error.isUnauthorized) });
    } finally {
      setBusy(null);
    }
  }
  async function saveInspiration() {
    if (!activeOpenResult || busy || status !== "authenticated") return;
    const look = activeOpenResult.looks[openIndex];
    setBusy("save");
    setNotice(null);
    try {
      const outfit = await request<Outfit>("/outfits/inspiration", {
        method: "POST",
        body: JSON.stringify({
          worn_on: activeOpenResult.date,
          occasion: activeOpenResult.occasion,
          note: look.context.slice(0, 200),
          items: look.pieces.map(piece => ({ name: piece.name, category: piece.category })),
        }),
      });
      setSavedInspiration(outfit.id);
      setNotice({ tone: "info", text: "已保存到穿搭历史。" });
    } catch (error) {
      reportError(error, "outfit");
    } finally {
      setBusy(null);
    }
  }
  /**
   * 反馈按 `凭据:候选` 存。用这个键而不是"当前候选"，换一次推荐、换一套候选、
   * 换一个账号，键都不一样 —— 旧状态不可能被串到新的显示上。
   */
  const [feedbackByKey, setFeedbackByKey] = useState<Record<string, Feedback | null>>({});

  /** 请求序号 + 上一次的 controller：用来丢弃"晚到的旧响应"。 */
  const inflight = useRef<{ seq: number; controller: AbortController | null }>({
    seq: 0,
    controller: null,
  });

  function reportError(error: unknown, context: "recommendation" | "outfit" | "feedback" = "recommendation") {
      if (error instanceof ApiError) {
        if (error.isUnauthorized) {
          setNotice({ tone: "error", text: "登录已失效，请重新登录后再试" });
          void refresh().catch(() => undefined);
          return;
        }
        if (error.status === 429) {
          setNotice({ tone: "error", text: "生成太频繁了，请等一分钟再试", retry: true });
          return;
        }
        if (error.status === 409) {
          // 同一账号又发起了一次生成，这一次被取代 —— 不是错误操作，直接重试即可
          setNotice({
            tone: "error",
            text: "这次生成已被更新的一次请求取代，请以最新结果为准",
            retry: true,
          });
          return;
        }
        if (error.status === 504) {
          setNotice({ tone: "error", text: "生成耗时超过上限，已中止；请重试", retry: true });
          return;
        }
        setNotice({ tone: "error", text: error.userMessageFor(context), retry: true });
        return;
      }
      if (error instanceof NetworkError) {
        setNotice({
          tone: "error",
          text: "无法连接后端服务，请确认本地 API 已启动",
          retry: true,
        });
        return;
      }
      setNotice({ tone: "error", text: "生成未完成，请稍后重试", retry: true });
  }

  async function generate(nextVariant: number) {
      if (busy !== null) {
        return;
      }
      const seq = inflight.current.seq + 1;
      inflight.current.seq = seq;
      inflight.current.controller?.abort();
      const controller = new AbortController();
      inflight.current.controller = controller;

      setBusy("generate");
      setNotice(null);
      setSavedId(null);

      try {
        const data = await request<Recommendation>("/recommendations", {
          method: "POST",
          signal: controller.signal,
          body: JSON.stringify({
            worn_on: wornOn || today || undefined,
            occasion,
            note: note.trim() || undefined,
            use_model: useModel,
            variant: nextVariant,
            weather: weather && (wornOn || today) === today ? weatherPayload(weather) : undefined,
          }),
        });
        if (inflight.current.seq !== seq) {
          return;
        }
        setResult(data);
        setResultCity(data.weather.available ? place?.name ?? "" : "");
        setVariant(nextVariant);
        setSelectedId(data.candidates[0]?.candidate_id ?? null);
        // 新的一次推荐对应新的凭据，旧的反馈状态全部作废
        setFeedbackByKey({});
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
          return;
        }
        if (inflight.current.seq !== seq) {
          return;
        }
        // 生成失败就把旧结果撤掉：一份"和当前选择无关"的候选留在屏幕上，
        // 比空着更容易被误当成这一次的结果（也能避免误点保存）。
        setResult(null);
        setSelectedId(null);
        reportError(error);
      } finally {
        if (inflight.current.seq === seq) {
          setBusy(null);
        }
      }
  }

  const selected: RecommendationCandidate | null =
    result?.candidates.find((candidate) => candidate.candidate_id === selectedId) ?? null;

  // 键里带上账号：换账号后旧键自然不再被读到，不需要在 effect 里"清空状态"。
  const feedbackKey =
    result?.recommendation_id != null && selected !== null
      ? `${me?.public_id ?? "anonymous"}:${result.recommendation_id}:${selected.candidate_id}`
      : null;

  async function save() {
    if (busy !== null || result === null || selected === null) {
      return;
    }
    setBusy("save");
    setNotice(null);
    try {
      const outfit = await request<Outfit>("/outfits", {
        method: "POST",
        body: JSON.stringify({
          worn_on: result.worn_on,
          occasion: result.occasion,
          note: result.note ?? undefined,
          item_ids: selected.items.map((item) => item.item_id),
        }),
      });
      setSavedId(outfit.id);
      setNotice({ tone: "info", text: "已保存到穿搭历史。" });
    } catch (error) {
      reportError(error, "outfit");
    } finally {
      setBusy(null);
    }
  }

  if (!free && status === "loading") {
    return (
      <div className="mx-auto w-full max-w-5xl px-5 pt-14 text-[13px] text-stone-500">
        正在确认登录状态…
      </div>
    );
  }

  if (!free && status === "unreachable") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">无法连接后端</h1>
        <ModeLinks free={false} />
        <p
          role="status"
          className="mt-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[13px] leading-6 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
        >
          {connectionError ?? "无法连接后端服务"}
        </p>
        <button type="button" onClick={() => void retry()} className={`mt-5 ${BUTTON_PRIMARY}`}>
          重试连接
        </button>
      </div>
    );
  }

  if (!free && status === "anonymous") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">需要先登录</h1>
        <ModeLinks free={false} />
        <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          登录后可使用自己的衣物生成搭配。也可以直接试试全服装搭配。
        </p>
        <Link href="/login?next=advisor" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
          去登录 / 注册
        </Link>
      </div>
    );
  }

  const disabled = busy !== null;
  const sourceLabel =
    result?.source === "model"
      ? "模型排序与解释"
      : result?.execution.outcome === "completed_degraded"
        ? "规则生成（已降级）"
        : "规则生成";

  return (
    <div className="wm-page wm-page-advisor mx-auto w-full px-5 pb-16">
      <div className="wm-advisor-spread">
        <div className="wm-advisor-still" aria-hidden="true" />
        <div className="wm-advisor-controls">
        <h1>穿搭顾问</h1>
        <ModeLinks free={free} />
        <p className="wm-mode-help">{free ? "用示例找灵感，或选用个人 AI 模型自由搭配。" : "只挑你衣柜里的衣物，可保存到穿搭历史。"}</p>
        <details className="wm-location-fold" ref={locationPanel}>
          <summary>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><path d="M19 10c0 5-7 11-7 11S5 15 5 10a7 7 0 1 1 14 0Z"/><circle cx="12" cy="10" r="2.4"/></svg>
            <span><strong>{weather ? `${Math.round(weather.temperature)}° · ${weatherLabel(weather.code)}` : "选择城市"}</strong>
            <small>{weatherPending ? "正在获取天气…" : weatherError ?? place?.name ?? "让搭配参考当地天气"}</small></span>
            <b aria-hidden="true">⌄</b>
          </summary>
          <WeatherCard compact onChoose={() => {
            if (locationPanel.current) {
              locationPanel.current.open = false;
              locationPanel.current.querySelector("summary")?.focus();
            }
          }} />
        </details>

      {notice ? (
        <div
          className={[
            "mt-4 flex flex-wrap items-center justify-between gap-2 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300",
          ].join(" ")}
        >
          <p role="status">{notice.text}</p>
          {notice.retry ? (
            <button
              type="button"
              disabled={disabled || weatherPending}
              onClick={() => free ? void generateOpen() : void generate(variant)}
              className="shrink-0 rounded-md border border-current px-2 py-0.5 text-[11px] disabled:opacity-50"
            >
              重试
            </button>
          ) : null}
        </div>
      ) : null}

      {/* 表单 */}
      <form
        aria-label="生成推荐"
        onSubmit={(event) => {
          event.preventDefault();
          if (free) void generateOpen();
          else void generate(0);
        }}
        className="wm-outfit-form"
      >
          <label className="wm-outfit-date">
            <span>穿搭日期</span>
            <input
              type="date"
              value={wornOn || today}
              max={today || undefined}
              min="2000-01-01"
              onChange={(event) => setWornOn(event.target.value)}
              className={FIELD}
              aria-label="日期"
            />
          </label>
          <fieldset className="wm-occasion">
            <legend>出行场合</legend>
            <div className="wm-occasion-list">
              {OUTFIT_OCCASIONS.map((entry) => (
                <label key={entry.value}>
                  <input type="radio" name="occasion" value={entry.value} checked={occasion === entry.value}
                    onChange={() => setOccasion(entry.value)} />
                  <span>{entry.label.split(" / ")[0]}</span>
                </label>
              ))}
            </div>
          </fieldset>

        {free && <div className="wm-free-options">
          <label>
            <span>搭配方式</span>
            <select className={FIELD} value={configId} disabled={disabled}
              onChange={event => {
                setModelChoice({ owner: owner ?? "", id: event.target.value });
                setOpenResult(null);
                setNotice(null);
              }}>
              <option value="">示例搭配</option>
              {availableModels.map(model => <option key={model.id} value={model.id}>
                AI · {model.display_name}（{model.model_display_name}）
              </option>)}
            </select>
          </label>
          {status === "anonymous" && <Link href="/login?next=advisor-free">登录后可使用个人 AI 模型</Link>}
          {owner && models === null && <div role="status">
            暂时无法加载个人模型。
            <button type="button" className="underline" onClick={() => {
              setModelList(undefined);
              setModelLoadAttempt(attempt => attempt + 1);
            }}>重新加载</button>
          </div>}
          {owner && models === undefined && <p role="status">正在加载个人模型…</p>}
          {owner && models && !availableModels.length && <Link href="/settings">前往设置添加或启用个人模型</Link>}
          {configId && <>
            <label>
              <span>这次想穿什么风格？</span>
              <input className={FIELD} value={style} onChange={event => setStyle(event.target.value)} maxLength={120}
                placeholder="例如：复古学院风，避免高跟鞋" />
            </label>
            <label className="wm-free-preference">
              <input type="checkbox" checked={usePreferences} onChange={event => setUsePreferences(event.target.checked)} />
              使用设置中的风格和避免事项
            </label>
            <p>生成时会将场合、风格和当前天气数值发送给所选模型。勾选后也会发送已保存的偏好标签。费用使用你的 API Key 额度。</p>
          </>}
        </div>}

        {!free && <details className="wm-advisor-options">
        <summary>备注与在线增强{useModel ? " · 已启用" : note.trim() ? " · 已填写" : ""}</summary>
        <label className="mt-2.5 block">
          <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">
            说明（可选）
          </span>
          <textarea
            value={note}
            onChange={(event) => setNote(event.target.value)}
            maxLength={200}
            rows={2}
            placeholder="例如：下午要见客户"
            className={FIELD}
            aria-label="说明"
          />
        </label>

        <div className="mt-3 rounded-lg border border-dashed border-stone-200 p-3 dark:border-stone-700">
          <label className="flex items-start gap-2 text-[12px] leading-6 text-stone-600 dark:text-stone-300">
            <input
              type="checkbox"
              checked={useModel}
              onChange={(event) => setUseModel(event.target.checked)}
              className="mt-1 h-3.5 w-3.5 accent-stone-900 dark:accent-stone-100"
              aria-label="使用在线模型增强"
            />
            <span>
              使用在线模型增强排序与解释（默认关闭）
              <span className="mt-1 block text-[11px] leading-5 text-stone-500 dark:text-stone-400">
                勾选后会把这一次的候选（衣物名称、类别、颜色）、你设置的偏好标签、场合、日期与说明
                发送给已配置的在线模型。不会发送衣物图片，也不会发送穿搭历史。模型不可用时自动回到规则结果。
                使用个人 Key 时，费用由该 Key 所属账号承担。
              </span>
            </span>
          </label>
        </div>
        </details>}

        <div className="mt-4 flex flex-wrap items-center gap-2">
          <button type="submit" disabled={disabled || weatherPending} className={BUTTON_PRIMARY}>
            {busy === "generate" ? "生成中…" : "生成推荐"}
            <span aria-hidden="true">↗</span>
          </button>
          {free && activeOpenResult && activeOpenResult.looks.length > 1 && <button type="button" className={BUTTON_GHOST} disabled={disabled}
            onClick={() => {
              setOpenIndex(index => (index + 1) % activeOpenResult.looks.length);
              setSavedInspiration(null);
            }}>换一套</button>}
          {!free && result ? (
            <button
              type="button"
              disabled={disabled || variant >= MAX_VARIANT}
              onClick={() => void generate(variant + 1)}
              className={BUTTON_GHOST}
            >
              换一批
            </button>
          ) : null}
          {wornOn && wornOn !== today && weather && <span className="text-xs">当前天气只参与今天的搭配。</span>}
          {!weatherPending && place && !weather && <span className="text-xs" role="status">天气暂不可用，本次搭配将不参考天气。可展开位置重试。</span>}
          {weatherPending && <span className="text-xs" role="status">天气正在更新，完成后生成可参考最新天气。</span>}
          {weather && (wornOn || today) === today && (weather.fetchedAt - weather.time > 90 * 60_000 || weather.time - weather.fetchedAt > 30 * 60_000) && <span className="text-xs" role="status">天气数据较旧，请刷新天气后生成。</span>}
          {busy === "generate" ? (
            <span role="status" className="basis-full text-[11px] text-stone-500">
              {free ? "个人模型正在搭配…" : "正在从衣柜挑选搭配…"}
            </span>
          ) : null}
        </div>
      </form>
        </div>
      </div>

      {/* 结果 */}
      {free && activeOpenResult && (
        <section aria-label="全服装搭配结果" className="wm-open-result" aria-live="polite">
          <p>{activeOpenResult.date} · {occasionLabel(activeOpenResult.occasion)} · {activeOpenResult.model ? "AI 搭配" : `示例搭配 ${openIndex + 1} / ${activeOpenResult.looks.length}`}</p>
          <h2>{activeOpenResult.looks[openIndex].name}</h2>
          {activeOpenResult.model && <p>{activeOpenResult.model.label} · {activeOpenResult.model.weather ?? "本次未使用天气"}</p>}
          <p>{activeOpenResult.looks[openIndex].context}</p>
          <ul>{activeOpenResult.looks[openIndex].pieces.map((piece, index) => (
            <li key={index}><GarmentIcon category={piece.category} /><span><small>{categoryLabel(piece.category)}</small>{piece.name}</span></li>
          ))}</ul>
          {status === "authenticated" ? <div className="mt-5 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <button type="button" className={BUTTON_PRIMARY} disabled={disabled || savedInspiration !== null}
                onClick={() => void saveInspiration()}>
                {busy === "save" ? "保存中…" : savedInspiration ? "已保存" : "保存灵感到穿搭历史"}
              </button>
              {savedInspiration && <Link href="/history" className="underline">查看穿搭历史</Link>}
              <button type="button" aria-expanded={shoppingOpen} className={BUTTON_GHOST}
                onClick={() => setShoppingOpen(open => !open)}>
                {shoppingOpen ? "收起好物推荐" : "去购物平台找同款"}
              </button>
              <Link href="/shopping" className="text-[12px] underline">去好物页浏览全部</Link>
            </div>
            {shoppingOpen ? <div className="rounded-xl border border-stone-200 bg-white p-3 text-left dark:border-stone-800 dark:bg-stone-900/60">
              <ShoppingExplorer
                items={activeOpenResult.looks[openIndex].pieces.map(piece => ({
                  name: piece.name,
                  category: piece.category,
                  color: null,
                }))}
                compact
              />
            </div> : null}
          </div> : <p className="mt-4">
            <Link href="/login?next=advisor-free" className="underline">登录后保存搭配灵感并查看购物平台同款好物</Link>
          </p>}
        </section>
      )}
      {!free && result ? (
        <section aria-label="推荐结果" className="mt-5 space-y-3">
          <h2 className="wm-result-heading">搭配提案</h2>
          {result.weather.available && <p className="wm-weather-decision">{resultCity && <strong>{resultCity}　</strong>}{result.weather.note}</p>}
          <div className="flex flex-wrap items-center gap-2 text-[12px]">
            <span
              className={[
                "rounded-full px-2 py-0.5",
                result.source === "model"
                  ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-500/10 dark:text-indigo-300"
                  : "bg-stone-100 text-stone-700 dark:bg-stone-800 dark:text-stone-300",
              ].join(" ")}
            >
              {sourceLabel}
            </span>
            <span className="text-stone-500 dark:text-stone-400">
              {result.worn_on} · {occasionLabel(result.occasion)}
            </span>
            {result.model ? (
              <>
                <span className="text-stone-400">
                  {result.model.provider_label ?? result.model.provider} / {result.model.model}
                  {result.model.latency_ms !== null ? ` · ${result.model.latency_ms}ms` : ""}
                  {result.model.prompt_tokens !== null ||
                  result.model.completion_tokens !== null
                    ? ` · 用量 输入 ${result.model.prompt_tokens ?? "—"} / 输出 ${
                        result.model.completion_tokens ?? "—"
                      } token`
                    : ""}
                </span>
                {billingNote(result.model.billing) ? (
                  <span className="text-stone-400">· {billingNote(result.model.billing)}</span>
                ) : null}
              </>
            ) : null}
          </div>

          {result.fallback_reason ? (
            <p
              role="status"
              className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[12px] leading-6 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
            >
              {fallbackLabel(result.fallback_reason)}
            </p>
          ) : null}

          {/* 参与范围必须明说：组合是乘法，超过上限的部分完全不参与，不能让用户
              以为"整个衣橱都被看过了" */}
          <details className="wm-result-details"><summary>生成详情</summary>
          <p className="text-[11px] leading-5 text-stone-500 dark:text-stone-400">
            {result.wardrobe.truncated
              ? (result.wardrobe.note ??
                `这次只用了 ${result.wardrobe.considered} 件，衣柜里另外 ${
                  result.wardrobe.total - result.wardrobe.considered
                } 件没有参与。`)
              : `本次参与 ${result.wardrobe.considered} 件（衣柜共 ${result.wardrobe.total} 件）。`}
          </p>
          {!result.weather.available && <p className="text-xs">{result.weather.note}</p>}

          <ExecutionTrace execution={result.execution} />
          </details>

          {result.candidates.length === 0 ? (
            <div className="rounded-xl border border-stone-200 bg-white p-4 text-[13px] leading-6 dark:border-stone-800 dark:bg-stone-900/60">
              <p className="text-stone-700 dark:text-stone-300">
                {result.message ?? "暂时给不出搭配。"}
              </p>
              {result.missing_categories.length > 0 ? (
                <p className="mt-1 text-[12px] text-stone-500 dark:text-stone-400">
                  缺少类别：{result.missing_categories.map(categoryLabel).join("、")}
                </p>
              ) : null}
              <Link href="/wardrobe" className={`mt-3 inline-block ${BUTTON_PRIMARY}`}>
                去衣柜添加衣物
              </Link>
            </div>
          ) : (
            <>
              <div
                role="tablist"
                aria-label="候选切换"
                className="flex gap-1 overflow-x-auto rounded-lg bg-stone-100 p-1 dark:bg-stone-800/70"
              >
                {result.candidates.map((candidate) => (
                  <button
                    key={candidate.candidate_id}
                    type="button"
                    role="tab"
                    aria-selected={candidate.candidate_id === selectedId}
                    onClick={() => {
                      setSelectedId(candidate.candidate_id);
                      setSavedId(null);
                      setNotice(null);
                    }}
                    className={[
                      "shrink-0 rounded-md px-3 py-1.5 text-[12px] transition-colors",
                      candidate.candidate_id === selectedId
                        ? "bg-white text-stone-900 shadow-sm dark:bg-stone-900 dark:text-stone-100"
                        : "text-stone-600 hover:text-stone-900 dark:text-stone-400 dark:hover:text-stone-200",
                    ].join(" ")}
                  >
                    候选 {candidate.candidate_id}
                    <span className="ml-1.5 text-[11px] text-stone-400">
                      {candidate.items.length} 件
                    </span>
                  </button>
                ))}
              </div>

              {selected ? (
                <div className="rounded-xl border border-stone-200 bg-white dark:border-stone-800 dark:bg-stone-900/60">
                  <ul className="divide-y divide-stone-100 dark:divide-stone-800">
                    {selected.items.map((item) => (
                      <li key={item.item_id} className="flex items-center gap-3 px-4 py-2.5">
                        {/* 只有真有图才挂 ItemImage：它的占位文案是给衣柜大图写的，
                            塞进 48px 的缩略图里只会变成一串挤在一起的「还没有图片」 */}
                        {item.has_image ? (
                          <div className="h-16 w-12 shrink-0">
                            <ItemImage
                              owner={me?.public_id ?? "anonymous"}
                              itemId={item.item_id}
                              hasImage
                              version={0}
                            />
                          </div>
                        ) : (
                          <GarmentIcon category={item.category} />
                        )}
                        <div className="min-w-0">
                          <p className="truncate text-[13px] text-stone-800 dark:text-stone-100">
                            {item.name}
                          </p>
                          <p className="text-[11px] text-stone-500 dark:text-stone-400">
                            {categoryLabel(item.category)}
                            {item.color ? ` · ${item.color}` : ""}
                          </p>
                        </div>
                      </li>
                    ))}
                  </ul>

                  <div className="border-t border-stone-100 px-4 py-3 dark:border-stone-800">
                    <ul className="space-y-1">
                      {selected.reasons.map((reason) => (
                        <li
                          key={reason}
                          className="text-[12px] leading-6 text-stone-600 dark:text-stone-300"
                        >
                          · {reason}
                        </li>
                      ))}
                    </ul>
                    <p className="mt-2 text-[11px] text-stone-400">
                      理由来源：{selected.reason_source === "model" ? "在线模型" : "规则"}
                    </p>

                    {result.recommendation_id ? (
                      <FeedbackBar
                        recommendationId={result.recommendation_id}
                        candidateId={selected.candidate_id}
                        current={feedbackKey ? (feedbackByKey[feedbackKey] ?? null) : null}
                        disabled={disabled}
                        onChanged={(feedback) => {
                          if (!feedbackKey) return;
                          setFeedbackByKey((previous) => ({ ...previous, [feedbackKey]: feedback }));
                        }}
                        onError={(error) => reportError(error, "feedback")}
                        onNotice={(text) => setNotice({ tone: "info", text })}
                      />
                    ) : (
                      <p className="mt-3 border-t border-stone-100 pt-3 text-[11px] text-stone-400 dark:border-stone-800">
                        这次没有可反馈的凭据（推荐凭据没写成），暂时不能打分。
                      </p>
                    )}

                    <div className="mt-3 flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        onClick={() => void save()}
                        disabled={disabled || savedId !== null}
                        className={BUTTON_PRIMARY}
                      >
                        {busy === "save" ? "保存中…" : savedId ? "已保存" : "保存为穿搭记录"}
                      </button>
                      {savedId ? (
                        <Link href="/history" className="text-[12px] text-stone-600 underline">
                          去穿搭历史查看（记录 #{savedId}）
                        </Link>
                      ) : null}
                      <button
                        type="button"
                        aria-expanded={shoppingOpen}
                        onClick={() => setShoppingOpen((open) => !open)}
                        className={BUTTON_GHOST}
                      >
                        {shoppingOpen ? "收起好物推荐" : "去购物平台找同款"}
                      </button>
                    </div>

                    {shoppingOpen ? (
                      <div className="mt-3 border-t border-stone-100 pt-3 dark:border-stone-800">
                        <ShoppingExplorer
                          items={selected.items.map((item) => ({
                            name: item.name,
                            category: item.category,
                            color: item.color,
                          }))}
                        />
                      </div>
                    ) : null}
                  </div>
                </div>
              ) : null}
            </>
          )}
        </section>
      ) : null}
    </div>
  );
}
