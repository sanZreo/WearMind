"use client";

/**
 * 设置页的「修改密码」面板（Phase 20 发布前补齐）。
 *
 * 为什么必须存在：`MAIL_BACKEND=disabled` 时没有自助找回，用户唯一能主动
 * 轮换口令的路径就是这里（`POST /auth/password`，早已实现并有测试）。
 * 之前只有接口没有入口，等于"忘了密码就永久锁死"。
 *
 * 三条文案纪律：
 * - 成功要**明说撤销了几个会话**：用户需要知道其他设备是否已被踢下线；
 * - 当前密码错与"新密码不合规"必须分开说，否则用户不知道该改哪一个；
 * - 不显示、不记录任何口令；提交成功后清空输入框。
 */

import { useState } from "react";

import { ApiError, NetworkError, changePassword } from "@/lib/api";

const CARD =
  "rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60";
const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) return "尝试太频繁，请稍后再试";
    if (error.status === 401) return "当前密码不正确";
    if (error.status === 422) return "新密码不符合要求（至少 8 位，且不能是常见弱口令）";
    return error.message;
  }
  if (error instanceof NetworkError) return "无法连接后端服务";
  return "操作未完成，请稍后重试";
}

export function PasswordCard() {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ tone: "ok" | "error"; text: string } | null>(null);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setNotice(null);
    try {
      const result = await changePassword(current, next);
      setCurrent("");
      setNext("");
      setNotice({
        tone: "ok",
        text:
          result.revoked_sessions > 0
            ? `密码已修改，其他 ${result.revoked_sessions} 个会话已登出。`
            : "密码已修改。当前没有其他登录中的设备。",
      });
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className={`${CARD} mt-4`} aria-label="修改密码">
      <h2 className="text-[13px] font-medium">修改密码</h2>
      <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        邮件找回暂未开放；忘记密码时无法自助重置。记得住当前密码时，可以在这里主动更换
        —— 修改成功后，其他设备会被登出，当前设备保留。
      </p>

      {notice ? (
        <p
          role="status"
          className={[
            "mt-3 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "ok"
              ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300"
              : "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      <form onSubmit={submit} className="mt-3 space-y-3">
        <label className="block">
          <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
            当前密码
          </span>
          <input
            type="password"
            required
            autoComplete="current-password"
            className={FIELD}
            aria-label="当前密码"
            value={current}
            onChange={(event) => setCurrent(event.target.value)}
          />
        </label>
        <label className="block">
          <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
            新密码（至少 8 位）
          </span>
          <input
            type="password"
            required
            minLength={8}
            autoComplete="new-password"
            className={FIELD}
            aria-label="新密码"
            value={next}
            onChange={(event) => setNext(event.target.value)}
          />
        </label>
        <button type="submit" className={BUTTON} disabled={busy}>
          {busy ? "提交中…" : "修改密码"}
        </button>
      </form>
    </section>
  );
}
