"use client";

/**
 * 认证能力（客户端）。
 *
 * 只做一件事：问服务端"这个部署现在能不能找回密码 / 验证邮箱"。
 *
 * 为什么不能靠试一次请求：申请端点按防枚举要求**无论邮箱是否存在都返回 202**，
 * 客户端从响应上分辨不出信有没有发出去。没有这个字段时，界面只能二选一：
 * 显示"已发送"（在 `MAIL_BACKEND=disabled` 时是假话），或者干脆不提供入口。
 *
 * 三态是刻意的：
 * - `loading`：还没问到，不要先画一个可能被推翻的界面；
 * - `ready`：按布尔值决定入口与文案；
 * - `unknown`：请求失败（网络/服务不可用）。**不当作"可用"** —— 那会退回
 *   "显示已发送"的老问题；也不当作"不可用"，因为那会在一次抖动后把功能说成
 *   被关掉了。界面只提示"暂时无法确认，请联系管理员"。
 */

import { useEffect, useState } from "react";

import { authCapabilities } from "@/lib/api";

export type AuthCapabilities = {
  password_reset: boolean;
  email_verification: boolean;
};

export type CapabilityState =
  | { status: "loading" }
  | { status: "ready"; caps: AuthCapabilities }
  | { status: "unknown" };

export function useAuthCapabilities(): CapabilityState {
  const [state, setState] = useState<CapabilityState>({ status: "loading" });

  useEffect(() => {
    let alive = true;
    authCapabilities()
      .then((caps) => {
        if (alive) setState({ status: "ready", caps });
      })
      .catch(() => {
        if (alive) setState({ status: "unknown" });
      });
    return () => {
      alive = false;
    };
  }, []);

  return state;
}
