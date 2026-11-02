"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { useAuth, useLogoutAction } from "@/lib/auth";
import { NAV_ITEMS } from "@/lib/nav";

export function SiteHeader() {
  const pathname = usePathname();
  const { status, me, connectionError, retry } = useAuth();
  const logoutAction = useLogoutAction();

  return (
    <header className="sticky top-0 z-10 border-b border-stone-200/80 bg-stone-50/85 backdrop-blur-sm dark:border-stone-800 dark:bg-stone-950/85">
      <div className="mx-auto flex max-w-5xl items-center justify-between gap-3 px-5 py-3">
        <Link href="/" className="flex shrink-0 items-center gap-2.5">
          <span
            aria-hidden
            className="grid h-8 w-8 place-items-center rounded-lg bg-stone-900 text-[13px] font-medium text-stone-50 dark:bg-stone-100 dark:text-stone-900"
          >
            W
          </span>
          <span className="flex flex-col leading-none">
            <span className="text-[15px] font-medium tracking-tight">WearMind</span>
            <span className="mt-1 hidden text-[11px] text-stone-500 sm:block dark:text-stone-400">
              AI 穿搭顾问
            </span>
          </span>
        </Link>

        <div className="flex min-w-0 items-center gap-2">
          <nav
            aria-label="主导航"
            className="flex items-center gap-0.5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
          >
            {NAV_ITEMS.map((item) => {
              const active = pathname === item.href;
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? "page" : undefined}
                  className={[
                    "whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[13px] transition-colors sm:px-3",
                    active
                      ? "bg-stone-900 text-stone-50 dark:bg-stone-100 dark:text-stone-900"
                      : "text-stone-600 hover:bg-stone-200/60 dark:text-stone-400 dark:hover:bg-stone-800",
                  ].join(" ")}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>

          <span aria-hidden className="h-4 w-px shrink-0 bg-stone-200 dark:bg-stone-700" />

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
