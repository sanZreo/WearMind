"use client";

/**
 * 购物平台好物筛选与推荐面板（Phase 21）。
 *
 * 两种用法共用一个组件：
 * - 传入 `items`（来自搭配候选）：调用 `POST /shopping/outfit`，为每件衣物找同款/同类；
 * - 不传 `items`（`/shopping` 独立页）：调用 `POST /shopping/search`，按条件浏览好物。
 *
 * 三条原则：
 * 1. **数据来源必须如实展示**：`data_source` 与 `disclaimer` 来自服务端，原样展示，
 *    不在前端改写成"真实平台实时价格"。接入联盟接口后 `data_source=affiliate_api`，
 *    此时按钮文案从"搜同款"改成"查看商品" —— 链接是具体商品页，不是搜索结果页。
 * 2. **外链安全**：商品链接只由服务端校验为 https；这里固定
 *    `target="_blank" rel="noopener noreferrer nofollow"`，且新窗口拿不到本站引用。
 * 3. **筛选有边界**：价格是整数分、区间必须合法；不合法时在本地拦下并提示，
 *    不发请求；风格/平台选项全部来自 `/shopping/meta`，不在前端硬编码。
 *    类别是唯一的例外：它属于衣物本身的分类（`ITEM_CATEGORIES`），与购物平台无关，
 *    所以不随 Provider 变化。
 *
 * 响应里的 `notes`（某个平台没查成、部分商品因缺链接被跳过……）**必须展示**：
 * 静默少给结果，用户只会以为"这个平台没有货"。
 */

import { useEffect, useMemo, useRef, useState } from "react";

