"use client";

/**
 * 衣物多选器（穿搭记录用）。
 *
 * 分页沿用 `/items` 的 `limit/offset`，**不截断成前 100 件**：
 * 一次取 50 条，滚到底点"加载更多"，与衣柜页同一套契约。
 *
 * 选择状态由父级持有（`selectedIds`），因为提交时要按用户点击顺序保存快照的
 * `position`；本组件只负责"把某件加进/移出选择"。
 */

import { useCallback, useEffect, useState } from "react";

import { ApiError, NetworkError, categoryLabel, request, type Item, type ItemList } from "@/lib/api";

const PAGE_SIZE = 50;

const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

export function ItemPicker({
  selectedIds,
  maxSelected,
  disabled,
  onToggle,
}: {
  selectedIds: number[];
  maxSelected: number;
  disabled: boolean;
  onToggle: (itemId: number) => void;
}) {
  const [items, setItems] = useState<Item[]>([]);
  const [total, setTotal] = useState(0);
  const [loaded, setLoaded] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadFirst = useCallback(async () => {
    setError(null);
    try {
      const data = await request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=0`);
      setItems(data.items);
      setTotal(data.total);
      setLoaded(true);
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught.userMessageFor("item")
          : caught instanceof NetworkError
            ? "无法连接后端服务"
            : "加载失败，请重试",
      );
      setLoaded(true);
    }
  }, []);

  useEffect(() => {
    // 与衣柜页同样的写法：effect 里不直接 setState，交给 promise 回调
    let cancelled = false;
    request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=0`).then(
      (data) => {
        if (cancelled) return;
        setItems(data.items);
        setTotal(data.total);
        setLoaded(true);
      },
      (caught: unknown) => {
        if (cancelled) return;
        setError(
          caught instanceof ApiError
            ? caught.userMessageFor("item")
            : caught instanceof NetworkError
              ? "无法连接后端服务"
              : "加载失败，请重试",
        );
        setLoaded(true);
      },
    );
    return () => {
      cancelled = true;
    };
  }, []);

  async function loadMore() {
    setLoadingMore(true);
    setError(null);
    try {
      const data = await request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=${items.length}`);
      setItems((previous) => {
        const seen = new Set(previous.map((item) => item.id));
        return [...previous, ...data.items.filter((item) => !seen.has(item.id))];
      });
      setTotal(data.total);
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught.userMessageFor("item")
          : "加载更多失败，请重试",
      );
    } finally {
      setLoadingMore(false);
    }
  }

  if (!loaded) {
    return <p className="mt-2 text-[12px] text-stone-400">正在加载衣物…</p>;
  }

  if (items.length === 0) {
    return (
      <p className="mt-2 rounded-lg border border-dashed border-stone-200 px-3 py-3 text-[12px] leading-6 text-stone-500 dark:border-stone-700 dark:text-stone-400">
        衣柜还是空的。先去
        <a href="/wardrobe" className="mx-1 underline underline-offset-2">
          衣柜
        </a>
        添加衣物，再回来记录穿搭。
      </p>
    );
  }

  const atLimit = selectedIds.length >= maxSelected;

  return (
    <div className="mt-2">
      <div className="max-h-64 overflow-y-auto rounded-lg border border-stone-200 dark:border-stone-800">
        <ul className="divide-y divide-stone-100 dark:divide-stone-800">
          {items.map((item) => {
            const checked = selectedIds.includes(item.id);
            const blocked = !checked && atLimit;
            return (
              <li key={item.id}>
                <label
                  className={[
                    "flex cursor-pointer items-center gap-3 px-3 py-2 text-[13px] transition-colors",
                    blocked ? "opacity-40" : "hover:bg-stone-50 dark:hover:bg-stone-800/40",
                  ].join(" ")}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={disabled || blocked}
                    onChange={() => onToggle(item.id)}
                    className="h-4 w-4 shrink-0 accent-stone-900 dark:accent-stone-100"
                  />
                  <span className="min-w-0 flex-1 truncate">{item.name}</span>
                  <span className="shrink-0 text-[11px] text-stone-400">
                    {categoryLabel(item.category)}
                    {item.color ? ` · ${item.color}` : null}
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      </div>

      <div className="mt-2 flex items-center justify-between gap-2">
        <span className="text-[11px] text-stone-400">
          已加载 {items.length} / {total} 件
        </span>
        {items.length < total ? (
          <button
            type="button"
            onClick={() => void loadMore()}
            disabled={loadingMore}
            className={BUTTON_GHOST}
          >
            {loadingMore ? "加载中…" : `加载更多（还有 ${total - items.length} 件）`}
          </button>
        ) : (
          <button
            type="button"
            onClick={() => void loadFirst()}
            className="text-[11px] text-stone-400 underline underline-offset-2 hover:text-stone-700"
          >
            刷新列表
          </button>
        )}
      </div>

      {error ? (
        <p role="alert" className="mt-1 text-[12px] text-red-600 dark:text-red-400">
          {error}
        </p>
      ) : null}
    </div>
  );
}
