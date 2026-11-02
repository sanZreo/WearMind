"use client";

/**
 * 我的反馈（Phase 11）。
 *
 * 这里能做的三件事：**看**、**改**（在喜欢/不喜欢之间切换）、**删**。
 * 每条都带着打分时的组合快照，所以衣物后来被删了也读得懂。
 *
 * 一个刻意的取舍：修改态度时会把原因清空。原因与态度是配套的
 * （"合身/好看"配"不喜欢"没有意义），保留它只会造成一条自相矛盾的记录。
 */

import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  FEEDBACK_VERDICT_LABELS,
  NetworkError,
  categoryLabel,
  feedbackReasonLabel,
  occasionLabel,
  request,
  type Feedback,
  type FeedbackList,
} from "@/lib/api";

/** 三类失败各给一句话：后端明确报错用它自己的文案，其余不许编具体原因。 */
function describe(caught: unknown): string {
  if (caught instanceof ApiError) return caught.userMessageFor("feedback");
  if (caught instanceof NetworkError) return "无法连接后端服务，请稍后重试";
  return "操作未完成，请稍后重试";
}

const BUTTON =
  "rounded-md border border-stone-300 px-2 py-1 text-[11px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

export function FeedbackHistory({ onNotice }: { onNotice: (text: string) => void }) {
  const [rows, setRows] = useState<Feedback[] | null>(null);
  const [total, setTotal] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  /** 读取计数：点"重试"时自增，effect 随之重跑。 */
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let live = true;
    request<FeedbackList>("/feedback?limit=20&offset=0")
      .then((data) => {
        if (!live) return;
        setRows(data.items);
        setTotal(data.total);
        setError(null);
      })
      .catch((caught) => {
        if (!live) return;
        setError(describe(caught));
        setRows([]);
      });
    return () => {
      live = false;
    };
  }, [tick]);

  const change = useCallback(
    async (row: Feedback, verdict: "like" | "dislike") => {
      const key = `${row.recommendation_id}:${row.candidate_id}`;
      setBusy(key);
      try {
        const saved = await request<Feedback>(
          `/feedback/${row.recommendation_id}/${row.candidate_id}`,
          { method: "PUT", body: JSON.stringify({ verdict, reason: null }) },
        );
        setRows((previous) =>
          (previous ?? []).map((entry) => (entry.id === saved.id ? saved : entry)),
        );
        onNotice(`已改为「${FEEDBACK_VERDICT_LABELS[verdict]}」`);
      } catch (caught) {
        setError(describe(caught));
      } finally {
        setBusy(null);
      }
    },
    [onNotice],
  );

  const remove = useCallback(
    async (row: Feedback) => {
      const key = `${row.recommendation_id}:${row.candidate_id}`;
      setBusy(key);
      try {
        await request<null>(`/feedback/${row.recommendation_id}/${row.candidate_id}`, {
          method: "DELETE",
        });
        setRows((previous) => (previous ?? []).filter((entry) => entry.id !== row.id));
        setTotal((previous) => Math.max(0, previous - 1));
        onNotice("已删除这条反馈");
      } catch (caught) {
        setError(describe(caught));
      } finally {
        setBusy(null);
      }
    },
    [onNotice],
  );

  return (
    <section
      aria-label="我的反馈"
      className="mt-6 rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
    >
      <h2 className="text-[14px] font-medium">我的反馈</h2>
      <p className="mt-1 text-[12px] leading-6 text-stone-500 dark:text-stone-400">
        你给每一套推荐打过的分。它们只影响**同一套组合**的排序，不是长期偏好；
        想改长期偏好请用上面的标签。
      </p>

      {error ? (
        <p role="status" className="mt-2 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700 dark:bg-red-500/10 dark:text-red-300">
          {error}
          <button type="button" onClick={() => setTick((value) => value + 1)} className="ml-2 underline">
            重试
          </button>
        </p>
      ) : null}

      {rows === null ? (
        <p className="mt-3 text-[12px] text-stone-500">正在读取…</p>
      ) : rows.length === 0 ? (
        <p className="mt-3 text-[12px] text-stone-500 dark:text-stone-400">
          还没有任何反馈。在「穿搭顾问」里给一套推荐打分后，会出现在这里。
        </p>
      ) : (
        <>
          <p className="mt-2 text-[11px] text-stone-400">共 {total} 条（最多显示最近 20 条）</p>
          <ul className="mt-2 divide-y divide-stone-100 dark:divide-stone-800">
            {rows.map((row) => {
              const key = `${row.recommendation_id}:${row.candidate_id}`;
              return (
                <li key={row.id} className="py-2.5">
                  <div className="flex flex-wrap items-baseline gap-2">
                    <span className="text-[12px] text-stone-700 dark:text-stone-200">
                      {row.worn_on} · {occasionLabel(row.occasion)} · 候选 {row.candidate_id}
                    </span>
                    <span
                      className={[
                        "rounded-full px-2 py-0.5 text-[11px]",
                        row.verdict === "like"
                          ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300"
                          : "bg-stone-100 text-stone-700 dark:bg-stone-800 dark:text-stone-300",
                      ].join(" ")}
                    >
                      {FEEDBACK_VERDICT_LABELS[row.verdict]}
                      {row.reason ? ` · ${feedbackReasonLabel(row.reason)}` : ""}
                    </span>
                    <span className="text-[11px] text-stone-400">{row.rules_version}</span>
                  </div>
                  <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
                    {row.items
                      .map((item) => `${item.name}（${categoryLabel(item.category)}）`)
                      .join("、")}
                  </p>
                  <div className="mt-1.5 flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      disabled={busy === key || row.verdict === "like"}
                      onClick={() => void change(row, "like")}
                      className={BUTTON}
                    >
                      改为喜欢
                    </button>
                    <button
                      type="button"
                      disabled={busy === key || row.verdict === "dislike"}
                      onClick={() => void change(row, "dislike")}
                      className={BUTTON}
                    >
                      改为不喜欢
                    </button>
                    <button
                      type="button"
                      disabled={busy === key}
                      onClick={() => void remove(row)}
                      className={BUTTON}
                    >
                      删除
                    </button>
                  </div>
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}
