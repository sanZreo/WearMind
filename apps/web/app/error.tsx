"use client";

import { useEffect } from "react";

import Link from "next/link";

/**
 * 段级错误边界（Phase 20）。
 *
 * 没有这个文件时，任何一个客户端组件抛错都会落到 Next 的默认错误页：
 * 一句英文 "Application error"，没有任何返回路径，也不给运维可关联的编号。
 *
 * 记录时**只写 digest / 错误类名**：`error.message` 可能带请求参数
 * （例如邮箱、搜索词），而浏览器控制台同样会被截图进工单。
 */
export default function ErrorBoundary({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error("page error", error.digest ?? error.name);
  }, [error]);

  return (
    <div className="mx-auto flex w-full max-w-xl flex-1 flex-col justify-center gap-4 px-5 py-16">
      <h1 className="text-[20px] font-semibold">页面出了点问题</h1>
      <p className="text-[13px] leading-6 text-stone-600 dark:text-stone-400">
        刚才的操作没有完成。可以重试一次；如果一直这样，请把下面的编号发给管理员，
        便于在服务端日志里定位。
      </p>
      {error.digest ? (
        <p className="font-mono text-[12px] text-stone-500">编号：{error.digest}</p>
      ) : null}
      <div className="flex flex-wrap gap-3">
        <button
          type="button"
          onClick={reset}
          className="rounded-md bg-stone-900 px-4 py-2 text-[13px] font-medium text-white hover:bg-stone-800 dark:bg-stone-100 dark:text-stone-900 dark:hover:bg-white"
        >
          重试
        </button>
        <Link
          href="/wardrobe"
          className="rounded-md border border-stone-300 px-4 py-2 text-[13px] hover:border-stone-400 dark:border-stone-700 dark:hover:border-stone-500"
        >
          回衣柜
        </Link>
      </div>
    </div>
  );
}
