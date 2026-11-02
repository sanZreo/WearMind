"use client";

/**
 * 一套候选的反馈控件（Phase 11）。
 *
 * 三条界面约束：
 *
 * 1. **只说这一套**：文案明确写"对这套组合"，旁边另有一个独立入口把它变成长期偏好。
 *    "不喜欢这套"绝不等于"不喜欢里面的衬衫"。
 * 2. **状态是服务端给的**：按钮的选中态来自 `current`（服务端返回的反馈），
 *    不是本地猜的。换候选、换账号、换一次推荐，`current` 都是另一个对象。
 * 3. **失败可重试**：写入失败只提示，不假装成功；按钮保持可点。
 */

import { useCallback, useState } from "react";

import { PreferencePromote } from "@/components/advisor/preference-promote";
import {
  FEEDBACK_REASONS,
  feedbackReasonLabel,
  request,
  type Feedback,
  type FeedbackReason,
  type FeedbackVerdict,
} from "@/lib/api";

const BUTTON =
  "rounded-lg border px-3 py-1.5 text-[12px] transition-colors disabled:opacity-50";
const IDLE = "border-stone-300 text-stone-700 hover:bg-stone-100 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";
const ACTIVE =
  "border-stone-900 bg-stone-900 text-stone-50 dark:border-stone-100 dark:bg-stone-100 dark:text-stone-900";

export function FeedbackBar({
  recommendationId,
  candidateId,
  current,
  disabled,
  onChanged,
  onError,
  onNotice,
}: {
  recommendationId: string;
  candidateId: number;
  /** 服务端返回的、**属于这一套**的反馈；没有就是 `null`。 */
  current: Feedback | null;
  disabled: boolean;
  onChanged: (feedback: Feedback | null) => void;
  onError: (error: unknown) => void;
  onNotice: (text: string) => void;
}) {
  const [busy, setBusy] = useState<null | "verdict" | "reason" | "revoke">(null);

  const submit = useCallback(
    async (verdict: FeedbackVerdict, reason: FeedbackReason | null) => {
      setBusy(verdict === current?.verdict && reason !== current?.reason ? "reason" : "verdict");
      try {
        const saved = await request<Feedback>(
          `/feedback/${recommendationId}/${candidateId}`,
          { method: "PUT", body: JSON.stringify({ verdict, reason }) },
        );
        onChanged(saved);
        // 提示里带上原因：否则"补一个原因"和"再点一次不喜欢"给出的是同一句话，
        // 用户（和自动化的眼睛）都分不清这一步到底成没成。
        const reasonText = reason ? `（${feedbackReasonLabel(reason)}）` : "";
        onNotice(`已记录：${verdict === "like" ? "喜欢" : "不喜欢"}这套组合${reasonText}`);
      } catch (error) {
        onError(error);
      } finally {
        setBusy(null);
      }
    },
    [candidateId, current?.reason, current?.verdict, onChanged, onError, onNotice, recommendationId],
  );

  const revoke = useCallback(async () => {
    setBusy("revoke");
    try {
      await request<null>(`/feedback/${recommendationId}/${candidateId}`, { method: "DELETE" });
      onChanged(null);
      onNotice("已撤销这套组合的反馈");
    } catch (error) {
      onError(error);
    } finally {
      setBusy(null);
    }
  }, [candidateId, onChanged, onError, onNotice, recommendationId]);

  const working = disabled || busy !== null;

  return (
    <div className="mt-3 border-t border-stone-100 pt-3 dark:border-stone-800">
      <p className="text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        对<strong>这一套组合</strong>的反馈。它只影响这一套，不会变成你的长期偏好，
        也不会动到里面的单件衣物。
      </p>

      <div role="group" aria-label="对这套组合的反馈" className="mt-2 flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-pressed={current?.verdict === "like"}
          disabled={working}
          onClick={() => void submit("like", current?.reason ?? null)}
          className={`${BUTTON} ${current?.verdict === "like" ? ACTIVE : IDLE}`}
        >
          喜欢
        </button>
        <button
          type="button"
          aria-pressed={current?.verdict === "dislike"}
          disabled={working}
          onClick={() => void submit("dislike", current?.reason ?? null)}
          className={`${BUTTON} ${current?.verdict === "dislike" ? ACTIVE : IDLE}`}
        >
          不喜欢
        </button>
        {current ? (
          <button type="button" disabled={working} onClick={() => void revoke()} className={`${BUTTON} ${IDLE}`}>
            撤销
          </button>
        ) : null}
        {busy !== null ? <span className="text-[11px] text-stone-400">保存中…</span> : null}
      </div>

      {current ? (
        <div className="mt-2">
          <p className="text-[11px] text-stone-500 dark:text-stone-400">原因（可选）</p>
          <div className="mt-1 flex flex-wrap gap-1.5">
            {FEEDBACK_REASONS.map((entry) => (
              <button
                key={entry.value}
                type="button"
                aria-pressed={current.reason === entry.value}
                disabled={working}
                onClick={() =>
                  void submit(
                    current.verdict,
                    // 再点一次已选中的原因 = 取消原因
                    current.reason === entry.value ? null : entry.value,
                  )
                }
                className={`${BUTTON} ${current.reason === entry.value ? ACTIVE : IDLE}`}
              >
                {entry.label}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <p className="mt-2 text-[11px] text-stone-400">先选喜欢或不喜欢，之后可以补一个原因。</p>
      )}

      <PreferencePromote disabled={working} onDone={onNotice} onError={onError} />
    </div>
  );
}
