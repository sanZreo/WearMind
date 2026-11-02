"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { ApiError, NetworkError } from "@/lib/api";
import { useAuth } from "@/lib/auth";

type Mode = "login" | "register";

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[14px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";

export function LoginForm() {
  const router = useRouter();
  const { status, me, login, register, connectionError, retry } = useAuth();
  const [mode, setMode] = useState<Mode>("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (status === "authenticated") {
    return (
      <div className="rounded-xl border border-stone-200 bg-white p-5 dark:border-stone-800 dark:bg-stone-900/60">
        <p className="text-[14px]">
          已登录为 <span className="font-medium">{me?.display_name || me?.email || "当前用户"}</span>
        </p>
        <div className="mt-4 flex flex-wrap gap-3">
          <Link
            href="/wardrobe"
            className="rounded-lg bg-stone-900 px-4 py-2 text-[13px] font-medium text-stone-50 hover:opacity-85 dark:bg-stone-100 dark:text-stone-900"
          >
            去衣柜
          </Link>
        </div>
      </div>
    );
  }

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPending(true);
    setError(null);
    try {
      if (mode === "login") {
        await login(email, password);
      } else {
        await register(email, password, displayName);
      }
      router.push("/wardrobe");
    } catch (caught) {
      if (caught instanceof ApiError) {
        // 按 `auth` 上下文解释 422（口令策略 / 邮箱格式），不再落到图片文案
        setError(caught.userMessageFor("auth"));
      } else if (caught instanceof NetworkError) {
        setError("无法连接后端服务，请确认本地 API 已启动后重试");
      } else {
        setError("登录未完成，请稍后重试");
      }
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="space-y-3">
      {status === "unreachable" ? (
        <div
          role="status"
          className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-[12px] leading-6 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
        >
          <p>连接后端失败：{connectionError ?? "无法连接后端服务"}。</p>
          <p className="mt-1 text-[11px] opacity-80">
            这不代表你未登录 —— 只是这个页面现在问不到服务器。后端启动后可直接重试。
          </p>
          <button
            type="button"
            onClick={() => void retry()}
            className="mt-2 rounded-md border border-amber-400 px-2.5 py-1 text-[12px] hover:bg-amber-100 dark:border-amber-500/50 dark:hover:bg-amber-500/20"
          >
            重试连接
          </button>
        </div>
      ) : null}

      <form
        onSubmit={handleSubmit}
        className="rounded-xl border border-stone-200 bg-white p-5 dark:border-stone-800 dark:bg-stone-900/60"
      >
        <div className="flex gap-1 rounded-lg bg-stone-100 p-1 dark:bg-stone-800/60">
          {(["login", "register"] as const).map((value) => (
            <button
              key={value}
              type="button"
              onClick={() => {
                setMode(value);
                setError(null);
              }}
              aria-pressed={mode === value}
              className={[
                "flex-1 rounded-md px-3 py-1.5 text-[13px] transition-colors",
                mode === value
                  ? "bg-white text-stone-900 shadow-sm dark:bg-stone-900 dark:text-stone-100"
                  : "text-stone-500 hover:text-stone-800 dark:text-stone-400 dark:hover:text-stone-200",
              ].join(" ")}
            >
              {value === "login" ? "登录" : "注册"}
            </button>
          ))}
        </div>

        <div className="mt-5 space-y-4">
          <label className="block">
            <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">邮箱</span>
            <input
              type="email"
              required
              autoComplete="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              className={FIELD}
              placeholder="you@example.com"
            />
          </label>

          <label className="block">
            <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">口令</span>
            <input
              type="password"
              required
              autoComplete={mode === "login" ? "current-password" : "new-password"}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              className={FIELD}
              placeholder={mode === "register" ? "至少 12 位，建议用长口令" : "你的口令"}
            />
          </label>

          {mode === "register" ? (
            <label className="block">
              <span className="mb-1.5 block text-[12px] text-stone-600 dark:text-stone-400">
                昵称（可选）
              </span>
              <input
                type="text"
                maxLength={64}
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                className={FIELD}
                placeholder="例如：小林"
              />
            </label>
          ) : null}
        </div>

        {error ? (
          <p
            role="alert"
            className="mt-4 rounded-lg bg-red-50 px-3 py-2 text-[12px] leading-6 text-red-700 dark:bg-red-500/10 dark:text-red-300"
          >
            {error}
          </p>
        ) : null}

        <button
          type="submit"
          disabled={pending}
          className="mt-5 w-full rounded-lg bg-stone-900 px-4 py-2.5 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900"
        >
          {pending ? "处理中…" : mode === "login" ? "登录" : "注册并登录"}
        </button>
      </form>
    </div>
  );
}
