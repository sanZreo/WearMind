"use client";

/**
 * 设置页的「我的数据」面板（Phase 19）。
 *
 * 两条铁律：
 * - **导出不含图片文件**。界面必须写清楚，避免用户以为下载里会有照片。
 * - **受理删号 ≠ 数据已删完**。文案只能说"已受理、账号已锁定、后台清理中"，
 *   不能写"已删除" —— 文件与数据库由 Worker 异步清理。
 */

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  NetworkError,
  createExport,
  downloadExport,
  latestExport,
  requestAccountDeletion,
  type ExportJob,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";
const BUTTON_DANGER =
  "rounded-lg bg-red-700 px-3.5 py-2 text-[13px] font-medium text-white transition-opacity hover:opacity-85 disabled:opacity-50";
const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] text-stone-800 outline-none focus:border-stone-500 dark:border-stone-700 dark:bg-stone-900 dark:text-stone-100";

const DELETE_PHRASE = "删除账号";

const EXPORT_COUNT_LABELS: Record<string, string> = {
  preferences: "偏好",
  items: "衣物",
  outfits: "穿搭",
  feedback: "反馈",
  personal_models: "个人模型配置",
};

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) return "操作太频繁，请稍后再试";
    if (error.code === "password_confirmation_failed") return "密码不对，请重新输入";
    if (error.code === "export_too_large") {
      return "导出数据超过当前上限，已整份取消（不会给出不完整的副本）";
    }
    if (error.code === "account_deletion_conflict") return error.message;
    if (error.isUnauthorized) return "登录已失效，请重新登录";
    return error.message;
  }
  if (error instanceof NetworkError) return "无法连接后端服务";
  return "操作未完成，请稍后重试";
}

function formatTime(value: string | null): string {
  if (!value) return "";
  return value.slice(0, 16).replace("T", " ");
}