import { GarmentIcon } from "@/components/garment-icon";
import {
  ApiError,
  ITEM_CATEGORIES,
  NetworkError,
  addShoppingFavorite,
  categoryLabel,
  fetchShoppingFavorites,
  fetchShoppingMeta,
  getShoppingPreferences,
  recommendShoppingOutfit,
  removeShoppingFavorite,
  saveShoppingPreferences,
  searchShopping,
  type ItemCategory,
  type ShoppingFavorite,
  type ShoppingMeta,
  type ShoppingOutfitItem,
  type ShoppingOutfitResult,
  type ShoppingPreferences,
  type ShoppingProduct,
  type ShoppingSearchResult,
  type ShoppingSort,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-[12px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

/** 人民币元输入 → 分；空串 = 不限（null），非法输入返回 undefined。 */
function parseYuan(raw: string): number | null | undefined {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isFinite(value) || value < 0) return undefined;
  return Math.round(value * 100);
}

function centsToInput(cents: number | null): string {
  if (cents === null) return "";
  return cents % 100 === 0 ? String(cents / 100) : (cents / 100).toFixed(2);
}

function formatPrice(cents: number): string {
  const yuan = cents / 100;
  return Number.isInteger(yuan) ? `¥${yuan}` : `¥${yuan.toFixed(2)}`;
}

function priceKey(minCents: number | null, maxCents: number | null): string {
  return `${minCents ?? ""}:${maxCents ?? ""}`;
}

type PrefsNotice = { tone: "error" | "info"; text: string };

/** 后端聚合真实平台时返回的 `data_source`。 */
const REAL_DATA_SOURCE = "affiliate_api";

function isRealData(dataSource: string | null | undefined): boolean {
  return dataSource === REAL_DATA_SOURCE;
}

function dataSourceLabel(dataSource: string | null | undefined): string | null {
  if (!dataSource) return null;
  if (dataSource === REAL_DATA_SOURCE) return "真实商品数据：由已接入的购物平台实时返回";
  if (dataSource === "not_configured") return "尚未接入任何购物平台";
  return "示例数据：非真实库存，仅用于演示";
}

function ProductCard({
  product,
  realData,
  favorite = false,
  favoriteBusy = false,
  onToggleFavorite,
}: {
  product: ShoppingProduct;
  realData: boolean;
  favorite?: boolean;
  favoriteBusy?: boolean;
  onToggleFavorite?: () => void;
}) {
  // 图片加载失败（CDN 挂了、地址失效）就退回品类图标，而不是留一块空白。
  const [imageFailed, setImageFailed] = useState(false);
  const showImage = Boolean(product.image_url) && !imageFailed;
  return (
    <article className="flex flex-col rounded-xl border border-stone-200 bg-white p-3 dark:border-stone-800 dark:bg-stone-900/60">
      {showImage ? (
        // eslint-disable-next-line @next/next/no-img-element -- 商品图来自各平台自己的 CDN，域名无法预先枚举，next/image 的 remotePatterns 覆盖不到
        <img
          src={product.image_url ?? ""}
          alt={product.title}
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={() => setImageFailed(true)}
          className="mb-2.5 h-40 w-full rounded-lg bg-stone-100 object-cover dark:bg-stone-800"
        />
      ) : null}
      <div className="flex items-start gap-2.5">
        {showImage ? null : (
          <span className="flex h-14 w-11 shrink-0 items-center justify-center rounded-lg bg-stone-100 dark:bg-stone-800">
            <GarmentIcon category={product.category} />
          </span>
        )}
        <div className="min-w-0 flex-1">
          <div className="flex items-center justify-between gap-2 text-[11px] text-stone-500 dark:text-stone-400">
            <span className="shrink-0 rounded-full bg-stone-100 px-2 py-0.5 text-stone-700 dark:bg-stone-800 dark:text-stone-300">
              {product.platform_name}
            </span>
            <span className="truncate">{product.shop}</span>
          </div>
          <h4 className="mt-1.5 text-[13px] leading-5 font-medium text-stone-900 dark:text-stone-100">
            {product.title}
          </h4>
          <p className="mt-1 text-[11px] text-stone-500 dark:text-stone-400">
            {categoryLabel(product.category)}
            {product.color ? ` · ${product.color}` : ""}
          </p>
        </div>
      </div>
      {product.styles.length > 0 ? (
        <ul className="mt-2 flex flex-wrap gap-1">
          {product.styles.map((style) => (
            <li
              key={style.id}
              className="rounded-full border border-stone-200 px-1.5 py-0.5 text-[10px] text-stone-500 dark:border-stone-700 dark:text-stone-400"
            >
              {style.label}
            </li>
          ))}
        </ul>
      ) : null}
      <div className="mt-auto flex items-end justify-between gap-2 pt-3">
        <div className="min-w-0">
          <p className="text-[15px] font-semibold text-stone-900 dark:text-stone-100">
            {formatPrice(product.price_cents)}
          </p>
          {product.reason ? (
            <p className="mt-0.5 text-[11px] leading-4 text-stone-500 dark:text-stone-400">
              {product.reason}
            </p>
          ) : null}
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          <a
            href={product.url}
            target="_blank"
            rel="noopener noreferrer nofollow"
            aria-label={
              realData
                ? `在${product.platform_name}打开${product.title}`
                : `去${product.platform_name}搜索${product.title}`
            }
            className="shrink-0 rounded-lg border border-stone-300 px-2.5 py-1.5 text-[11px] text-stone-700 transition-colors hover:bg-stone-100 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
          >
            {realData ? `去${product.platform_name}查看商品 ↗` : `去${product.platform_name}搜同款 ↗`}
          </a>
          {onToggleFavorite ? (
            <button
              type="button"
              onClick={onToggleFavorite}
              disabled={favoriteBusy}
              aria-pressed={favorite}
              title={favorite ? "点击取消收藏" : "收藏到我的收藏"}
              className="text-[11px] text-stone-500 underline underline-offset-2 transition-colors hover:text-stone-800 disabled:opacity-50 dark:text-stone-400 dark:hover:text-stone-200"
            >
              {favoriteBusy ? "处理中…" : favorite ? "★ 已收藏" : "☆ 收藏"}
            </button>
          ) : null}
        </div>
      </div>
    </article>
  );
}

function describeFavoriteError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.isUnauthorized) return "登录已失效，请重新登录";
    return error.userMessageFor("shopping");
  }
  if (error instanceof NetworkError) return "无法连接后端服务，请确认本地 API 已启动";
  return "收藏操作未完成，请稍后重试";
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.isUnauthorized) return "登录已失效，请重新登录";
    if (error.status === 429) return "查询太频繁，请稍后再试";
    return error.userMessageFor("shopping");
  }
  if (error instanceof NetworkError) {
    return "无法连接后端服务，请确认本地 API 已启动";
  }
  return "查询未完成，请稍后重试";
}

