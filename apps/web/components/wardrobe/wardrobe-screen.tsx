"use client";

import { GarmentIcon } from "@/components/garment-icon";
import { PageIntro } from "@/components/page-intro";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ItemEditor } from "@/components/wardrobe/item-editor";
import type { ItemPatch } from "@/components/wardrobe/item-editor";
import { ItemDraftPanel } from "@/components/wardrobe/item-draft-panel";
import { ItemImage } from "@/components/wardrobe/item-image";
import { WardrobeInsights } from "@/components/wardrobe/wardrobe-insights";
import {
  ApiError,
  ITEM_CATEGORIES,
  NetworkError,
  categoryLabel,
  occasionLabel,
  request,
  seasonLabel,
  thicknessLabel,
  type ApiContext,
  type Item,
  type ItemCategory,
  type ItemImageMeta,
  type ItemList,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

/** 与服务端默认值一致；只用来省掉一次注定失败的上传，**判定仍以服务端为准**。 */
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;

/**
 * 每页条数。后端 `limit` 上限是 100、默认 50；这里用 50 是为了让
 * "加载更多"在 100 件之后仍然可用 —— 一次取 100 只能覆盖前两页。
 */
const PAGE_SIZE = 50;

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[14px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";
const BUTTON_DANGER =
  "rounded-lg border border-red-200 px-3.5 py-2 text-[13px] text-red-600 transition-colors hover:bg-red-50 disabled:opacity-50 dark:border-red-500/30 dark:text-red-400 dark:hover:bg-red-500/10";

type Notice = { tone: "error" | "info"; text: string };
type Busy = null | "create" | "upload" | "delete-image" | "delete-item" | "edit";

/**
 * 一页列表 + 它属于谁。
 *
 * `owner` 不是装饰：两个账号的 `item_id` 各自自增，A 的 1 号和 B 的 1 号是
 * 两件不同的衣服。退出后立刻换账号时，旧列表还留在 state 里，若直接渲染，
 * 用户会看到**上一个账号的衣物**。把归属和列表绑在一起，渲染时过滤即可，
 * 不需要在 effect 里"记得清空"。
 */
type ItemPage = { owner: string; items: Item[]; total: number };

function isoDate(value: string): string {
  // 后端返回 ISO 时间串；只取日期部分，避免服务端/浏览器时区不同造成的渲染差异
  return value.slice(0, 10);
}

export function WardrobeScreen() {
  const { status, me, connectionError, retry, refresh } = useAuth();

  const [page, setPage] = useState<ItemPage | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [imageVersion, setImageVersion] = useState(0);
  const [editing, setEditing] = useState(false);

  /**
   * 筛选只作用于**已经加载**的衣物：后端分页（`limit`/`offset`）与"加载更多"
   * 的语义不变，筛选不会让用户误以为"衣柜里只有这几件"。
   */
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<ItemCategory | "all">("all");
  /** 破坏性操作的两步确认：`null` = 当前没有待确认的操作。 */
  const [confirm, setConfirm] = useState<null | "item" | "image">(null);

  const [name, setName] = useState("");
  const [category, setCategory] = useState<ItemCategory>("top");
  const [color, setColor] = useState("");

  const ownerKey = me?.public_id ?? "";
  const current = page && page.owner === ownerKey ? page : null;
  const items = current?.items ?? [];
  const total = current?.total ?? 0;
  const loadedOnce = current !== null;
  const hasMore = current !== null && current.items.length < current.total;

  const selected = items.find((item) => item.id === selectedId) ?? null;

  const matches = useCallback((item: Item, text: string, category: ItemCategory | "all") => {
    if (category !== "all" && item.category !== category) {
      return false;
    }
    const needle = text.trim().toLowerCase();
    if (!needle) {
      return true;
    }
    return (
      item.name.toLowerCase().includes(needle) ||
      (item.color ?? "").toLowerCase().includes(needle) ||
      (item.brand ?? "").toLowerCase().includes(needle) ||
      (item.material ?? "").toLowerCase().includes(needle) ||
      (item.season ? seasonLabel(item.season).includes(needle) : false) ||
      categoryLabel(item.category).includes(needle)
    );
  }, []);

  const filtered = items.filter((item) => matches(item, query, categoryFilter));
  const categoriesInUse = ITEM_CATEGORIES.filter((entry) =>
    items.some((item) => item.category === entry.value),
  );
  const filtering = query.trim() !== "" || categoryFilter !== "all";

  /**
   * 改筛选条件时顺手修正选中项：被筛掉的衣物不该继续占着右侧详情，
   * 否则用户会对着一个列表里看不见的条目发呆。
   */
  function updateFilter(nextQuery: string, nextCategory: ItemCategory | "all") {
    setQuery(nextQuery);
    setCategoryFilter(nextCategory);
    setConfirm(null);
    const next = items.filter((item) => matches(item, nextQuery, nextCategory));
    if (selectedId !== null && !next.some((item) => item.id === selectedId)) {
      setSelectedId(next[0]?.id ?? null);
      setEditing(false);
    }
  }

  const reportError = useCallback(
    (error: unknown, context: ApiContext = "item") => {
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

  const applyItems = useCallback(
    (data: ItemList, owner: string, preferId?: number) => {
      setPage({ owner, items: data.items, total: data.total });
      setSelectedId((previous) => {
        const target = preferId ?? previous;
        if (target !== null && data.items.some((item) => item.id === target)) {
          return target;
        }
        return data.items[0]?.id ?? null;
      });
    },
    [],
  );

  const loadFirst = useCallback(
    async (preferId?: number) => {
      setRefreshing(true);
      try {
        const data = await request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=0`);
        applyItems(data, ownerKey, preferId);
      } catch (error) {
        reportError(error);
      } finally {
        setRefreshing(false);
      }
    },
    [applyItems, ownerKey, reportError],
  );

  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    // 首次加载写成 promise 回调：effect 里同步 setState 会多渲染一轮，
    // 也会让 React 编译器报警（`react-hooks/set-state-in-effect`）。
    // 依赖里带 `ownerKey`：换账号必然重新拉一次，不会沿用上一个人的数据。
    let cancelled = false;
    request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=0`).then(
      (data) => {
        if (!cancelled) {
          applyItems(data, ownerKey);
        }
      },
      (error: unknown) => {
        if (!cancelled) {
          reportError(error);
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [status, ownerKey, applyItems, reportError]);

  const handleLoadMore = useCallback(async () => {
    if (!current || loadingMore) {
      return;
    }
    const offset = current.items.length;
    setLoadingMore(true);
    setNotice(null);
    try {
      const data = await request<ItemList>(`/items?limit=${PAGE_SIZE}&offset=${offset}`);
      setPage((previous) => {
        if (!previous || previous.owner !== ownerKey) {
          return previous;
        }
        // 去重：并发删除/新建会让"下一页"与本地重叠，重复的 key 会让 React 报错
        const seen = new Set(previous.items.map((item) => item.id));
        const merged = [...previous.items, ...data.items.filter((item) => !seen.has(item.id))];
        return { owner: previous.owner, items: merged, total: data.total };
      });
    } catch (error) {
      reportError(error);
    } finally {
      setLoadingMore(false);
    }
  }, [current, loadingMore, ownerKey, reportError]);

  /** 单件刷新：上传/删图后只换这一条，不打乱已经加载的分页位置。 */
  const refreshOne = useCallback(
    async (itemId: number) => {
      try {
        const fresh = await request<Item>(`/items/${itemId}`);
        setPage((previous) =>
          previous
            ? {
                ...previous,
                items: previous.items.map((item) => (item.id === itemId ? fresh : item)),
              }
            : previous,
        );
      } catch (error) {
        // 404 说明这一件已在别处被删：从列表移除，否则详情区会一直显示幽灵数据
        if (error instanceof ApiError && error.status === 404) {
          setPage((previous) =>
            previous
              ? {
                  owner: previous.owner,
                  items: previous.items.filter((item) => item.id !== itemId),
                  total: Math.max(0, previous.total - 1),
                }
              : previous,
          );
          setSelectedId(null);
          return;
        }
        reportError(error);
      }
    },
    [reportError],
  );

  /** 新建成功后的本地状态整理（手动表单与草稿面板共用）。 */
  const registerCreated = useCallback((created: Item) => {
    setSelectedId(created.id);
    setEditing(false);
    // 新项按 `created_at` 倒序就是第一条，直接插到本地首位即可；
    // 不重载能保住"已经加载了 N 页"的位置。
    //
    // 但必须**按 id 去重**：图片上传失败后点"重试上传图片"会再回传同一条记录
    // （衣物已经建好了），直接插到首位会让衣柜里出现两件"同名衣物"的幻觉。
    setPage((previous) => {
      if (!previous) {
        return { owner: ownerKey, items: [created], total: 1 };
      }
      const exists = previous.items.some((item) => item.id === created.id);
      if (exists) {
        return {
          ...previous,
          items: previous.items.map((item) => (item.id === created.id ? created : item)),
        };
      }
      return {
        owner: previous.owner,
        items: [created, ...previous.items],
        total: previous.total + 1,
      };
    });
  }, [ownerKey]);

  async function handleCreate(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!name.trim()) {
      setNotice({ tone: "error", text: "衣物名称不能为空" });
      return;
    }
    setBusy("create");
    setNotice(null);
    try {
      const created = await request<Item>("/items", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          category,
          color: color.trim() || null,
        }),
      });
      setName("");
      setColor("");
      registerCreated(created);
      setNotice({ tone: "info", text: `已添加「${created.name}」，可以上传图片了` });
    } catch (error) {
      reportError(error, "item");
    } finally {
      setBusy(null);
    }
  }

  async function handleSaveEdit(patch: ItemPatch) {
    if (!selected) {
      return;
    }
    setBusy("edit");
    setNotice(null);
    try {
      const updated = await request<Item>(`/items/${selected.id}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      setPage((previous) =>
        previous
          ? {
              ...previous,
              items: previous.items.map((item) => (item.id === updated.id ? updated : item)),
            }
          : previous,
      );
      setEditing(false);
      setNotice({ tone: "info", text: `已保存「${updated.name}」的修改` });
    } catch (error) {
      reportError(error, "item");
    } finally {
      setBusy(null);
    }
  }

  async function handleUpload(file: File) {
    if (!selected) {
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setNotice({ tone: "error", text: "图片超过 5 MiB 上限，请压缩后再试" });
      return;
    }
    const form = new FormData();
    form.append("file", file);
    const targetId = selected.id;
    setBusy("upload");
    setNotice(null);
    try {
      const meta = await request<ItemImageMeta>(`/items/${targetId}/image`, {
        method: "POST",
        body: form,
      });
      // 上传成功即"替换"：服务端会删掉旧文件，所以这里必须重新取图
      setImageVersion((value) => value + 1);
      setNotice({
        tone: "info",
        text: `图片已保存：${meta.width}×${meta.height}，${Math.round(meta.byte_size / 1024)} KiB`,
      });
      await refreshOne(targetId);
    } catch (error) {
      reportError(error, "image");
    } finally {
      setBusy(null);
    }
  }

  async function handleDeleteImage() {
    if (!selected) {
      return;
    }
    const targetId = selected.id;
    setBusy("delete-image");
    setNotice(null);
    try {
      await request<void>(`/items/${targetId}/image`, { method: "DELETE" });
      setImageVersion((value) => value + 1);
      setConfirm(null);
      setNotice({ tone: "info", text: "图片已删除" });
      await refreshOne(targetId);
    } catch (error) {
      reportError(error, "image");
    } finally {
      setBusy(null);
    }
  }

  async function handleDeleteItem() {
    if (!selected) {
      return;
    }
    const targetId = selected.id;
    const remaining = items.filter((item) => item.id !== targetId);
    setBusy("delete-item");
    setNotice(null);
    try {
      await request<void>(`/items/${targetId}`, { method: "DELETE" });
      setPage((previous) =>
        previous
          ? {
              owner: previous.owner,
              items: previous.items.filter((item) => item.id !== targetId),
              total: Math.max(0, previous.total - 1),
            }
          : previous,
      );
      setSelectedId(remaining[0]?.id ?? null);
      setEditing(false);
      setConfirm(null);
      setNotice({ tone: "info", text: "衣物已删除" });
    } catch (error) {
      reportError(error, "item");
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
        <p className="mt-3 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          这不代表你未登录 —— 只是这个页面现在问不到服务器。
          后端启动后点重试即可，不需要重新输密码。
        </p>
        <div className="mt-5 flex flex-wrap gap-2">
          <button type="button" onClick={() => void retry()} className={BUTTON_PRIMARY}>
            重试连接
          </button>
          <Link href="/login" className={BUTTON_GHOST}>
            去登录页
          </Link>
        </div>
      </div>
    );
  }

  if (status === "anonymous") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">需要先登录</h1>
        <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          衣柜按账号隔离：不登录看不到、也改不了任何衣物。
        </p>
        <Link href="/login" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
          去登录 / 注册
        </Link>
      </div>
    );
  }

  return (
    <div className="wm-page wm-page-wardrobe mx-auto w-full px-5 pb-16">
      <PageIntro kind="wardrobe">
        <div>
          <h1 className="text-2xl font-medium tracking-tight sm:text-3xl">我的衣柜</h1>
          <p className="mt-1.5 text-[13px] text-stone-500 dark:text-stone-400">
            共 {total} 件
            {loadedOnce && total > items.length ? ` · 已加载 ${items.length} 件` : null}
            {filtering && items.length > 0 ? ` · 筛选出 ${filtered.length} 件` : null}
            {me?.display_name ? ` · ${me.display_name}` : me?.email ? ` · ${me.email}` : null}
          </p>
        </div>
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

      <div className="wm-wardrobe-layout mt-6 grid gap-5 lg:grid-cols-[minmax(0,360px)_minmax(0,1fr)]">
        {/* 左：新增 + 列表 */}
        <div
          className={[
            "wm-wardrobe-sidebar space-y-5",
            items.length === 0 ? "wm-sidebar-empty" : "",
          ].join(" ")}
        >
          <details className="wm-add-drawer">
            <summary>＋ 添加新衣物 <span>照片 · 文字 · 手动</span></summary>
            <div className="space-y-4 pt-4">
              <ItemDraftPanel onCreated={registerCreated} />

              <form
                onSubmit={handleCreate}
                className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
              >
                <h2 className="text-[13px] font-medium">添加衣物</h2>
                <div className="mt-3 space-y-2.5">
                  <input
                    value={name}
                    onChange={(event) => setName(event.target.value)}
                    maxLength={120}
                    placeholder="名称，如：白色牛津纺衬衫"
                    className={FIELD}
                    aria-label="衣物名称"
                  />
                  <div className="flex gap-2">
                    <select
                      value={category}
                      onChange={(event) => setCategory(event.target.value as ItemCategory)}
                      className={FIELD}
                      aria-label="类别"
                    >
                      {ITEM_CATEGORIES.map((entry) => (
                        <option key={entry.value} value={entry.value}>
                          {entry.label}
                        </option>
                      ))}
                    </select>
                    <input
                      value={color}
                      onChange={(event) => setColor(event.target.value)}
                      maxLength={32}
                      placeholder="颜色（可选）"
                      className={FIELD}
                      aria-label="颜色"
                    />
                  </div>
                </div>
                <button type="submit" disabled={busy !== null} className={`mt-3 w-full ${BUTTON_PRIMARY}`}>
                  {busy === "create" ? "添加中…" : "添加"}
                </button>
              </form>
            </div>
          </details>

          <section
            aria-label="衣物列表"
            className="rounded-xl border border-stone-200 bg-white dark:border-stone-800 dark:bg-stone-900/60"
          >
            <div className="flex items-center justify-between border-b border-stone-100 px-4 py-2.5 dark:border-stone-800">
              <h2 className="text-[13px] font-medium">衣物</h2>
              <button
                type="button"
                onClick={() => void loadFirst()}
                disabled={refreshing}
                className="text-[12px] text-stone-500 hover:text-stone-800 disabled:opacity-50 dark:text-stone-400 dark:hover:text-stone-200"
              >
                {refreshing ? "刷新中…" : "刷新"}
              </button>
            </div>

            {items.length > 0 ? (
              <div className="wm-filter-bar">
                <input
                  value={query}
                  onChange={(event) => updateFilter(event.target.value, categoryFilter)}
                  maxLength={60}
                  placeholder="搜索名称、颜色或类别"
                  aria-label="在已加载的衣物中搜索"
                  className={FIELD}
                />
                <div className="wm-filter-chips" role="group" aria-label="按类别筛选">
                  <button
                    type="button"
                    aria-pressed={categoryFilter === "all"}
                    onClick={() => updateFilter(query, "all")}
                  >
                    全部
                  </button>
                  {categoriesInUse.map((entry) => (
                    <button
                      key={entry.value}
                      type="button"
                      aria-pressed={categoryFilter === entry.value}
                      onClick={() =>
                        updateFilter(query, categoryFilter === entry.value ? "all" : entry.value)
                      }
                    >
                      {entry.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            {!loadedOnce ? (
              <p className="px-4 py-6 text-[12px] text-stone-400">加载中…</p>
            ) : items.length === 0 ? (
              <p className="px-4 py-6 text-[12px] leading-6 text-stone-500 dark:text-stone-400">
                衣柜还是空的。用上面的「添加新衣物」放入第一件。
              </p>
            ) : filtered.length === 0 ? (
              <div className="px-4 py-6 text-[12px] leading-6 text-stone-500 dark:text-stone-400">
                <p>没有符合筛选条件的衣物。</p>
                <button
                  type="button"
                  onClick={() => updateFilter("", "all")}
                  className="mt-2 underline underline-offset-2"
                >
                  清除筛选
                </button>
              </div>
            ) : (
              <ul className="divide-y divide-stone-100 dark:divide-stone-800">
                {filtered.map((item) => (
                  <li key={item.id}>
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedId(item.id);
                        setEditing(false);
                        setConfirm(null);
                      }}
                      aria-current={item.id === selectedId ? "true" : undefined}
                      className={[
                        "flex w-full items-center justify-between gap-3 px-4 py-2.5 text-left transition-colors",
                        item.id === selectedId
                          ? "bg-stone-100 dark:bg-stone-800/70"
                          : "hover:bg-stone-50 dark:hover:bg-stone-800/40",
                      ].join(" ")}
                    >
                      <GarmentIcon category={item.category} />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[13px]">{item.name}</span>
                        <span className="mt-0.5 block text-[11px] text-stone-400">
                          {categoryLabel(item.category)}
                          {item.color ? ` · ${item.color}` : null} · {isoDate(item.created_at)}
                        </span>
                      </span>
                      <span
                        className={[
                          "shrink-0 rounded-full px-2 py-0.5 text-[10px]",
                          item.image_ref
                            ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-400"
                            : "bg-stone-100 text-stone-500 dark:bg-stone-800 dark:text-stone-400",
                        ].join(" ")}
                      >
                        {item.image_ref ? "有图" : "无图"}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}

            {hasMore ? (
              <div className="border-t border-stone-100 px-4 py-2.5 dark:border-stone-800">
                <button
                  type="button"
                  onClick={() => void handleLoadMore()}
                  disabled={loadingMore || refreshing}
                  className="w-full rounded-lg border border-stone-300 px-3 py-2 text-[12px] text-stone-700 transition-colors hover:bg-stone-50 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
                >
                  {loadingMore
                    ? "加载中…"
                    : `加载更多（还有 ${Math.max(0, total - items.length)} 件）`}
                </button>
              </div>
            ) : items.length > 0 ? (
              <p className="border-t border-stone-100 px-4 py-2 text-center text-[11px] text-stone-400 dark:border-stone-800">
                已全部加载（{items.length} 件）
              </p>
            ) : null}
          </section>

          {items.length > 0 ? <WardrobeInsights items={items} total={total} /> : null}
        </div>

        {/* 右：详情 / 编辑 / 图片 */}
        <section
          aria-label="衣物详情"
          className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60 sm:p-5"
        >
          {selected ? (
            editing ? (
              <ItemEditor
                key={selected.id}
                item={selected}
                pending={busy === "edit"}
                onSave={(patch) => void handleSaveEdit(patch)}
                onCancel={() => setEditing(false)}
              />
            ) : (
              <div className="grid gap-5 sm:grid-cols-[minmax(0,260px)_minmax(0,1fr)]">
                <div>
                  <ItemImage
                    // 换一件衣物就换一个实例：blob: URL 在卸载时被 revoke，
                    // 复用实例会把"已失效的 URL"重新渲染出来（表现为图片裂开）
                    key={`${ownerKey}:${selected.id}`}
                    owner={ownerKey}
                    itemId={selected.id}
                    hasImage={selected.image_ref !== null}
                    version={imageVersion}
                  />
                  <label
                    className={[
                      "mt-3 block cursor-pointer rounded-lg border border-dashed border-stone-300 px-3 py-2 text-center text-[12px] text-stone-600 transition-colors hover:bg-stone-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800",
                      busy !== null ? "pointer-events-none opacity-50" : "",
                    ].join(" ")}
                  >
                    {busy === "upload" ? "上传中…" : selected.image_ref ? "替换图片" : "上传图片"}
                    <input
                      type="file"
                      accept="image/jpeg,image/png"
                      className="sr-only"
                      disabled={busy !== null}
                      onChange={(event) => {
                        const file = event.target.files?.[0];
                        // 清空 value：否则连续选同一个文件不会触发 change
                        event.target.value = "";
                        if (file) {
                          void handleUpload(file);
                        }
                      }}
                    />
                  </label>
                  <p className="mt-2 text-[11px] leading-5 text-stone-400">
                    JPEG / PNG，最大 5 MiB；上传后服务端会重编码并移除元数据。
                  </p>
                </div>

                <div className="min-w-0">
                  <h2 className="truncate text-[17px] font-medium tracking-tight">{selected.name}</h2>
                  <dl className="mt-3 grid grid-cols-[64px_minmax(0,1fr)] gap-y-1.5 text-[12px]">
                    <dt className="text-stone-400">类别</dt>
                    <dd>{categoryLabel(selected.category)}</dd>
                    <dt className="text-stone-400">颜色</dt>
                    <dd>{selected.color ?? "—"}</dd>
                    <dt className="text-stone-400">季节 / 厚薄</dt>
                    <dd>
                      {[
                        selected.season ? seasonLabel(selected.season) : null,
                        selected.thickness ? thicknessLabel(selected.thickness) : null,
                      ]
                        .filter(Boolean)
                        .join(" · ") || "—"}
                    </dd>
                    <dt className="text-stone-400">材质</dt>
                    <dd>{selected.material ?? "—"}</dd>
                    <dt className="text-stone-400">场合</dt>
                    <dd>{selected.occasion ? occasionLabel(selected.occasion) : "—"}</dd>
                    <dt className="text-stone-400">品牌 / 尺码</dt>
                    <dd>
                      {[selected.brand, selected.size].filter(Boolean).join(" · ") || "—"}
                    </dd>
                    <dt className="text-stone-400">加入时间</dt>
                    <dd>{isoDate(selected.created_at)}</dd>
                    <dt className="text-stone-400">图片</dt>
                    <dd>{selected.image_ref ? "已上传（仅本人可读）" : "未上传"}</dd>
                  </dl>

                  <div className="mt-5 flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        setEditing(true);
                        setConfirm(null);
                      }}
                      disabled={busy !== null}
                      className={BUTTON_GHOST}
                    >
                      编辑
                    </button>

                    {confirm === "image" ? (
                      <span className="wm-confirm">
                        <span>删除这张图片？</span>
                        <button
                          type="button"
                          onClick={() => void handleDeleteImage()}
                          disabled={busy !== null}
                          className={BUTTON_DANGER}
                        >
                          {busy === "delete-image" ? "删除中…" : "确认删除"}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirm(null)}
                          disabled={busy !== null}
                          className={BUTTON_GHOST}
                        >
                          取消
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        onClick={() => setConfirm("image")}
                        disabled={busy !== null || !selected.image_ref}
                        className={BUTTON_GHOST}
                      >
                        删除图片
                      </button>
                    )}

                    {confirm === "item" ? (
                      <span className="wm-confirm">
                        <span>删除「{selected.name}」？不可恢复。</span>
                        <button
                          type="button"
                          onClick={() => void handleDeleteItem()}
                          disabled={busy !== null}
                          className={BUTTON_DANGER}
                        >
                          {busy === "delete-item" ? "删除中…" : "确认删除"}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirm(null)}
                          disabled={busy !== null}
                          className={BUTTON_GHOST}
                        >
                          取消
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        onClick={() => setConfirm("item")}
                        disabled={busy !== null}
                        className={BUTTON_DANGER}
                      >
                        删除衣物
                      </button>
                    )}
                  </div>

                  <p className="mt-5 rounded-lg border border-dashed border-stone-200 px-3 py-2 text-[11px] leading-5 text-stone-400 dark:border-stone-700">
                    图片通过本人授权接口读取，存储目录不对外公开；页面里不会出现服务器路径或文件名。
                  </p>
                </div>
              </div>
            )
          ) : (
            <div className="wm-empty">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M9 6a3 3 0 1 1 4 2.8V11l8 5.4a1.5 1.5 0 0 1-.8 2.7H3.8a1.5 1.5 0 0 1-.8-2.7L12 11" />
              </svg>
              <strong>{items.length === 0 ? "衣柜还是空的" : "还没有选中衣物"}</strong>
              <p>
                {items.length === 0
                  ? "用左边的「添加新衣物」放入第一件：可以传照片识别，也可以直接填名称。"
                  : "在左侧列表里点一件衣物，这里会显示它的图片与详情。"}
              </p>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
