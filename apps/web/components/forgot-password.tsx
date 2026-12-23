"use client";

/**
 * 找回密码（Phase 19）。
 *
 * ## 为什么先问"能力"再画界面
 *
 * 申请一步**无论邮箱是否存在都显示同一句话** —— 服务端也是同一个 202；
 * 界面再区分一次就等于把防枚举又拆掉了。
 *
 * 但"统一受理"不等于"信真的发出去了"：当前生产 `MAIL_BACKEND=disabled`，
 * 服务端**不生成令牌、不发信**。此时若仍显示"如果存在，我们已发送"，
 * 就是在骗用户 —— 他会一直等一封永远不会来的邮件。
 * 所以入口由 `GET /auth/capabilities` 控制：
 *
 * - 不可用 → 只说"暂未开放，请联系管理员"，**不提供表单、不出现已发送文案**；
 * - 无法确认（网络/服务异常）→ 也不提供表单，避免退回"显示已发送"的老问题；
 * - 可用 → 正常受理。
 */

import Link from "next/link";
import { useState } from "react";

import { useAuthCapabilities } from "@/lib/capabilities";
import { ApiError, NetworkError, confirmPasswordReset, requestPasswordReset } from "@/lib/api";

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[14px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON =
  "rounded-lg bg-stone-900 px-4 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) return "操作太频繁，请稍后再试";
    if (error.code === "invalid_token") return "链接无效或已过期，请重新申请";
    if (error.status === 422) return "新密码不符合要求（至少 8 位）";
    return error.message;
  }
  if (error instanceof NetworkError) return "无法连接后端服务";
  return "操作未完成，请稍后重试";
}

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <div className="mt-6 rounded-xl border border-amber-200 bg-amber-50 p-4 text-[13px] leading-6 text-amber-900 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-200">
      {children}
    </div>
  );
}

export function ForgotPassword() {
  const capabilities = useAuthCapabilities();

  const [email, setEmail] = useState("");
  const [requested, setRequested] = useState(false);
  const [requesting, setRequesting] = useState(false);

  const [token, setToken] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [resetting, setResetting] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleRequest(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setRequesting(true);
    setError(null);
    try {
      await requestPasswordReset(email);
      setRequested(true);
    } catch (caught) {
      setError(describe(caught));
    } finally {
      setRequesting(false);
    }
  }

  async function handleReset(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setResetting(true);
    setError(null);
    try {
      await confirmPasswordReset(token.trim(), newPassword);
      setDone(true);
      setToken("");
      setNewPassword("");
    } catch (caught) {
      setError(describe(caught));
    } finally {
      setResetting(false);
    }
  }

  const available =
    capabilities.status === "ready" && capabilities.caps.password_reset;

  return (
    <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
      <h1 className="text-2xl font-medium tracking-tight">找回密码</h1>

      {capabilities.status === "loading" ? (
        <p className="mt-4 text-[13px] text-stone-500 dark:text-stone-400">正在检查…</p>
      ) : null}

      {capabilities.status === "unknown" ? (
        <Notice>
          暂时无法确认密码找回是否可用。请稍后重试；如果急需处理，请联系管理员。
        </Notice>
      ) : null}

      {capabilities.status === "ready" && !available ? (
        <Notice>
          <span className="font-medium">密码找回暂未开放，请联系管理员</span>
          <span className="mt-1 block">
            本站还没有接入邮件发送通道，无法把重置链接发到你的邮箱。
          </span>
        </Notice>
      ) : null}

      {available ? (
        <p className="mt-1.5 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          输入注册邮箱，我们会发送一封含一次性链接的邮件。链接 30 分钟内有效，只能用一次；
          重置成功后所有设备都会被登出。
        </p>
      ) : null}

      {error ? (
        <p
          role="alert"
          className="mt-4 rounded-lg bg-red-50 px-3 py-2 text-[12px] leading-6 text-red-700 dark:bg-red-500/10 dark:text-red-300"
        >
          {error}
        </p>
      ) : null}

      {available ? (
        done ? (
          <div className="mt-6 rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-[13px] leading-6 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-200">
            密码已重置，所有旧会话都已失效。
            <div className="mt-3">
              <Link href="/login" className={BUTTON}>
                去登录
              </Link>
            </div>
          </div>
        ) : (
          <>
            <form onSubmit={handleRequest} className="mt-6 space-y-3">
              <label className="block">
                <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
                  注册邮箱
                </span>
                <input
                  type="email"
                  required
                  autoComplete="email"
                  className={FIELD}
                  aria-label="找回密码邮箱"
                  value={email}
                  onChange={(event) => setEmail(event.target.value)}
                  placeholder="you@example.com"
                />
              </label>
              <button type="submit" className={BUTTON} disabled={requesting}>
                {requesting ? "提交中…" : "发送重置链接"}
              </button>
            </form>

            {requested ? (
              <p
                role="status"
                className="mt-3 rounded-lg bg-stone-100 px-3 py-2 text-[12px] leading-6 text-stone-700 dark:bg-stone-800 dark:text-stone-300"
              >
                如果这个邮箱已注册，我们已经发送了重置邮件。没有收到时请检查垃圾箱，
                或过几分钟再试。
              </p>
            ) : null}

            <form
              onSubmit={handleReset}
              className="mt-8 space-y-3 border-t border-stone-200 pt-6 dark:border-stone-800"
            >
              <p className="text-[12px] leading-6 text-stone-500 dark:text-stone-400">
                已拿到邮件里的令牌？在下面完成重置。
              </p>
              <label className="block">
                <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
                  重置令牌
                </span>
                <input
                  className={FIELD}
                  required
                  minLength={20}
                  aria-label="重置令牌"
                  value={token}
                  onChange={(event) => setToken(event.target.value)}
                  placeholder="邮件里的一长串字符"
                />
              </label>
              <label className="block">
                <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
                  新密码
                </span>
                <input
                  type="password"
                  required
                  minLength={8}
                  autoComplete="new-password"
                  className={FIELD}
                  aria-label="新密码"
                  value={newPassword}
                  onChange={(event) => setNewPassword(event.target.value)}
                  placeholder="至少 8 位"
                />
              </label>
              <button type="submit" className={BUTTON} disabled={resetting}>
                {resetting ? "重置中…" : "重置密码"}
              </button>
            </form>
          </>
        )
      ) : null}

      <p className="mt-8 text-[12px] text-stone-500 dark:text-stone-400">
        想起来了？<Link href="/login" className="underline">返回登录</Link>
      </p>
    </div>
  );
}
