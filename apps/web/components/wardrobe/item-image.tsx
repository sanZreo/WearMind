"use client";

/**
 * 经授权接口读取的衣物图片。
 *
 * 为什么不能用 `<img src="http://localhost:8000/api/v1/items/1/image">`：
 *
 * - Cookie 是 `SameSite=Lax`：同站点（SameSite 只看可注册域，不看端口）时
 *   `<img>` 确实能带上；但一旦前端与 API 部署在**不同站点**，子资源请求就不会
 *   带它，图片会静默变成 401 —— 而 `fetch(credentials: "include")` 两种部署一致；
 * - 把 API 地址写进 DOM 的 `src`，等于把内部结构暴露给页面上的任何脚本。
 *
 * 所以统一走 `fetch(credentials: "include")` 拿 Blob，再生成 `blob:` URL。
 * 卸载或换图时 `revokeObjectURL`，避免把图片一直留在内存里。
 *
 * ## 状态是"算"出来的，不是 effect 里"设"进去的
 *
 * `loading` / `ready` / `empty` / `error` 全部由"当前请求的 key 是否等于已完成
 * 的那次"推导。effect 只负责发请求、把结果写进 `done`，不再同步 `setState` ——
 * 同步设置会多渲染一轮，也容易在切图时闪回上一张。
 */

import { useEffect, useState } from "react";

import { ApiError, fetchImage } from "@/lib/api";

type Result =
  | { key: string; kind: "ready"; url: string }
  | { key: string; kind: "empty" }
  | { key: string; kind: "error" }
  | null;

export function ItemImage({
  owner,
  itemId,
  hasImage,
  version,
}: {
  /**
   * 账号标识（`/auth/me` 的 `public_id`）。
   *
   * 必须参与 key：不同账号的 `item_id` 是各自自增的，A 的 1 号和 B 的 1 号
   * 会撞车。若只按 `itemId` 判断"要不要重新取图"，换账号后同一个 id 的实例
   * 会被复用，**上一个账号的 blob 会留在屏幕上**。
   */
  owner: string;
  itemId: number;
  /** 后端 `image_ref` 是否为 null —— 为 null 时连请求都不发。 */
  hasImage: boolean;
  /** 上传/删除后自增，用来强制重新取图（URL 不参与比对，必须显式触发）。 */
  version: number;
}) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<Result>(null);

  const key = `${owner}:${itemId}:${version}:${attempt}`;

  useEffect(() => {
    if (!hasImage) {
      return;
    }

    const controller = new AbortController();
    let objectUrl: string | null = null;
    let live = true;

    void fetchImage(itemId, controller.signal).then(
      (blob) => {
        // 请求已被取消/组件已卸载：**不要**创建 URL，否则没人能 revoke 它
        if (!live) {
          return;
        }
        objectUrl = URL.createObjectURL(blob);
        setResult({ key, kind: "ready", url: objectUrl });
      },
      (error: unknown) => {
        if (!live || controller.signal.aborted) {
          return;
        }
        // 404 = 图片被删了 / 不是我的衣服：两者对界面都是"没有图"，不是故障
        const missing = error instanceof ApiError && error.status === 404;
        setResult({ key, kind: missing ? "empty" : "error" });
      },
    );

    return () => {
      live = false;
      controller.abort();
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
    };
    // `owner` 在依赖里是刻意的：换账号必须重挂载并重新取图
  }, [owner, itemId, hasImage, key]);

  const current = result?.key === key ? result : null;
  const state = !hasImage ? "empty" : current === null ? "loading" : current.kind;

  return (
    <div className="relative aspect-[3/4] w-full overflow-hidden rounded-xl border border-stone-200 bg-stone-100 dark:border-stone-800 dark:bg-stone-900">
      {state === "ready" && current?.kind === "ready" ? (
        // eslint-disable-next-line @next/next/no-img-element -- 图片是带授权的 blob:，next/image 无法代取
        <img src={current.url} alt="衣物图片" className="h-full w-full object-contain" />
      ) : null}

      {state === "loading" ? (
        <div className="grid h-full place-items-center text-[12px] text-stone-400">加载中…</div>
      ) : null}

      {state === "empty" ? (
        <div className="grid h-full place-items-center px-4 text-center text-[12px] leading-6 text-stone-400">
          还没有图片
          <br />
          上传一张 JPEG 或 PNG
        </div>
      ) : null}

      {state === "error" ? (
        <div className="grid h-full place-items-center gap-2 px-4 text-center text-[12px] leading-6 text-red-600 dark:text-red-400">
          图片加载失败
          <button
            type="button"
            onClick={() => setAttempt((value) => value + 1)}
            className="rounded-md border border-stone-300 px-2.5 py-1 text-[12px] text-stone-700 hover:bg-stone-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
          >
            重试
          </button>
        </div>
      ) : null}
    </div>
  );
}
