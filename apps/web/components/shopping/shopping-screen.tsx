"use client";

/**
 * 独立的好物推荐页（`/shopping`）。
 *
 * 登录后渲染筛选与商品列表（`ShoppingExplorer` 的浏览模式）；未登录只给登录入口，
 * 因为购物偏好按账号保存，且搜索接口本身要求身份。
 */

import Link from "next/link";

import { ShoppingExplorer } from "@/components/shopping/shopping-explorer";
import { useAuth } from "@/lib/auth";

const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";

export function ShoppingScreen() {
  const { status, connectionError, retry } = useAuth();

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
        <h1 className="text-2xl font-medium tracking-tight">好物推荐</h1>
        <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          登录后可以按价格、风格和购物平台筛选好物，并把偏好保存到账号。
        </p>
        <Link href="/login" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
          去登录 / 注册
        </Link>
      </div>
    );
  }

  return (
    <div className="mx-auto w-full max-w-5xl px-5 pt-10 pb-16">
      <h1 className="text-2xl font-medium tracking-tight">好物推荐</h1>
      <p className="mt-1 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
        按你的预算、风格与常用购物平台挑选好物；在穿搭顾问里也可以直接为某套搭配找同款。
      </p>
      <div className="mt-5">
        <ShoppingExplorer />
      </div>
    </div>
  );
}
