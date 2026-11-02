"use client";

/**
 * 登录态（客户端）。
 *
 * 事实来源只有一个：`GET /auth/me`。令牌在 `HttpOnly` Cookie 里，脚本读不到，
 * 所以"有没有登录"不能从 localStorage 或 Cookie 名推断 —— 那样在会话过期后
 * 会先显示成已登录，再在第一次操作时炸掉。
 *
 * ## 三种"没登录"必须分开
 *
 * `401` 是**服务端明确说"你没有会话"**；`unreachable` 是**根本问不到服务端**。
 * 两者在界面上都表现为"没有用户"，但含义完全相反：
 * - 前者可以放心把人送到登录页；
 * - 后者若也显示"未登录"，用户会去重新输密码，而真正的问题是后端没起来。
 *
 * 因此 `status` 有第四个取值 `unreachable`，并带 `connectionError` 供重试入口展示。
 *
 * ## 退出：后端确认才算数
 *
 * 早期实现用 `finally` 无条件清本地状态 —— 那样网络断了也会显示"已退出"，
 * 而 Cookie 还在，刷新页面又变回已登录。现在只有 `204` 之后才清，
 * 失败向上抛，由调用方显示"退出未确认，请重试"。
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

import { ApiError, NetworkError, request, setCsrfToken } from "@/lib/api";
import type { AuthResult, Me } from "@/lib/api";

type AuthStatus = "loading" | "authenticated" | "anonymous" | "unreachable";

type AuthValue = {
  status: AuthStatus;
  me: Me | null;
  /** 仅在 `status === "unreachable"` 时有值，给页面显示具体原因。 */
  connectionError: string | null;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string, displayName?: string) => Promise<void>;
  /** 只有后端确认（204）才清本地状态；失败会抛出，调用方必须提示。 */
  logout: () => Promise<void>;
  /** 重新探测身份；`unreachable` 时抛错，`401` 时静默转为 anonymous。 */
  refresh: () => Promise<void>;
  /** 给"重试"按钮用：不抛错，结果只体现在 `status`。 */
  retry: () => Promise<void>;
};

type ProbeResult =
  | { kind: "authenticated"; me: Me }
  | { kind: "anonymous" }
  | { kind: "unreachable"; message: string };

const AuthContext = createContext<AuthValue | null>(null);

function describeFailure(error: unknown): string {
  if (error instanceof ApiError) {
    return error.userMessageFor("auth");
  }
  if (error instanceof NetworkError) {
    return "无法连接后端服务，请确认 API 已启动";
  }
  return "无法连接后端服务";
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [me, setMe] = useState<Me | null>(null);
  const [connectionError, setConnectionError] = useState<string | null>(null);

  // 并发探测的序号：晚发出的探测才算数，早先的响应不能覆盖新结果
  // （典型场景：页面刚打开还在探测，用户已经点了"重试"）。
  const probeSeq = useRef(0);

  const probe = useCallback(async (): Promise<ProbeResult> => {
    try {
      const profile = await request<Me>("/auth/me");
      return { kind: "authenticated", me: profile };
    } catch (error) {
      if (error instanceof ApiError && error.isUnauthorized) {
        return { kind: "anonymous" };
      }
      return { kind: "unreachable", message: describeFailure(error) };
    }
  }, []);

  const applyProbe = useCallback((result: ProbeResult) => {
    if (result.kind === "authenticated") {
      setMe(result.me);
      setStatus("authenticated");
      setConnectionError(null);
      return;
    }
    setMe(null);
    if (result.kind === "anonymous") {
      setStatus("anonymous");
      setConnectionError(null);
      return;
    }
    // 问不到服务端 ≠ 未登录。保持"不知道"的状态，让界面显示重试入口。
    setStatus("unreachable");
    setConnectionError(result.message);
  }, []);

  useEffect(() => {
    // 首帧固定从 `loading` 开始：Cookie 是 `HttpOnly`，脚本只能知道"有没有字节"，
    // 读不到"这个会话还有没有效"，所以唯一可靠的判断是问一次 `/auth/me`。
    //
    // 这里不走 async 函数：effect 里同步调用会 `setState` 的函数会让 React 编译器
    // 报警。写成 promise 回调，状态只在结果回来时更新。
    const seq = ++probeSeq.current;
    let cancelled = false;
    probe().then((result) => {
      if (cancelled || seq !== probeSeq.current) {
        return;
      }
      applyProbe(result);
    });
    return () => {
      cancelled = true;
    };
  }, [probe, applyProbe]);

  const refresh = useCallback(async () => {
    const seq = ++probeSeq.current;
    const result = await probe();
    if (seq !== probeSeq.current) {
      return;
    }
    applyProbe(result);
    if (result.kind === "unreachable") {
      throw new Error(result.message);
    }
  }, [probe, applyProbe]);

  const retry = useCallback(async () => {
    try {
      await refresh();
    } catch {
      // 结果已经写进 status / connectionError，按钮不需要额外的错误通道
    }
  }, [refresh]);

  const completeAuth = useCallback(
    async (result: AuthResult) => {
      // 先记住令牌再查身份：`/auth/me` 是 GET，不需要它，但紧接着的写操作需要。
      setCsrfToken(result.csrf_token);
      await refresh();
    },
    [refresh],
  );

  const login = useCallback(
    async (email: string, password: string) => {
      const result = await request<AuthResult>("/auth/login", {
        method: "POST",
        body: JSON.stringify({ email, password }),
      });
      await completeAuth(result);
    },
    [completeAuth],
  );

  const register = useCallback(
    async (email: string, password: string, displayName?: string) => {
      const payload: Record<string, string> = { email, password };
      if (displayName?.trim()) {
        payload.display_name = displayName.trim();
      }
      const result = await request<AuthResult>("/auth/register", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      await completeAuth(result);
    },
    [completeAuth],
  );

  const logout = useCallback(async () => {
    // 不 try/finally：`finally` 会在失败时也清掉本地状态，等于宣称"已退出"。
    // 后端 logout 是幂等的（没有会话也 204），所以只要没拿到 204 就是"没确认"。
    await request<void>("/auth/logout", { method: "POST" });
    setCsrfToken(null);
    setMe(null);
    setStatus("anonymous");
    setConnectionError(null);
  }, []);

  const value = useMemo<AuthValue>(
    () => ({ status, me, connectionError, login, register, logout, refresh, retry }),
    [status, me, connectionError, login, register, logout, refresh, retry],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const value = useContext(AuthContext);
  if (!value) {
    throw new Error("useAuth 必须在 <AuthProvider> 内使用");
  }
  return value;
}

/**
 * 退出的交互状态：页头与衣柜各有一个退出按钮，失败文案必须一致。
 *
 * 失败时**不**改登录态（`logout()` 内部已经保证），这里只负责把"未确认"说清楚。
 */
export function useLogoutAction() {
  const { logout } = useAuth();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = useCallback(async () => {
    setPending(true);
    setError(null);
    try {
      await logout();
    } catch (caught) {
      if (caught instanceof ApiError) {
        setError(`退出未确认：${caught.userMessageFor("auth")}。请重试。`);
      } else if (caught instanceof NetworkError) {
        setError("退出未确认：无法连接后端服务。请重试。");
      } else {
        setError("退出未确认，请重试。");
      }
    } finally {
      setPending(false);
    }
  }, [logout]);

  const clearError = useCallback(() => setError(null), []);

  return { pending, error, run, clearError };
}
