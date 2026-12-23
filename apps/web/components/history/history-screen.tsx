"use client";

/**
 * 穿搭历史页：手动记录 + 列表 + 详情 + 删除。
 *
 * 三条产品边界体现在文案里，也体现在数据流里：
- 这是**手动记录**，页面上没有任何"AI 推荐"的字样；
- 详情展示的是**当时的快照**，衣物后来被删也会显示为"已从衣柜删除"；
- 删除记录只删记录，不影响衣柜里的衣物。
 */

import { PageIntro } from "@/components/page-intro";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ItemPicker } from "@/components/history/item-picker";
import { OutfitInsights } from "@/components/history/outfit-insights";
import {
  ApiError,
  NetworkError,
  OUTFIT_OCCASIONS,
  categoryLabel,
  occasionLabel,
  request,
  type Outfit,
  type OutfitList,
  type OutfitOccasion,
  type OutfitSummary,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { useToday } from "@/lib/today";

const PAGE_SIZE = 20;
const MAX_ITEMS = 10;

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";

type Notice = { tone: "error" | "info"; text: string };

export function HistoryScreen() {
  const { status, connectionError, retry, refresh } = useAuth();

  const [outfits, setOutfits] = useState<OutfitSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [loadedOnce, setLoadedOnce] = useState(false);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  /**
   * 详情按"它属于哪一条记录"存，而不是单纯存一个 `Outfit`。
   * 这样"当前显示的详情是不是选中那条"是**算出来的**，切换记录时不会先闪一帧旧内容，
   * 也不需要在本就同步的 effect 里 setState。
   */
  const [detailEntry, setDetailEntry] = useState<{ id: number; data: Outfit } | null>(null);
  const [failedId, setFailedId] = useState<number | null>(null);
  const [busy, setBusy] = useState<null | "create" | "delete" | "more">(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  /** 删除记录的两步确认；换一条记录就作废，避免"确认"删掉的是另一条。 */
  const [confirmDelete, setConfirmDelete] = useState(false);

  const today = useToday();
  const [wornOn, setWornOn] = useState("");
  const [occasion, setOccasion] = useState<OutfitOccasion>("casual");
  const [note, setNote] = useState("");
  const [selectedItemIds, setSelectedItemIds] = useState<number[]>([]);
  const [formError, setFormError] = useState<string | null>(null);

  const reportError = useCallback(
    (error: unknown, context: "outfit" | "item" = "outfit") => {
      if (error instanceof ApiError) {
        if (error.isUnauthorized) {
          setNotice({ tone: "error", text: "登录已失效，请重新登录后再操作" });
          void refresh().catch(() => undefined);
          return;
        }
        setNotice({ tone: "error", text: error.userMessageFor(context) });
        return;
      }
      if (error instanceof NetworkError) {
        setNotice({ tone: "error", text: "无法连接后端服务，请确认本地 API 已启动" });
        return;
      }
      setNotice({ tone: "error", text: "操作未完成，请稍后重试" });
    },
    [refresh],
  );

  const loadFirst = useCallback(async () => {
    try {
      const data = await request<OutfitList>(`/outfits?limit=${PAGE_SIZE}&offset=0`);
      setOutfits(data.items);
      setTotal(data.total);
      setLoadedOnce(true);
      setSelectedId((previous) => {
        if (previous !== null && data.items.some((entry) => entry.id === previous)) {
          return previous;
        }
        return data.items[0]?.id ?? null;
      });
    } catch (error) {
      reportError(error);
    }
  }, [reportError]);

  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    let cancelled = false;
    request<OutfitList>(`/outfits?limit=${PAGE_SIZE}&offset=0`).then(
      (data) => {
        if (cancelled) return;
        setOutfits(data.items);
        setTotal(data.total);
        setLoadedOnce(true);
        setSelectedId(data.items[0]?.id ?? null);
      },
      (error: unknown) => {
        if (!cancelled) reportError(error);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [status, reportError]);

  useEffect(() => {
    if (status !== "authenticated" || selectedId === null) {
      return;
    }
    let cancelled = false;
    request<Outfit>(`/outfits/${selectedId}`).then(
      (data) => {
        if (cancelled) return;
        setDetailEntry({ id: selectedId, data });
        setFailedId(null);
      },
      (error: unknown) => {
        if (cancelled) return;
        setFailedId(selectedId);
        reportError(error);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [status, selectedId, reportError]);

  async function loadMore() {
    setBusy("more");
    setNotice(null);
    try {
      const data = await request<OutfitList>(`/outfits?limit=${PAGE_SIZE}&offset=${outfits.length}`);
      setOutfits((previous) => {
        const seen = new Set(previous.map((entry) => entry.id));
        return [...previous, ...data.items.filter((entry) => !seen.has(entry.id))];
      });
      setTotal(data.total);
    } catch (error) {
      reportError(error);
    } finally {
      setBusy(null);
    }
  }

  function toggleItem(itemId: number) {
    setFormError(null);
    setSelectedItemIds((previous) => {
      if (previous.includes(itemId)) {
        return previous.filter((entry) => entry !== itemId);
      }
      if (previous.length >= MAX_ITEMS) {
        setFormError(`一次最多 ${MAX_ITEMS} 件`);
        return previous;
      }
      return [...previous, itemId];
    });
  }

  async function handleCreate(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (selectedItemIds.length === 0) {
      setFormError("请至少选择一件衣物");
      return;
    }
    setBusy("create");
    setNotice(null);
    setFormError(null);
    try {
      const created = await request<Outfit>("/outfits", {
        method: "POST",
        body: JSON.stringify({
          worn_on: wornOn || today,
          occasion,
          note: note.trim() ? note.trim() : null,
          item_ids: selectedItemIds,
        }),
      });
      setNote("");
      setSelectedItemIds([]);
      setNotice({ tone: "info", text: `已记录 ${created.worn_on} 的穿搭` });
      await loadFirst();
      setSelectedId(created.id);
      setDetailEntry({ id: created.id, data: created });
    } catch (error) {
      reportError(error, "outfit");
    } finally {
      setBusy(null);
    }
  }

  async function handleDelete() {
    if (selectedId === null) {
      return;
    }
    setBusy("delete");
    setNotice(null);
    try {
      await request<void>(`/outfits/${selectedId}`, { method: "DELETE" });
      setOutfits((previous) => previous.filter((entry) => entry.id !== selectedId));
      setTotal((value) => Math.max(0, value - 1));
      setSelectedId(null);
      setDetailEntry(null);
      setConfirmDelete(false);
      setNotice({ tone: "info", text: "记录已删除（衣柜里的衣物不受影响）" });
    } catch (error) {
      reportError(error, "outfit");
    } finally {
      setBusy(null);
    }
  }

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
          穿搭记录按账号保存：登录后才能查看和添加。
        </p>
        <Link href="/login" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
          去登录 / 注册
        </Link>
      </div>
    );
  }

  const disabled = busy !== null;
  const detail = detailEntry && detailEntry.id === selectedId ? detailEntry.data : null;
  // 选中了但还没有对应详情、也没失败过 —— 就是正在加载
  const detailLoading = selectedId !== null && detail === null && failedId !== selectedId;
  // 失败必须是"这一条"失败：`selectedId` 为空时 `failedId` 也是空，两个 null 相等
  // 会把"什么都没选"误判成"加载失败"。
  const detailFailed = selectedId !== null && failedId === selectedId;

  return (
    <div className="wm-page wm-page-history mx-auto w-full px-5 pb-16">
      <PageIntro kind="history">
        <h1 className="text-2xl font-medium tracking-tight sm:text-3xl">穿搭历史</h1>
        <p className="mt-1.5 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          手动记录你实际穿过的搭配。这里不会生成推荐，也不会计算「接受率」之类的指标。
        </p>
      </PageIntro>

      {notice ? (
        <p
          role={notice.tone === "error" ? "alert" : "status"}
          className={[
            "mt-4 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      <div className="mt-6">
        <OutfitInsights
          outfits={outfits}
          total={total}
          today={today}
          selectedId={selectedId}
          onSelect={(id) => {
            setSelectedId(id);
            setConfirmDelete(false);
          }}
        />
      </div>

      <div className="mt-6 grid gap-5 lg:grid-cols-2">
        {/* 左：新建记录 */}
        <form
          onSubmit={handleCreate}
          aria-label="新建穿搭记录"
          className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
        >
          <h2 className="text-[14px] font-medium">记录一次穿搭</h2>

          <div className="mt-3 grid gap-2.5 sm:grid-cols-2">
            <label className="block">
              <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">
                穿搭日期
              </span>
              <input
                type="date"
                value={wornOn || today}
                max={today || undefined}
                min="2000-01-01"
                onChange={(event) => setWornOn(event.target.value)}
                className={FIELD}
                aria-label="穿搭日期"
                required
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">
                场合
              </span>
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
              备注（可选）
            </span>
            <textarea
              value={note}
              onChange={(event) => setNote(event.target.value)}
              maxLength={200}
              rows={2}
              placeholder="例如：降温，加了风衣"
              className={FIELD}
              aria-label="备注"
            />
          </label>

          <div className="mt-3 flex items-baseline justify-between">
            <span className="text-[12px] font-medium">选择衣物</span>
            <span className="text-[11px] text-stone-400">
              已选 {selectedItemIds.length}/{MAX_ITEMS}
            </span>
          </div>
          <ItemPicker
            selectedIds={selectedItemIds}
            maxSelected={MAX_ITEMS}
            disabled={disabled}
            onToggle={toggleItem}
          />

          {formError ? (
            <p role="alert" className="mt-2 text-[12px] text-red-600 dark:text-red-400">
              {formError}
            </p>
          ) : null}

          <button type="submit" disabled={disabled} className={`mt-4 w-full ${BUTTON_PRIMARY}`}>
            {busy === "create" ? "保存中…" : "保存这次穿搭"}
          </button>
        </form>

        {/* 右：列表 + 详情 */}
        <div className="space-y-4">
          <section
            aria-label="穿搭记录列表"
            className="rounded-xl border border-stone-200 bg-white dark:border-stone-800 dark:bg-stone-900/60"
          >
            <div className="flex items-center justify-between border-b border-stone-100 px-4 py-2.5 dark:border-stone-800">
              <h2 className="text-[13px] font-medium">记录（{total}）</h2>
            </div>

            {!loadedOnce ? (
              <p className="px-4 py-6 text-[12px] text-stone-400">加载中…</p>
            ) : outfits.length === 0 ? (
              <p className="px-4 py-6 text-[12px] leading-6 text-stone-500 dark:text-stone-400">
                还没有记录。用左边的表单记下第一次穿搭。
              </p>
            ) : (
              <ul className="divide-y divide-stone-100 dark:divide-stone-800">
                {outfits.map((entry) => (
                  <li key={entry.id}>
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedId(entry.id);
                        setConfirmDelete(false);
                      }}
                      aria-current={entry.id === selectedId ? "true" : undefined}
                      className={[
                        "w-full px-4 py-2.5 text-left transition-colors",
                        entry.id === selectedId
                          ? "bg-stone-100 dark:bg-stone-800/70"
                          : "hover:bg-stone-50 dark:hover:bg-stone-800/40",
                      ].join(" ")}
                    >
                      <span className="flex items-baseline justify-between gap-2">
                        <span className="text-[13px]">{entry.worn_on}</span>
                        <span className="shrink-0 text-[11px] text-stone-400">
                          {occasionLabel(entry.occasion)} · {entry.item_count} 件
                        </span>
                      </span>
                      <span className="mt-0.5 block truncate text-[11px] text-stone-400">
                        {entry.preview.join("、")}
                        {entry.item_count > entry.preview.length ? " …" : ""}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}

            {outfits.length < total ? (
              <div className="border-t border-stone-100 px-4 py-2.5 dark:border-stone-800">
                <button
                  type="button"
                  onClick={() => void loadMore()}
                  disabled={disabled}
                  className="w-full rounded-lg border border-stone-300 px-3 py-2 text-[12px] text-stone-700 transition-colors hover:bg-stone-50 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
                >
                  {busy === "more" ? "加载中…" : `加载更多（还有 ${total - outfits.length} 条）`}
                </button>
              </div>
            ) : null}
          </section>

          {/* 详情卡片只在有记录时出现：没有记录时它只会是一块"什么都没选"的空框 */}
          {outfits.length > 0 ? (
          <section
            aria-label="穿搭详情"
            className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
          >
            {detailLoading ? (
              <p className="py-6 text-center text-[12px] text-stone-400">加载详情…</p>
            ) : detail === null ? (
              <p className="py-6 text-center text-[12px] text-stone-500 dark:text-stone-400">
                {detailFailed ? "详情加载失败，请重试或换一条记录。" : "在上面的列表里点一条记录查看详情。"}
              </p>
            ) : (
              <div>
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="text-[15px] font-medium">{detail.worn_on}</h2>
                  <span className="text-[12px] text-stone-500 dark:text-stone-400">
                    {occasionLabel(detail.occasion)}
                  </span>
                </div>
                {detail.note ? (
                  <p className="mt-1.5 rounded-lg bg-stone-50 px-3 py-2 text-[12px] leading-6 text-stone-600 dark:bg-stone-800/60 dark:text-stone-300">
                    {detail.note}
                  </p>
                ) : null}

                <ul className="mt-3 space-y-1.5">
                  {detail.items.map((item) => (
                    <li
                      key={`${item.position}-${item.name}`}
                      className="flex flex-wrap items-baseline justify-between gap-2 rounded-lg border border-stone-100 px-3 py-2 text-[12px] dark:border-stone-800"
                    >
                      <span className="min-w-0 truncate">{item.name}</span>
                      <span className="text-[11px] text-stone-400">
                        {categoryLabel(item.category)}
                        {item.color ? ` · ${item.color}` : null}
                        {item.item_available ? null : (
                          <span className="ml-1.5 rounded bg-stone-100 px-1.5 py-0.5 text-stone-500 dark:bg-stone-800 dark:text-stone-400">
                            {detail.source === "inspiration" ? "灵感单品" : "已从衣柜删除"}
                          </span>
                        )}
                      </span>
                    </li>
                  ))}
                </ul>

                <div className="mt-4 flex flex-wrap items-center justify-between gap-2">
                  <span className="text-[11px] text-stone-400">
                    记录于 {detail.created_at.slice(0, 10)}（与穿搭日期不同）
                  </span>
                  {confirmDelete ? (
                    <span className="wm-confirm">
                      <span>删除这条记录？</span>
                      <button
                        type="button"
                        onClick={() => void handleDelete()}
                        disabled={disabled}
                        className="rounded-lg border border-red-200 px-3 py-1.5 text-[12px] text-red-600 transition-colors hover:bg-red-50 disabled:opacity-50 dark:border-red-500/30 dark:text-red-400 dark:hover:bg-red-500/10"
                      >
                        {busy === "delete" ? "删除中…" : "确认删除"}
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirmDelete(false)}
                        disabled={disabled}
                        className="rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
                      >
                        取消
                      </button>
                    </span>
                  ) : (
                    <button
                      type="button"
                      onClick={() => setConfirmDelete(true)}
                      disabled={disabled}
                      className="rounded-lg border border-red-200 px-3 py-1.5 text-[12px] text-red-600 transition-colors hover:bg-red-50 disabled:opacity-50 dark:border-red-500/30 dark:text-red-400 dark:hover:bg-red-500/10"
                    >
                      删除这条记录
                    </button>
                  )}
                </div>
              </div>
            )}
          </section>
          ) : null}
        </div>
      </div>
    </div>
  );
}
