"use client";

import Link from "next/link";
import Image from "next/image";
import { usePathname } from "next/navigation";

import { useAuth, useLogoutAction } from "@/lib/auth";
import { navItemsFor, type NavHref } from "@/lib/nav";

const NAV_SYMBOL: Record<NavHref, string> = {
  "/wardrobe": "M9 6a3 3 0 1 1 4 2.8V11l8 5.4a1.5 1.5 0 0 1-.8 2.7H3.8a1.5 1.5 0 0 1-.8-2.7L12 11",
  "/advisor": "m12 2 2.4 6.7L21 11l-6.6 2.4L12 20l-2.4-6.6L3 11l6.6-2.3L12 2Zm7 13 1 2.6 2.5 1-2.5.9-1 2.5-.9-2.5-2.6-.9 2.6-1z",
  "/shopping": "M6 8h12l1 12H5L6 8Zm3 0a3 3 0 0 1 6 0",
  "/history": "M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Zm2 0v18m3-13h5m-5 4h4",
  "/settings": "M3 7h5m5 0h8M3 17h10m5 0h3M8 4h5v6H8zm5 10h5v6h-5z",
  "/admin": "m12 2 8 3v6c0 5-3.8 8.3-8 11-4.2-2.7-8-6-8-11V5l8-3Zm-4 9 3 3 5-6",
};

export function SiteHeader() {
  const pathname = usePathname();
  const { status, me, connectionError, retry } = useAuth();
  const logoutAction = useLogoutAction();

  return (
    <header className="wm-mast">
      <div className="wm-mast-inner">
        <Link href="/" className="wm-comic-brand" aria-label="WearMind 首页">
          <Image src="/wm-comic.svg" width={48} height={42} alt="" unoptimized />
          <b>WearMind</b>
        </Link>

        <nav aria-label="主导航" className="wm-primary-nav">
          {navItemsFor(me?.role).map((item) => (
            <Link key={item.href} href={item.href} aria-current={pathname === item.href || pathname.startsWith(item.href + "/") ? "page" : undefined}>
              <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true"><path d={NAV_SYMBOL[item.href]} /></svg>
              {item.label}
            </Link>
          ))}
        </nav>

        <div className="wm-mast-account">
          {status === "authenticated" ? (
            <div className="flex shrink-0 items-center gap-2">
              <span className="hidden max-w-[140px] truncate text-[12px] text-stone-500 sm:block dark:text-stone-400">
                {me?.display_name || me?.email || "已登录"}
              </span>
              <button
                type="button"
                onClick={() => void logoutAction.run()}
                disabled={logoutAction.pending}
                className="whitespace-nowrap rounded-lg border border-stone-300 px-2.5 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
              >
                {logoutAction.pending ? "退出中…" : "退出"}
              </button>
            </div>
          ) : status === "unreachable" ? (
            // 问不到服务端时**不能**显示成"登录"—— 那会让人以为会话没了。
            <button
              type="button"
              onClick={() => void retry()}
              title={connectionError ?? "无法连接后端服务"}
              className="shrink-0 whitespace-nowrap rounded-lg border border-amber-400 px-2.5 py-1.5 text-[12px] text-amber-800 transition-colors hover:bg-amber-100 dark:border-amber-500/50 dark:text-amber-300 dark:hover:bg-amber-500/20"
            >
              连接失败 · 重试
            </button>
          ) : (
            <Link
              href="/login"
              className="shrink-0 whitespace-nowrap rounded-lg bg-stone-900 px-2.5 py-1.5 text-[12px] font-medium text-stone-50 transition-opacity hover:opacity-85 dark:bg-stone-100 dark:text-stone-900"
            >
              {status === "loading" ? "…" : "登录"}
            </Link>
          )}
        </div>
      </div>

      {/* 退出失败是"全局"事件（页头与衣柜各有一个入口），固定浮层比塞进页头更稳 */}
      {logoutAction.error ? (
        <div
          role="alert"
          className="fixed top-16 right-4 z-30 w-[min(22rem,calc(100vw-2rem))] rounded-xl border border-red-300 bg-white p-3 text-[12px] leading-6 text-red-700 shadow-lg dark:border-red-500/40 dark:bg-stone-900 dark:text-red-300"
        >
          <p>{logoutAction.error}</p>
          <div className="mt-2 flex gap-3">
            <button
              type="button"
              onClick={() => void logoutAction.run()}
              disabled={logoutAction.pending}
              className="rounded-md border border-red-300 px-2.5 py-1 text-[12px] hover:bg-red-50 disabled:opacity-50 dark:border-red-500/40 dark:hover:bg-red-500/10"
            >
              {logoutAction.pending ? "退出中…" : "重试退出"}
            </button>
            <button
              type="button"
              onClick={logoutAction.clearError}
              className="rounded-md px-2.5 py-1 text-[12px] text-stone-600 underline underline-offset-2 hover:text-stone-900 dark:text-stone-400 dark:hover:text-stone-100"
            >
              知道了
            </button>
          </div>
        </div>
      ) : null}
    </header>
  );
}
