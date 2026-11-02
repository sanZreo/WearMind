"use client";

/**
 * 穿搭顾问页（Phase 8）。
 *
 * 页面首先是**诚实的**，其次才是好看的：
 *
 * - 结果卡片必须显示来源（规则 / 模型）与降级原因，不允许把规则结果说成"AI 生成"；
 * - 天气没有接入就写"没有接入"，不编"今天 18℃ 适合薄外套"；
 * - 空衣柜、缺类别时给下一步动作（去衣柜添加），不给一套不存在的搭配；
 * - 生成推荐**不写历史**；保存必须由用户点一次"保存为穿搭记录"。
 *
 * 并发：连续点击"生成 / 换一批"时，旧请求会被 abort，且带序号比对 ——
 * 慢的那个响应回来后不会覆盖新的结果。
 */

import Link from "next/link";
import { useCallback, useRef, useState } from "react";

import { ExecutionTrace } from "@/components/advisor/execution-trace";
import { FeedbackBar } from "@/components/advisor/feedback-bar";
import { ItemImage } from "@/components/wardrobe/item-image";
import {
  ApiError,
  NetworkError,
  OUTFIT_OCCASIONS,
  categoryLabel,
  fallbackLabel,
  occasionLabel,
  request,
  type Feedback,
  type Outfit,
  type OutfitOccasion,
  type Recommendation,
  type RecommendationCandidate,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { useToday } from "@/lib/today";

const MAX_VARIANT = 20;

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

type Notice = { tone: "error" | "info"; text: string; retry?: boolean };

export function AdvisorScreen() {
  const { status, me, connectionError, retry, refresh } = useAuth();

  const today = useToday();
  const [wornOn, setWornOn] = useState("");
  const [occasion, setOccasion] = useState<OutfitOccasion>("casual");
  const [note, setNote] = useState("");
  const [useModel, setUseModel] = useState(false);

  const [variant, setVariant] = useState(0);
  const [result, setResult] = useState<Recommendation | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [busy, setBusy] = useState<null | "generate" | "save">(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [savedId, setSavedId] = useState<number | null>(null);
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

  const reportError = useCallback(
    (error: unknown, context: "recommendation" | "outfit" | "feedback" = "recommendation") => {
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
    },
    [refresh],
  );

  const generate = useCallback(
    async (nextVariant: number) => {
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
          }),
        });
        if (inflight.current.seq !== seq) {
          return;
        }
        setResult(data);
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
    },
    [busy, note, occasion, reportError, today, useModel, wornOn],
  );

  const selected: RecommendationCandidate | null =
    result?.candidates.find((candidate) => candidate.candidate_id === selectedId) ?? null;

  // 键里带上账号：换账号后旧键自然不再被读到，不需要在 effect 里"清空状态"。
  const feedbackKey =
    result?.recommendation_id != null && selected !== null
      ? `${me?.public_id ?? "anonymous"}:${result.recommendation_id}:${selected.candidate_id}`
      : null;

  const save = useCallback(async () => {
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
  }, [busy, reportError, result, selected]);

  if (status === "loading") {
    return (
      <div className="mx-auto w-full max-w-5xl px-5 pt-14 text-[13px] text-stone-500">
        正在确认登录状态…
      </div>
    );
  }

  if (status === "unreachable") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">无法连接后端</h1>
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

  if (status === "anonymous") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">需要先登录</h1>
        <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          推荐只会读取你自己的衣柜，所以要先登录。
        </p>
        <Link href="/login" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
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
    <div className="mx-auto w-full max-w-5xl px-5 pt-8 pb-16">
      <header>
        <h1 className="text-2xl font-medium tracking-tight sm:text-3xl">穿搭顾问</h1>
        <p className="mt-1.5 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          从你真实拥有的衣物里组出几套候选，并说明它由什么组成。默认按规则生成、不联网；
          勾选在线增强后，才会把这次的候选交给模型排序与解释。
        </p>
      </header>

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
              disabled={disabled}
              onClick={() => void generate(variant)}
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
          void generate(0);
        }}
        className="mt-5 rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
      >
        <div className="grid gap-2.5 sm:grid-cols-2">
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">日期</span>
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
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">场合</span>
            <select
              value={occasion}
              onChange={(event) => setOccasion(event.target.value as OutfitOccasion)}
              className={FIELD}
              aria-label="场合"
            >
              {OUTFIT_OCCASIONS.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        <label className="mt-2.5 block">
          <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">
            说明（可选）
          </span>
          <textarea
            value={note}
            onChange={(event) => setNote(event.target.value)}
            maxLength={200}
            rows={2}
            placeholder="例如：今天降温，要见客户"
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
              </span>
            </span>
          </label>
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-2">
          <button type="submit" disabled={disabled} className={BUTTON_PRIMARY}>
            {busy === "generate" ? "生成中…" : "生成推荐"}
          </button>
          {result ? (
            <button
              type="button"
              disabled={disabled || variant >= MAX_VARIANT}
              onClick={() => void generate(variant + 1)}
              className={BUTTON_GHOST}
            >
              换一批
            </button>
          ) : null}
          <span className="text-[11px] text-stone-400">
            生成不会写入穿搭历史；要看历史请到「穿搭历史」。
          </span>
          {busy === "generate" ? (
            <span role="status" className="basis-full text-[11px] text-stone-500">
              正在按固定顺序执行：校验输入 → 读取衣柜 → 生成候选 → 在线增强（如需）→ 校验结果。
              完成后会列出每一步的耗时。
            </span>
          ) : null}
        </div>
      </form>

      {/* 结果 */}
      {result ? (
        <section aria-label="推荐结果" className="mt-5 space-y-3">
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
              <span className="text-stone-400">
                {result.model.provider} / {result.model.model}
                {result.model.latency_ms !== null ? ` · ${result.model.latency_ms}ms` : ""}
              </span>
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
          <p className="text-[11px] leading-5 text-stone-500 dark:text-stone-400">
            {result.wardrobe.truncated
              ? (result.wardrobe.note ??
                `这次只用了 ${result.wardrobe.considered} 件，衣柜里另外 ${
                  result.wardrobe.total - result.wardrobe.considered
                } 件没有参与。`)
              : `本次参与 ${result.wardrobe.considered} 件（衣柜共 ${result.wardrobe.total} 件）。`}
          </p>
          <p className="text-[11px] leading-5 text-stone-400">{result.weather.note}</p>

          <ExecutionTrace execution={result.execution} />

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
                          <div
                            aria-hidden
                            className="h-16 w-12 shrink-0 rounded-xl border border-dashed border-stone-200 bg-stone-50 dark:border-stone-700 dark:bg-stone-900"
                          />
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
                    </div>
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
