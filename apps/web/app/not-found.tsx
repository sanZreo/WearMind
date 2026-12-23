import type { Metadata } from "next";

import Link from "next/link";

export const metadata: Metadata = { title: "页面不存在" };

/**
 * 全局 404（Phase 20）。
 *
 * 之前没有这个文件：访问一个不存在的路径会落到 Next 的默认页，既没有站内导航，
 * 也不会告诉用户"链接可能过期了"——移动端甚至没有返回按钮。
 */
export default function NotFound() {
  return (
    <div className="mx-auto flex w-full max-w-xl flex-1 flex-col justify-center gap-4 px-5 py-16">
      <p className="font-mono text-[12px] text-stone-500">404</p>
      <h1 className="text-[20px] font-semibold">这个页面不存在</h1>
      <p className="text-[13px] leading-6 text-stone-600 dark:text-stone-400">
        链接可能已经过期，或者地址输错了一位。下面两个入口一定还在。
      </p>
      <div className="flex flex-wrap gap-3">
        <Link
          href="/wardrobe"
          className="rounded-md bg-stone-900 px-4 py-2 text-[13px] font-medium text-white hover:bg-stone-800 dark:bg-stone-100 dark:text-stone-900 dark:hover:bg-white"
        >
          我的衣柜
        </Link>
        <Link
          href="/advisor"
          className="rounded-md border border-stone-300 px-4 py-2 text-[13px] hover:border-stone-400 dark:border-stone-700 dark:hover:border-stone-500"
        >
          去搭配
        </Link>
      </div>
    </div>
  );
}