export function DataControls() {
  const router = useRouter();
  const { logout } = useAuth();

  const [exportPassword, setExportPassword] = useState("");
  const [job, setJob] = useState<ExportJob | null>(null);
  const [busy, setBusy] = useState<null | "export" | "download" | "delete">(null);
  const [notice, setNotice] = useState<{ tone: "info" | "error"; text: string } | null>(null);

  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deletePassword, setDeletePassword] = useState("");
  const [deletePhrase, setDeletePhrase] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [deletionAccepted, setDeletionAccepted] = useState(false);

  useEffect(() => {
    let cancelled = false;
    latestExport().then(
      (data) => {
        if (!cancelled) setJob(data);
      },
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, []);

  const handleExport = useCallback(async () => {
    if (!exportPassword) {
      setNotice({ tone: "error", text: "请输入当前密码以确认是本人操作" });
      return;
    }
    setBusy("export");
    setNotice({ tone: "info", text: "正在生成导出…（不包含图片文件）" });
    try {
      const created = await createExport(exportPassword);
      setJob(created);
      setExportPassword("");
      setNotice({
        tone: created.state === "ready" ? "info" : "error",
        text:
          created.state === "ready"
            ? "导出已生成，24 小时内可下载；过期后会自动删除。"
            : "这次没能生成导出，可以换一次再试。",
      });
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }, [exportPassword]);

  const handleDownload = useCallback(async () => {
    if (!job || job.state !== "ready") return;
    setBusy("download");
    try {
      const blob = await downloadExport(job.id);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = job.download_filename ?? "wearmind-export.json";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      // 一秒后释放：立刻 revoke 在部分浏览器会让下载失败
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setNotice({ tone: "info", text: "下载已开始。" });
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }, [job]);

  const handleDelete = useCallback(async () => {
    if (deletePhrase.trim() !== DELETE_PHRASE) {
      setNotice({ tone: "error", text: `请原样输入「${DELETE_PHRASE}」` });
      return;
    }
    if (!acknowledged) {
      setNotice({ tone: "error", text: "请先勾选「我已理解删除不可恢复」" });
      return;
    }
    if (!deletePassword) {
      setNotice({ tone: "error", text: "请输入当前密码" });
      return;
    }
    setBusy("delete");
    setNotice(null);
    try {
      const accepted = await requestAccountDeletion(deletePassword);
      setDeletionAccepted(true);
      setDeletePassword("");
      setDeletePhrase("");
      setNotice({
        tone: "info",
        text: accepted.message || "已受理：账号已锁定，后台清理完成后将无法登录。",
      });
      // 清理本地痕迹：应用没有把令牌放 localStorage，但历史版本/扩展可能留过键。
      try {
        for (const key of Object.keys(window.localStorage)) {
          if (key.toLowerCase().startsWith("wearmind") || key.toLowerCase().startsWith("wm-")) {
            window.localStorage.removeItem(key);
          }
        }
        window.sessionStorage.clear();
      } catch {
        // 存储不可用时不影响"退出登录"这条主路径
      }
      try {
        await logout();
      } catch {
        // 会话已被服务端撤销，logout 返回 401 也是预期内的
      }
      router.push("/login");
      router.refresh();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }, [acknowledged, deletePassword, deletePhrase, logout, router]);

  const counts = job?.counts ?? {};

  return (
    <section className="mt-6 rounded-xl border border-stone-200 p-4 dark:border-stone-800">
      <h2 className="text-[15px] font-medium">我的数据</h2>
      <p className="mt-1 text-[12px] leading-6 text-stone-500 dark:text-stone-400">
        你可以随时导出或删除自己的数据。导出需要再次输入密码确认；删除会立即锁定账号，
        后台清理完成后无法登录、也不能恢复。
      </p>

      {notice ? (
        <p
          role="status"
          className={[
            "mt-3 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      {/* ---- 导出 ---- */}
      <div className="mt-5 rounded-lg border border-dashed border-stone-200 p-3 dark:border-stone-700">
        <h3 className="text-[13px] font-medium">导出我的数据</h3>
        <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
          包含：账号信息、偏好、衣物清单、穿搭历史、推荐反馈、个人模型配置的展示信息。
          <strong className="font-medium">不包含图片文件</strong>
          （只有“有没有图”的标记）、密码、会话令牌、API Key（明文或密文）与主密钥。
        </p>

        {job ? (
          <p className="mt-2 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
            最近一次：{formatTime(job.created_at)} · 状态{" "}
            {job.state === "ready" ? "可下载" : job.state === "expired" ? "已过期" : "生成失败"}
            {job.expires_at ? ` · 有效期至 ${formatTime(job.expires_at)}` : ""}
            {Object.keys(counts).length > 0
              ? ` · ${Object.entries(counts)
                  .map(([key, value]) => `${EXPORT_COUNT_LABELS[key] ?? key} ${value}`)
                  .join("，")}`
              : ""}
          </p>
        ) : null}

        <div className="mt-3 flex flex-wrap items-end gap-2">
          <label className="min-w-[180px] flex-1 text-[12px] text-stone-600 dark:text-stone-300">
            当前密码（用于确认本人）
            <input
              type="password"
              className={`${FIELD} mt-1`}
              aria-label="导出密码确认"
              autoComplete="current-password"
              value={exportPassword}
              onChange={(event) => setExportPassword(event.target.value)}
              disabled={busy !== null || deletionAccepted}
            />
          </label>
          <button
            type="button"
            className={BUTTON_PRIMARY}
            onClick={() => void handleExport()}
            disabled={busy !== null || deletionAccepted}
          >
            {busy === "export" ? "生成中…" : job?.state === "ready" ? "重新生成" : "生成导出"}
          </button>
          {job?.state === "ready" ? (
            <button
              type="button"
              className={BUTTON_GHOST}
              onClick={() => void handleDownload()}
              disabled={busy !== null || deletionAccepted}
            >
              {busy === "download" ? "下载中…" : "下载导出"}
            </button>
          ) : null}
        </div>
        <p className="mt-2 text-[11px] leading-5 text-stone-400">
          导出文件 24 小时后自动失效；下载链接需要登录，不能转发给别人使用。
        </p>
      </div>

      {/* ---- 删除 ---- */}
      <div className="mt-4 rounded-lg border border-red-200 p-3 dark:border-red-500/30">
        <h3 className="text-[13px] font-medium text-red-800 dark:text-red-300">删除账号</h3>
        <p className="mt-1 text-[11px] leading-5 text-stone-600 dark:text-stone-300">
          删除范围：衣物与图片、偏好、穿搭历史、推荐反馈、个人模型配置与选择、全部登录会话。
          <strong className="font-medium">不可恢复</strong>；已有的运维备份不会立即消失，
          具体保留期由备份策略决定。当前账号一旦受理就会被锁定。
        </p>

        {!deleteOpen ? (
          <button
            type="button"
            className={`${BUTTON_GHOST} mt-3`}
            onClick={() => setDeleteOpen(true)}
            disabled={deletionAccepted}
          >
            我开始删除流程
          </button>
        ) : (
          <div className="mt-3 space-y-2">
            <label className="block text-[12px] text-stone-600 dark:text-stone-300">
              输入「{DELETE_PHRASE}」以确认
              <input
                className={`${FIELD} mt-1`}
                aria-label="输入删除账号"
                value={deletePhrase}
                onChange={(event) => setDeletePhrase(event.target.value)}
                disabled={busy !== null || deletionAccepted}
              />
            </label>
            <label className="block text-[12px] text-stone-600 dark:text-stone-300">
              当前密码
              <input
                type="password"
                className={`${FIELD} mt-1`}
                aria-label="删除账号密码确认"
                autoComplete="current-password"
                value={deletePassword}
                onChange={(event) => setDeletePassword(event.target.value)}
                disabled={busy !== null || deletionAccepted}
              />
            </label>
            <label className="flex items-start gap-2 text-[12px] leading-5 text-stone-600 dark:text-stone-300">
              <input
                type="checkbox"
                className="mt-1"
                checked={acknowledged}
                onChange={(event) => setAcknowledged(event.target.checked)}
                disabled={busy !== null || deletionAccepted}
              />
              <span>我已理解：删除后无法恢复，也不能用同一个账号登录。</span>
            </label>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className={BUTTON_DANGER}
                onClick={() => void handleDelete()}
                disabled={busy !== null || deletionAccepted}
              >
                {busy === "delete" ? "受理中…" : "确认删除账号"}
              </button>
              <button
                type="button"
                className={BUTTON_GHOST}
                onClick={() => setDeleteOpen(false)}
                disabled={busy !== null || deletionAccepted}
              >
                取消
              </button>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
