"use client";

/**
 * 只在客户端取"今天"。
 *
 * 直接在渲染期调用 `new Date()` 会被 Next 16 的预渲染拦下：静态页会在构建时求值，
 * 那一刻的"今天"冻结进 HTML，用户第二天打开看到的还是旧日期。
 *
 * `useSyncExternalStore` 的 `getServerSnapshot` 返回空串，水合后再换成真实值 ——
 * 既避开预渲染取时间，也不会出现"服务端文本与客户端文本不一致"的告警。
 *
 * 穿搭页与顾问页都要用同一个"今天"，所以放在这里而不是各自复制一份
 * （两份实现迟早会有一份忘了处理时区）。
 */

import { useSyncExternalStore } from "react";

/** 本地时区的"今天"。用 `toISOString` 直接取会在东八区早上 8 点前差一天。 */
export function todayLocal(): string {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 10);
}

const subscribeNever = () => () => {};

export function useToday(): string {
  return useSyncExternalStore(subscribeNever, todayLocal, () => "");
}