export function ShoppingExplorer({
  items,
  compact = false,
}: {
  items?: ShoppingOutfitItem[];
  compact?: boolean;
}) {
  const itemsKey = useMemo(() => {
    if (!items || items.length === 0) return "";
    return JSON.stringify(
      items.map((item) => ({
        name: item.name,
        category: item.category,
        color: item.color ?? null,
      })),
    );
  }, [items]);
  const outfitMode = itemsKey !== "";

  const [metaAttempt, setMetaAttempt] = useState(0);
  const [metaStatus, setMetaStatus] = useState<"loading" | "ready" | "error">("loading");
  const [meta, setMeta] = useState<ShoppingMeta | null>(null);
  const [metaError, setMetaError] = useState<string | null>(null);

  const [minYuan, setMinYuan] = useState("");
  const [maxYuan, setMaxYuan] = useState("");
  const [style, setStyle] = useState("");
  const [platform, setPlatform] = useState("");
  const [sort, setSort] = useState<ShoppingSort>("relevance");
  const [keyword, setKeyword] = useState("");
  // 类别只在浏览模式有意义：同款推荐的类别来自搭配里的每件衣物。
  const [category, setCategory] = useState<ItemCategory | "">("");

  const [prefsReady, setPrefsReady] = useState(false);
  const [savedPrefs, setSavedPrefs] = useState<ShoppingPreferences | null>(null);
  const prefsLoadedRef = useRef(false);
  const [savingPrefs, setSavingPrefs] = useState(false);
  const [prefsNotice, setPrefsNotice] = useState<PrefsNotice | null>(null);

  const [searchResult, setSearchResult] = useState<ShoppingSearchResult | null>(null);
  const [outfitResult, setOutfitResult] = useState<ShoppingOutfitResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [resultError, setResultError] = useState<string | null>(null);
  const [reloadAttempt, setReloadAttempt] = useState(0);

  // 收藏按账号保存：游客（例如未登录的全服装搭配）不显示收藏入口，也不发请求。
  const { status } = useAuth();
  const canFavorite = status === "authenticated";
  const [favorites, setFavorites] = useState<ShoppingFavorite[] | null>(null);
  const [favoritesOpen, setFavoritesOpen] = useState(false);
  const [favoriteBusyId, setFavoriteBusyId] = useState<string | null>(null);
  const [favoriteError, setFavoriteError] = useState<string | null>(null);
  const favoriteIds = useMemo(
    () => new Set((favorites ?? []).map((entry) => entry.offer_id)),
    [favorites],
  );

  useEffect(() => {
    if (!canFavorite || meta?.enabled !== true) return;
    const controller = new AbortController();
    fetchShoppingFavorites(controller.signal).then(
      (data) => {
        if (!controller.signal.aborted) setFavorites(data.items);
      },
      () => {
        if (controller.signal.aborted) return;
        // 收藏读取失败不影响搜索 / 同款推荐
        setFavorites([]);
        setFavoriteError("收藏读取失败，可稍后刷新重试");
      },
    );
    return () => controller.abort();
  }, [canFavorite, meta?.enabled]);

  async function toggleFavorite(product: ShoppingProduct) {
    if (!canFavorite || favoriteBusyId !== null) return;
    setFavoriteBusyId(product.offer_id);
    setFavoriteError(null);
    try {
      if (favoriteIds.has(product.offer_id)) {
        await removeShoppingFavorite(product.offer_id);
        setFavorites((previous) =>
          (previous ?? []).filter((entry) => entry.offer_id !== product.offer_id),
        );
      } else {
        await addShoppingFavorite(product);
        // 重新拉取一次：新收藏的「同类更低价」提示由服务端算好后一起回来。
        const data = await fetchShoppingFavorites();
        setFavorites(data.items);
      }
    } catch (error) {
      setFavoriteError(describeFavoriteError(error));
    } finally {
      setFavoriteBusyId(null);
    }
  }

  async function removeFavoriteById(offerId: string) {
    if (favoriteBusyId !== null) return;
    setFavoriteBusyId(offerId);
    setFavoriteError(null);
    try {
      await removeShoppingFavorite(offerId);
      setFavorites((previous) =>
        (previous ?? []).filter((entry) => entry.offer_id !== offerId),
      );
    } catch (error) {
      setFavoriteError(describeFavoriteError(error));
    } finally {
      setFavoriteBusyId(null);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    fetchShoppingMeta(controller.signal).then(
      (data) => {
        if (controller.signal.aborted) return;
        setMeta(data);
        setMetaStatus("ready");
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        setMetaStatus("error");
        setMetaError(describeError(error));
      },
    );
    return () => controller.abort();
  }, [metaAttempt]);

  // 偏好只在启用后加载一次，并作为筛选器的初始值；用户之后的手动修改不会被覆盖。
  useEffect(() => {
    if (meta?.enabled !== true || prefsLoadedRef.current) return;
    prefsLoadedRef.current = true;
    const controller = new AbortController();
    getShoppingPreferences(controller.signal).then(
      (prefs) => {
        if (controller.signal.aborted) return;
        setSavedPrefs(prefs);
        setMinYuan(centsToInput(prefs.min_price_cents));
        setMaxYuan(centsToInput(prefs.max_price_cents));
        setStyle(prefs.style ?? "");
        setPlatform(prefs.platform ?? "");
        setPrefsReady(true);
      },
      () => {
        if (controller.signal.aborted) return;
        // 偏好读取失败不影响搜索：按"没有保存过偏好"继续
        setPrefsReady(true);
      },
    );
    return () => controller.abort();
  }, [meta?.enabled]);

  const minCents = parseYuan(minYuan);
  const maxCents = parseYuan(maxYuan);
  const priceInvalid = minCents === undefined || maxCents === undefined;
  const rangeInverted =
    !priceInvalid &&
    minCents !== null &&
    maxCents !== null &&
    minCents !== undefined &&
    maxCents !== undefined &&
    minCents > maxCents;
  const priceError = priceInvalid
    ? "价格请输入不小于 0 的数字"
    : rangeInverted
      ? "最低价不能高于最高价"
      : null;

  const activePresetId = useMemo(() => {
    if (!meta || priceInvalid || rangeInverted) return "custom";
    const current = priceKey(minCents ?? null, maxCents ?? null);
    const matched = meta.price_presets.find(
      (preset) => priceKey(preset.min_price_cents, preset.max_price_cents) === current,
    );
    return matched?.id ?? (current === ":" ? "any" : "custom");
  }, [meta, minCents, maxCents, priceInvalid, rangeInverted]);

  const currentPrefsKey = JSON.stringify({
    min: priceInvalid || rangeInverted ? null : (minCents ?? null),
    max: priceInvalid || rangeInverted ? null : (maxCents ?? null),
    style,
    platform,
  });
  const savedPrefsKey = savedPrefs
    ? JSON.stringify({
        min: savedPrefs.min_price_cents,
        max: savedPrefs.max_price_cents,
        style: savedPrefs.style ?? "",
        platform: savedPrefs.platform ?? "",
      })
    : "";
  const prefsDirty = prefsReady && !priceError && currentPrefsKey !== savedPrefsKey;

  // 筛选条件 / 搭配单品变化时查询；250ms 防抖只在依赖变化后触发，旧请求立即 abort。
  useEffect(() => {
    if (meta?.enabled !== true || !prefsReady) return;
    // 价格区间非法时不发请求；界面按 `priceError` 直接提示，不在这里 setState
    // （同步 setState 在 effect 里会触发 React 的级联渲染告警）。
    if (priceError) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setLoading(true);
      setResultError(null);
      const filters = {
        style: style || undefined,
        platform: platform || undefined,
        min_price_cents: minCents ?? undefined,
        max_price_cents: maxCents ?? undefined,
        sort,
      };
      if (itemsKey) {
        const pieces = JSON.parse(itemsKey) as ShoppingOutfitItem[];
        recommendShoppingOutfit(
          { items: pieces, ...filters, per_category: compact ? 2 : 3 },
          controller.signal,
        ).then(
          (data) => {
            if (controller.signal.aborted) return;
            setOutfitResult(data);
            setSearchResult(null);
            setLoading(false);
          },
          (error: unknown) => {
            if (controller.signal.aborted) return;
            setResultError(describeError(error));
            setLoading(false);
          },
        );
      } else {
        searchShopping(
          {
            keyword: keyword.trim() || undefined,
            category: category || undefined,
            ...filters,
            limit: Math.min(12, meta.max_limit),
          },
          controller.signal,
        ).then(
          (data) => {
            if (controller.signal.aborted) return;
            setSearchResult(data);
            setOutfitResult(null);
            setLoading(false);
          },
          (error: unknown) => {
            if (controller.signal.aborted) return;
            setResultError(describeError(error));
            setLoading(false);
          },
        );
      }
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
    // itemsKey 已序列化全部搭配单品；其它依赖均为原始值
  }, [
    meta?.enabled,
    meta?.max_limit,
    prefsReady,
    priceError,
    minCents,
    maxCents,
    style,
    platform,
    sort,
    keyword,
    category,
    itemsKey,
    compact,
    reloadAttempt,
  ]);

  async function savePrefs() {
    if (savingPrefs || priceError) return;
    setSavingPrefs(true);
    setPrefsNotice(null);
    try {
      const updated = await saveShoppingPreferences({
        min_price_cents: minCents ?? null,
        max_price_cents: maxCents ?? null,
        style: style || null,
        platform: platform || null,
      });
      setSavedPrefs(updated);
      setPrefsNotice({ tone: "info", text: "已保存为默认购物偏好" });
    } catch (error) {
      setPrefsNotice({ tone: "error", text: describeError(error) });
    } finally {
      setSavingPrefs(false);
    }
  }

  const activeResult = outfitMode ? outfitResult : searchResult;
  const disclaimer = outfitMode
    ? outfitResult?.disclaimer
    : searchResult?.disclaimer ?? meta?.disclaimer;
  const dataSource = outfitMode
    ? outfitResult?.data_source
    : searchResult?.data_source ?? meta?.data_source;
  const realData = isRealData(dataSource);
  const sourceLabel = dataSourceLabel(dataSource);
  const notes = outfitMode ? outfitResult?.notes : searchResult?.notes;
  // 真实平台不支持"无条件浏览"：既没有关键词也没有类别时，后端会如实返回一条说明。
  // 在输入框旁提前讲清楚，省得用户先等一次空结果。
  const needsQueryHint =
    isRealData(meta?.data_source) && !outfitMode && !keyword.trim() && !category;

  return (
    <section
      aria-label={outfitMode ? "搭配好物推荐" : "好物搜索"}
      className="space-y-3 text-[12px] leading-5 text-stone-700 dark:text-stone-300"
    >
      {metaStatus === "loading" ? (
        <p role="status" className="text-stone-500 dark:text-stone-400">
          正在加载购物平台选项…
        </p>
      ) : null}

      {metaStatus === "error" ? (
        <div className="flex flex-wrap items-center gap-2 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700 dark:bg-red-500/10 dark:text-red-300">
          <span role="status">{metaError ?? "无法加载购物平台选项"}</span>
          <button
            type="button"
            onClick={() => {
              setMetaStatus("loading");
              setMetaError(null);
              setMetaAttempt((attempt) => attempt + 1);
            }}
            className="rounded-md border border-current px-2 py-0.5 text-[11px]"
          >
            重试
          </button>
        </div>
      ) : null}

      {meta && !meta.enabled ? (
        <p className="rounded-lg border border-stone-200 bg-stone-50 px-3 py-2 text-[12px] text-stone-600 dark:border-stone-800 dark:bg-stone-900/60 dark:text-stone-400">
          {meta.disclaimer || "购物平台好物推荐暂未开放。"}
        </p>
      ) : null}

      {meta?.enabled ? (
        <>
          {canFavorite ? (
            <div className="rounded-xl border border-stone-200 bg-white dark:border-stone-800 dark:bg-stone-900/60">
              <button
                type="button"
                onClick={() => setFavoritesOpen((open) => !open)}
                aria-expanded={favoritesOpen}
                className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-[12px] font-medium"
              >
                <span>我的收藏{favorites !== null ? `（${favorites.length}）` : ""}</span>
                <span className="text-[11px] font-normal text-stone-500 dark:text-stone-400">
                  {favoritesOpen ? "收起" : "展开"}
                </span>
              </button>
              {favoriteError ? (
                <p
                  role="status"
                  className="px-3 pb-2 text-[11px] text-red-600 dark:text-red-400"
                >
                  {favoriteError}
                </p>
              ) : null}
              {favoritesOpen ? (
                <div className="space-y-2 border-t border-stone-100 px-3 py-2.5 dark:border-stone-800">
                  {favorites === null ? (
                    <p className="text-[11px] text-stone-500 dark:text-stone-400">正在读取收藏…</p>
                  ) : null}
                  {favorites !== null && favorites.length === 0 ? (
                    <p className="text-[11px] text-stone-500 dark:text-stone-400">
                      还没有收藏。在商品卡片上点「☆ 收藏」就会出现在这里。
                    </p>
                  ) : null}
                  {favorites?.map((fav) => (
                    <article
                      key={fav.offer_id}
                      className="rounded-lg border border-stone-200 p-2.5 dark:border-stone-800"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <h4 className="truncate text-[12px] font-medium">{fav.title}</h4>
                          <p className="mt-0.5 text-[11px] text-stone-500 dark:text-stone-400">
                            {fav.platform_name} · {fav.shop} · 收藏价 {formatPrice(fav.price_cents)}
                          </p>
                        </div>
                        <div className="flex shrink-0 items-center gap-2 text-[11px]">
                          <a
                            href={fav.url}
                            target="_blank"
                            rel="noopener noreferrer nofollow"
                            className="underline underline-offset-2"
                          >
                            去平台 ↗
                          </a>
                          <button
                            type="button"
                            onClick={() => void removeFavoriteById(fav.offer_id)}
                            disabled={favoriteBusyId !== null}
                            className="text-stone-500 underline underline-offset-2 disabled:opacity-50 dark:text-stone-400"
                          >
                            {favoriteBusyId === fav.offer_id ? "移除中…" : "移除"}
                          </button>
                        </div>
                      </div>
                      {fav.price_alert ? (
                        <p className="mt-1.5 text-[11px] text-emerald-700 dark:text-emerald-400">
                          同类更低价：{formatPrice(fav.price_alert.best_price_cents)}（
                          {fav.price_alert.best_platform_name}），共{" "}
                          {fav.price_alert.cheaper_count} 件
                        </p>
                      ) : (
                        <p className="mt-1.5 text-[11px] text-stone-400">
                          暂无同类更低价提示
                        </p>
                      )}
                    </article>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
          <div className="space-y-3 rounded-xl border border-stone-200 bg-white p-3 dark:border-stone-800 dark:bg-stone-900/60">
            {!outfitMode ? (
              <label className="block">
                <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                  关键词（可选）
                </span>
                <input
                  className={FIELD}
                  value={keyword}
                  maxLength={60}
                  onChange={(event) => setKeyword(event.target.value)}
                  placeholder="例如：白色衬衫、风衣、通勤"
                  aria-label="关键词"
                />
                {needsQueryHint ? (
                  <span
                    role="status"
                    className="mt-1 block text-[11px] text-amber-700 dark:text-amber-300"
                  >
                    真实购物平台必须输入关键词或选择类别才能搜索。
                  </span>
                ) : null}
              </label>
            ) : null}

            <div>
              <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                价格区间（元）
              </span>
              <div className="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  aria-pressed={activePresetId === "any"}
                  onClick={() => {
                    setMinYuan("");
                    setMaxYuan("");
                  }}
                  className={[
                    "rounded-full border px-2.5 py-1 text-[11px] transition-colors",
                    activePresetId === "any"
                      ? "border-stone-900 bg-stone-900 text-stone-50 dark:border-stone-100 dark:bg-stone-100 dark:text-stone-900"
                      : "border-stone-300 text-stone-600 hover:bg-stone-100 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800",
                  ].join(" ")}
                >
                  不限
                </button>
                {meta.price_presets.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    aria-pressed={activePresetId === preset.id}
                    onClick={() => {
                      setMinYuan(centsToInput(preset.min_price_cents));
                      setMaxYuan(centsToInput(preset.max_price_cents));
                    }}
                    className={[
                      "rounded-full border px-2.5 py-1 text-[11px] transition-colors",
                      activePresetId === preset.id
                        ? "border-stone-900 bg-stone-900 text-stone-50 dark:border-stone-100 dark:bg-stone-100 dark:text-stone-900"
                        : "border-stone-300 text-stone-600 hover:bg-stone-100 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800",
                    ].join(" ")}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>
              <div className="mt-2 flex items-center gap-2">
                <label className="flex-1">
                  <span className="sr-only">最低价（元）</span>
                  <input
                    className={FIELD}
                    inputMode="decimal"
                    value={minYuan}
                    onChange={(event) => setMinYuan(event.target.value)}
                    placeholder="最低价"
                    aria-label="最低价（元）"
                  />
                </label>
                <span aria-hidden="true" className="text-stone-400">
                  –
                </span>
                <label className="flex-1">
                  <span className="sr-only">最高价（元）</span>
                  <input
                    className={FIELD}
                    inputMode="decimal"
                    value={maxYuan}
                    onChange={(event) => setMaxYuan(event.target.value)}
                    placeholder="最高价"
                    aria-label="最高价（元）"
                  />
                </label>
              </div>
              {priceError ? (
                <p role="alert" className="mt-1 text-[11px] text-red-600 dark:text-red-400">
                  {priceError}
                </p>
              ) : null}
            </div>

            <div className={outfitMode ? "grid gap-2 sm:grid-cols-3" : "grid gap-2 sm:grid-cols-2 lg:grid-cols-4"}>
              {outfitMode ? null : (
                <label className="block">
                  <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                    类别
                  </span>
                  <select
                    className={FIELD}
                    value={category}
                    onChange={(event) => setCategory(event.target.value as ItemCategory | "")}
                    aria-label="类别"
                  >
                    <option value="">不限类别</option>
                    {ITEM_CATEGORIES.map((entry) => (
                      <option key={entry.value} value={entry.value}>
                        {entry.label}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <label className="block">
                <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                  风格
                </span>
                <select
                  className={FIELD}
                  value={style}
                  onChange={(event) => setStyle(event.target.value)}
                  aria-label="风格"
                >
                  <option value="">不限风格</option>
                  {meta.styles.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {entry.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block">
                <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                  购物平台
                </span>
                <select
                  className={FIELD}
                  value={platform}
                  onChange={(event) => setPlatform(event.target.value)}
                  aria-label="购物平台"
                >
                  <option value="">不限平台</option>
                  {meta.platforms.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {entry.name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block">
                <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
                  排序
                </span>
                <select
                  className={FIELD}
                  value={sort}
                  onChange={(event) => setSort(event.target.value as ShoppingSort)}
                  aria-label="排序"
                >
                  {meta.sorts.map((entry) => (
                    <option key={entry.value} value={entry.value}>
                      {entry.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                className={BUTTON_GHOST}
                disabled={!prefsDirty || savingPrefs || priceError !== null}
                onClick={() => void savePrefs()}
              >
                {savingPrefs ? "保存中…" : "保存为我的偏好"}
              </button>
              {prefsNotice ? (
                <span
                  role="status"
                  className={
                    prefsNotice.tone === "error"
                      ? "text-[11px] text-red-600 dark:text-red-400"
                      : "text-[11px] text-emerald-700 dark:text-emerald-300"
                  }
                >
                  {prefsNotice.text}
                </span>
              ) : null}
              {loading && !priceError ? (
                <span role="status" className="text-[11px] text-stone-500 dark:text-stone-400">
                  正在更新好物…
                </span>
              ) : null}
            </div>
          </div>

          {disclaimer ? (
            <p
              role="note"
              className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[11px] leading-5 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
            >
              {disclaimer}
            </p>
          ) : null}

          {sourceLabel ? (
            <p className="text-[11px] text-stone-500 dark:text-stone-400">{sourceLabel}</p>
          ) : null}

          {notes && notes.length > 0 ? (
            <ul
              role="status"
              className="space-y-1 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[11px] leading-5 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
            >
              {notes.map((note) => (
                <li key={note}>{note}</li>
              ))}
            </ul>
          ) : null}

          {resultError ? (
            <div className="flex flex-wrap items-center gap-2 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700 dark:bg-red-500/10 dark:text-red-300">
              <span role="status">{resultError}</span>
              <button
                type="button"
                onClick={() => setReloadAttempt((attempt) => attempt + 1)}
                className="rounded-md border border-current px-2 py-0.5 text-[11px]"
              >
                重试
              </button>
            </div>
          ) : null}

          {!priceError && activeResult ? (
            outfitMode && outfitResult ? (
              <div className="space-y-4">
                {outfitResult.groups.map((group, index) => (
                  <div key={`${group.category}-${index}`}>
                    <h3 className="text-[12px] font-medium text-stone-900 dark:text-stone-100">
                      为「{group.source_item_name}」找同款
                      <span className="ml-1.5 text-[11px] font-normal text-stone-500 dark:text-stone-400">
                        {categoryLabel(group.category)}
                        {group.color ? ` · ${group.color}` : ""}
                      </span>
                    </h3>
                    {group.note ? (
                      <p
                        role="status"
                        className="mt-1 text-[11px] leading-5 text-amber-700 dark:text-amber-300"
                      >
                        {group.note}
                      </p>
                    ) : null}
                    {group.offers.length > 0 ? (
                      <div className="mt-2 grid gap-2.5 sm:grid-cols-2">
                        {group.offers.map((offer) => (
                          <ProductCard
                            key={offer.offer_id}
                            product={offer}
                            realData={realData}
                            favorite={favoriteIds.has(offer.offer_id)}
                            favoriteBusy={favoriteBusyId === offer.offer_id}
                            onToggleFavorite={
                              canFavorite ? () => void toggleFavorite(offer) : undefined
                            }
                          />
                        ))}
                      </div>
                    ) : (
                      <p className="mt-1 text-[11px] text-stone-500 dark:text-stone-400">
                        暂无符合条件的商品。
                      </p>
                    )}
                  </div>
                ))}
              </div>
            ) : null
          ) : null}

          {!priceError && !outfitMode && searchResult ? (
            <div className="space-y-2">
              <p role="status" className="text-[11px] text-stone-500 dark:text-stone-400">
                共 {searchResult.total} 件{realData ? "好物" : "示例好物"}
                {searchResult.total > searchResult.items.length
                  ? `，当前展示前 ${searchResult.items.length} 件`
                  : ""}
              </p>
              {searchResult.items.length > 0 ? (
                <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                  {searchResult.items.map((product) => (
                    <ProductCard
                      key={product.offer_id}
                      product={product}
                      realData={realData}
                      favorite={favoriteIds.has(product.offer_id)}
                      favoriteBusy={favoriteBusyId === product.offer_id}
                      onToggleFavorite={
                        canFavorite ? () => void toggleFavorite(product) : undefined
                      }
                    />
                  ))}
                </div>
              ) : null}
              {/* 有 notes 时不重复说"没有符合条件的好物"：那可能是平台没查成，
                  而不是真的没有货 —— 让 notes 自己解释。 */}
              {searchResult.items.length === 0 && !(notes && notes.length > 0) ? (
                <p className="rounded-lg border border-dashed border-stone-300 px-3 py-4 text-[12px] text-stone-500 dark:border-stone-700 dark:text-stone-400">
                  没有符合条件的好物，试试放宽价格或切换风格 / 购物平台。
                </p>
              ) : null}
            </div>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
