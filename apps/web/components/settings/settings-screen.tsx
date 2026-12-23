"use client";

/**
 * 设置页：显式偏好的查看 / 修改 / 清除。
 *
 * 只用 `user_explicit` 这一种来源 —— 本版没有任何"模型推断"的产物，
 * 因此页面上也不会出现置信度、推断标签或"系统猜你喜欢"这类说法。
 */

import { PageIntro } from "@/components/page-intro";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { DataControls } from "@/components/settings/data-controls";
import { FeedbackHistory } from "@/components/settings/feedback-history";
import { ModelSettings } from "@/components/settings/model-settings";
import { PasswordCard } from "@/components/settings/password-card";
import { TagEditor } from "@/components/settings/tag-editor";
import { ApiError, NetworkError, request, type Preferences } from "@/lib/api";
import { useAuth } from "@/lib/auth";

const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

type Notice = { tone: "error" | "info"; text: string };

function labelsOf(tags: Preferences["style"]): string[] {
  return tags.map((tag) => tag.label);
}

export function SettingsScreen() {
  const { status, connectionError, retry, refresh } = useAuth();

  const [prefs, setPrefs] = useState<Preferences | null>(null);
  const [style, setStyle] = useState<string[]>([]);
  const [avoid, setAvoid] = useState<string[]>([]);
  const [busy, setBusy] = useState<null | "save" | "clear">(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  const applyPreferences = useCallback((data: Preferences) => {
    setPrefs(data);
    setStyle(labelsOf(data.style));
    setAvoid(labelsOf(data.avoid));
  }, []);

  const reportError = useCallback(
    (error: unknown, context: "preference" | "auth" = "preference") => {
      if (error instanceof ApiError) {
        if (error.isUnauthorized) {
          setNotice({ tone: "error", text: "登录已失效，请重新登录后再操作" });
          void refresh().catch(() => undefined);
          return;
        }
        setNotice({ tone: "error", text: error.userMessageFor(context) });
        return;
      }
      if (error instanceof NetworkError) {
        setNotice({ tone: "error", text: "无法连接后端服务，请确认本地 API 已启动" });
        return;
      }
      setNotice({ tone: "error", text: "操作未完成，请稍后重试" });
    },
    [refresh],
  );

  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    let cancelled = false;
    request<Preferences>("/preferences").then(
      (data) => {
        if (!cancelled) {
          applyPreferences(data);
        }
      },
      (error: unknown) => {
        if (!cancelled) {
          reportError(error);
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [status, applyPreferences, reportError]);

  const savedStyle = prefs ? labelsOf(prefs.style) : [];
  const savedAvoid = prefs ? labelsOf(prefs.avoid) : [];
  const dirty =
    prefs !== null &&
    (JSON.stringify(style) !== JSON.stringify(savedStyle) ||
      JSON.stringify(avoid) !== JSON.stringify(savedAvoid));

  async function handleSave() {
    setBusy("save");
    setNotice(null);
    try {
      const updated = await request<Preferences>("/preferences", {
        method: "PUT",
        body: JSON.stringify({ style, avoid }),
      });
      applyPreferences(updated);
      setNotice({ tone: "info", text: "偏好已保存" });
    } catch (error) {
      reportError(error, "preference");
    } finally {
      setBusy(null);
    }
  }

  async function handleClear() {
    setBusy("clear");
    setNotice(null);
    try {
      await request<void>("/preferences", { method: "DELETE" });
      setStyle([]);
      setAvoid([]);
      setPrefs((previous) =>
        previous ? { ...previous, style: [], avoid: [], updated_at: null } : previous,
      );
      setNotice({ tone: "info", text: "已清除全部偏好" });
    } catch (error) {
      reportError(error, "preference");
    } finally {
      setBusy(null);
    }
  }

  if (status === "loading") {
    return (
      <div className="mx-auto w-full max-w-3xl px-5 pt-14 text-[13px] text-stone-500">
        正在确认登录状态…
      </div>
    );
  }

  if (status === "unreachable") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">无法连接后端</h1>
        <p
          role="status"
          className="mt-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[13px] leading-6 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
        >
          {connectionError ?? "无法连接后端服务"}
        </p>
        <button type="button" onClick={() => void retry()} className={`mt-5 ${BUTTON_PRIMARY}`}>
          重试连接
        </button>
      </div>
    );
  }

  if (status === "anonymous") {
    return (
      <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16">
        <h1 className="text-2xl font-medium tracking-tight">需要先登录</h1>
        <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          偏好按账号保存：登录后才能查看和修改。
        </p>
        <Link href="/login" className={`mt-5 inline-block ${BUTTON_PRIMARY}`}>
          去登录 / 注册
        </Link>
      </div>
    );
  }

  const maxTags = prefs?.limits.max_per_kind ?? 8;
  const maxLength = prefs?.limits.max_tag_length ?? 32;
  const disabled = busy !== null;

  return (
    <div className="wm-page wm-page-settings mx-auto w-full px-5 pb-16">
      <PageIntro kind="settings">
        <h1 className="text-2xl font-medium tracking-tight sm:text-3xl">设置</h1>
        <p className="mt-1.5 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
          这里保存的是<strong className="font-medium">你本人明确填写</strong>的偏好。
          本版不会生成任何模型推断，也不会显示推断置信度。
        </p>
      </PageIntro>

      {notice ? (
        <p
          role="status"
          className={[
            "mt-4 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      <nav className="wm-section-nav" aria-label="设置分区">
        <a href="#preferences">风格偏好</a><a href="#personal-models">个人模型</a>
        <a href="#account-security">账号安全</a><a href="#my-data">我的数据</a>
      </nav>
      <div id="preferences" className="wm-preferences-grid mt-6 grid gap-4 md:grid-cols-2">
        <TagEditor
          title="风格偏好"
          description="你喜欢的风格、常穿的感觉。例如：简约、通勤、日系。"
          values={style}
          maxItems={maxTags}
          maxLength={maxLength}
          disabled={disabled}
          onChange={(next) => {
            setStyle(next);
            setNotice(null);
          }}
        />

        <TagEditor
          title="避免事项"
          description="明确不想穿的东西。例如：荧光色、高领、紧身。"
          values={avoid}
          maxItems={maxTags}
          maxLength={maxLength}
          disabled={disabled}
          onChange={(next) => {
            setAvoid(next);
            setNotice(null);
          }}
        />
      </div>

      <div className="mt-5 flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={disabled || !dirty}
          className={BUTTON_PRIMARY}
        >
          {busy === "save" ? "保存中…" : "保存偏好"}
        </button>
        <button
          type="button"
          onClick={() => void handleClear()}
          disabled={disabled}
          className={BUTTON_GHOST}
        >
          {busy === "clear" ? "清除中…" : "清除全部"}
        </button>
        {dirty ? (
          <span className="text-[12px] text-amber-700 dark:text-amber-400">有未保存的修改</span>
        ) : null}
      </div>

      <p className="mt-5 rounded-lg border border-dashed border-stone-200 px-3 py-2 text-[11px] leading-5 text-stone-400 dark:border-stone-700">
        来源：你本人设置（user_explicit）
        {prefs?.updated_at ? ` · 最近保存 ${prefs.updated_at.slice(0, 10)}` : " · 尚未保存过"}
        。清除只影响你填写的条目，不会删除未来由系统推断的内容。
      </p>

      <FeedbackHistory onNotice={(text) => setNotice({ tone: "info", text })} />

      <div id="personal-models"><ModelSettings /></div>

      <div id="account-security"><PasswordCard /></div>

      <div id="my-data"><DataControls /></div>
    </div>
  );
}
