"use client";

/**
 * 管理后台（Phase 16）：用户查询 / 停用恢复 / 撤销会话 / 注册开关 / 运行概览 / 审计。
 *
 * ## 三件刻意的事
 *
 * 1. **页面不自己判断权限**。这里只把 `/admin/*` 的响应当事实：拿到 403
 *    `admin_required` 就渲染"无权限"，拿到数据就渲染数据。前端隐藏入口从不被
 *    当作保护 —— 普通用户直接把地址敲进来，看到的也是这一屏。
 * 2. **每个危险动作都要"看过目标和后果"再按确认**。弹窗里必须同时出现
 *    "作用于谁"与"会发生什么"，并且要重新输入自己的密码（近期密码确认）。
 *    只有密码没有目标说明，会让人对着一个 `public_id` 按下去。
 * 3. **不显示任何被管理者的内容**。列表只有打码邮箱、角色、状态与时间；
 *    没有衣物、图片、偏好、穿搭、模型输入输出 —— 服务端也没有这些接口。
 */

import { PageIntro } from "@/components/page-intro";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  ApiError,
  NetworkError,
  adminAudit,
  adminActionLabel,
  adminDisableUser,
  adminEnableUser,
  adminOverview,
  adminRegistration,
  adminRevokeSessions,
  adminSetRegistration,
  adminUsers,
  type AdminAuditPage,
  type AdminOverview,
  type AdminUser,
  type AdminUserPage,
} from "@/lib/api";
import { ModelCatalogPanel } from "@/components/admin/model-catalog";
import { useAuth } from "@/lib/auth";

const PAGE_SIZE = 10;
const CARD =
  "rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3 py-1.5 text-[12px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";
const BUTTON_DANGER =
  "rounded-lg border border-red-300 px-3 py-1.5 text-[12px] text-red-700 transition-colors hover:bg-red-50 disabled:opacity-50 dark:border-red-500/40 dark:text-red-300 dark:hover:bg-red-500/10";
const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";

type Notice = { tone: "info" | "error"; text: string };

type PendingAction =
  | { kind: "disable"; user: AdminUser }
  | { kind: "enable"; user: AdminUser }
  | { kind: "revoke"; user: AdminUser }
  | { kind: "registration"; nextOpen: boolean };

const ACTION_COPY: Record<
  PendingAction["kind"],
  { title: string; confirm: string; consequences: string[] }
> = {
  disable: {
    title: "停用账号",
    confirm: "停用并踢下线",
    consequences: [
      "该账号所有设备**立即**失去访问权限，下一次请求就会被拒绝。",
      "该账号无法再登录，直到被恢复。",
      "衣物、图片、穿搭记录与偏好**全部保留**，不会删除任何数据。",
      "恢复后可以重新登录，但已撤销的会话不会复活。",
    ],
  },
  enable: {
    title: "恢复账号",
    confirm: "恢复账号",
    consequences: [
      "该账号可以重新登录。",
      "已撤销的会话**不会**恢复，对方需要重新输入密码。",
      "账号数据本来就一直在，恢复不会改变它们。",
    ],
  },
  revoke: {
    title: "撤销全部会话",
    confirm: "撤销会话",
    consequences: [
      "该账号当前所有设备立即下线。",
      "账号状态不变，对方可以立刻重新登录。",
      "适用于“疑似会话泄漏、但不想停用账号”的场景。",
    ],
  },
  registration: {
    title: "修改注册开关",
    confirm: "应用变更",
    consequences: [
      "该开关由**服务端**判定：关闭后直接调用注册接口也会被拒绝。",
      "关闭期间新账号只能由管理员用命令行工具创建。",
      "变更会写入审计（操作者、时间、结果）。",
    ],
  },
};

function formatTime(value: string | null): string {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "—";
  }
  return date.toLocaleString("zh-CN", { hour12: false });
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    return error.userMessageFor("admin");
  }
  if (error instanceof NetworkError) {
    return "无法连接后端服务，请确认 API 已启动";
  }
  return "操作未完成，请稍后重试";
}

export function AdminScreen() {
  const { status, me, connectionError, retry } = useAuth();

  const [phase, setPhase] = useState<"loading" | "ready" | "forbidden" | "error">("loading");
  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [page, setPage] = useState<AdminUserPage | null>(null);
  const [registration, setRegistration] = useState<{ open: boolean } | null>(null);
  const [audit, setAudit] = useState<AdminAuditPage | null>(null);
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [pending, setPending] = useState<PendingAction | null>(null);

  /**
   * 取数据（**不** setState）：把"取"与"落到界面"分开，既让首屏 effect 只做
   * "订阅外部系统"这一件事，也让每个按钮的刷新路径与首屏完全一致。
   */
  const fetchAll = useCallback(async (nextOffset: number, nextQuery: string) => {
    try {
      const [nextOverview, nextUsers, nextRegistration, nextAudit] = await Promise.all([
        adminOverview(),
        adminUsers({ q: nextQuery, limit: PAGE_SIZE, offset: nextOffset }),
        adminRegistration(),
        adminAudit(20),
      ]);
      return {
        ok: true as const,
        overview: nextOverview,
        page: nextUsers,
        registration: nextRegistration,
        audit: nextAudit,
      };
    } catch (error) {
      return { ok: false as const, error };
    }
  }, []);

  const applyResult = useCallback(
    (result: Awaited<ReturnType<typeof fetchAll>>) => {
      if (!result.ok) {
        if (result.error instanceof ApiError && result.error.status === 403) {
          // 走到这里就说明"这个会话不是管理员"。**不要**据此把用户送去登录页：
          // 他的身份是好的，只是没有权限。
          setPhase("forbidden");
          return;
        }
        setPhase("error");
        setNotice({ tone: "error", text: describeError(result.error) });
        return;
      }
      setOverview(result.overview);
      setPage(result.page);
      setRegistration(result.registration);
      setAudit(result.audit);
      setPhase("ready");
    },
    [],
  );

  // 首屏与每次显式操作共用同一条路径。`query` / `offset` 不作为依赖：
  // 搜索与翻页由用户动作显式触发，否则每敲一个字就会发一次请求。
  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    void fetchAll(0, "").then(applyResult);
  }, [status, fetchAll, applyResult]);

  const load = useCallback(
    (nextOffset: number, nextQuery: string) => {
      void fetchAll(nextOffset, nextQuery).then(applyResult);
    },
    [fetchAll, applyResult],
  );

  const total = page?.total ?? 0;
  const canPrev = offset > 0;
  const canNext = offset + PAGE_SIZE < total;

  const counts = useMemo(
    () => [
      { label: "用户总数", value: overview?.users.total ?? "—" },
      { label: "有效账号", value: overview?.users.active ?? "—" },
      { label: "有效管理员", value: overview?.users.admins ?? "—" },
      { label: "待删文件", value: overview?.cleanup.pending ?? "—" },
      { label: "删除失败(dead)", value: overview?.cleanup.dead ?? "—" },
    ],
    [overview],
  );

  if (status === "loading") {
    return <Frame><p className="text-[13px] text-stone-500">正在确认身份…</p></Frame>;
  }

  if (status === "unreachable") {
    return (
      <Frame>
        <p className="text-[13px] text-stone-600 dark:text-stone-300">
          {connectionError ?? "无法连接后端服务"}
        </p>
        <button type="button" onClick={() => void retry()} className={`${BUTTON_GHOST} mt-3`}>
          重试
        </button>
      </Frame>
    );
  }

  if (status === "anonymous") {
    return (
      <Frame>
        <p className="text-[14px] font-medium">需要先登录</p>
        <p className="mt-1 text-[13px] text-stone-600 dark:text-stone-400">
          管理后台只对管理员开放。请先用管理员账号登录。
        </p>
        <Link href="/login" className={`${BUTTON_PRIMARY} mt-3 inline-block`}>
          去登录
        </Link>
      </Frame>
    );
  }

  if (phase === "forbidden" || (me && me.role !== "admin")) {
    return (
      <Frame>
        <p className="text-[14px] font-medium">没有后台权限</p>
        <p className="mt-1 text-[13px] leading-6 text-stone-600 dark:text-stone-400">
          当前账号是普通用户。管理接口在服务端独立校验权限，隐藏入口并不构成保护，
          所以这里看到的是明确的拒绝，而不是一个空白页面。
        </p>
        <Link href="/wardrobe" className={`${BUTTON_GHOST} mt-3 inline-block`}>
          回到衣柜
        </Link>
      </Frame>
    );
  }

  if (phase === "loading") {
    return <Frame><p className="text-[13px] text-stone-500">正在加载运行概览…</p></Frame>;
  }

  return (
    <div className="wm-page wm-page-admin mx-auto w-full px-5 pb-16">
      <PageIntro kind="admin">
        <div>
          <h1 className="text-[22px] font-medium tracking-tight">管理工作台</h1>
          <p className="mt-1 text-[12px] text-stone-500 dark:text-stone-400">
            只读概览 + 账号操作。所有写操作都需要再次输入你自己的密码，并记入审计。
          </p>
        </div>
        <button
          type="button"
          onClick={() => {
            setNotice(null);
            void load(offset, query);
          }}
          className={BUTTON_GHOST}
        >
          刷新
        </button>
      </PageIntro>

      {notice ? (
        <p
          role="status"
          className={[
            "mt-4 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-stone-100 text-stone-700 dark:bg-stone-800 dark:text-stone-200",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      {/* 运行概览 */}
      <nav className="wm-section-nav" aria-label="管理分区">
        <a href="#overview-heading">运行概览</a><a href="#users-heading">用户管理</a>
        <a href="#model-catalog">模型目录</a><a href="#registration-heading">注册设置</a><a href="#audit-heading">操作审计</a>
      </nav>
      <section aria-labelledby="overview-heading" className="mt-6">
        <h2 id="overview-heading" className="text-[13px] font-medium text-stone-500 dark:text-stone-400">
          运行概览
        </h2>
        <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-5">
          {counts.map((entry) => (
            <div key={entry.label} className={CARD}>
              <p className="text-[11px] text-stone-500 dark:text-stone-400">{entry.label}</p>
              <p className="mt-1 text-[18px] font-medium tabular-nums">{entry.value}</p>
            </div>
          ))}
        </div>
        <div className={`${CARD} mt-2`}>
          <p className="text-[12px] text-stone-600 dark:text-stone-300">
            数据库：
            <span className="font-medium">
              {overview?.database.state ?? "—"}
            </span>
            {overview?.database.latency_ms != null ? (
              <span className="text-stone-500 dark:text-stone-400">
                （{overview.database.latency_ms} ms）
              </span>
            ) : null}
          </p>
          <div className="mt-3">
            <p className="text-[11px] text-stone-500 dark:text-stone-400">最近 Worker 任务</p>
            {overview && overview.recent_runs.length > 0 ? (
              <ul className="mt-1 divide-y divide-stone-200 dark:divide-stone-800">
                {overview.recent_runs.map((run) => (
                  <li
                    key={`${run.task}-${run.started_at}`}
                    className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-1.5 text-[12px]"
                  >
                    <span className="font-medium">{run.task}</span>
                    <span className="text-stone-500 dark:text-stone-400">
                      {run.status} · {run.duration_ms} ms · {formatTime(run.started_at)}
                      {run.error_class ? ` · ${run.error_class}` : ""}
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-1 text-[12px] text-stone-500 dark:text-stone-400">
                还没有执行记录（Worker 可能未启动）。
              </p>
            )}
          </div>
        </div>
      </section>

      {/* 注册开关 */}
      <section aria-labelledby="registration-heading" className="mt-8">
        <h2
          id="registration-heading"
          className="text-[13px] font-medium text-stone-500 dark:text-stone-400"
        >
          注册开关
        </h2>
        <div className={`${CARD} mt-2 flex flex-wrap items-center justify-between gap-3`}>
          <div>
            <p className="text-[13px] font-medium">
              当前状态：{registration?.open ? "开放自助注册" : "已关闭（只能由管理员建号）"}
            </p>
            <p className="mt-1 text-[12px] text-stone-500 dark:text-stone-400">
              受控试用期间应当关闭。关闭后即使有人直接调用注册接口也会失败。
            </p>
          </div>
          <button
            type="button"
            className={registration?.open ? BUTTON_DANGER : BUTTON_PRIMARY}
            onClick={() =>
              setPending({ kind: "registration", nextOpen: !(registration?.open ?? true) })
            }
          >
            {registration?.open ? "关闭注册" : "开放注册"}
          </button>
        </div>
      </section>

      <div id="model-catalog"><ModelCatalogPanel /></div>

      {/* 用户列表 */}
      <section aria-labelledby="users-heading" className="mt-8">
        <div className="flex flex-wrap items-end justify-between gap-2">
          <h2 id="users-heading" className="text-[13px] font-medium text-stone-500 dark:text-stone-400">
            用户
          </h2>
          <form
            className="flex w-full gap-2 sm:w-auto"
            onSubmit={(event) => {
              event.preventDefault();
              setOffset(0);
              setNotice(null);
              void load(0, query);
            }}
          >
            <label htmlFor="admin-search" className="sr-only">
              搜索用户
            </label>
            <input
              id="admin-search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="按展示名或 public_id 搜索"
              className={`${FIELD} sm:w-64`}
            />
            <button type="submit" className={BUTTON_GHOST}>
              搜索
            </button>
          </form>
        </div>

        <div className="mt-2 space-y-2">
          {page && page.items.length > 0 ? (
            page.items.map((user) => (
              <article key={user.public_id} className={CARD}>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="flex flex-wrap items-center gap-2 text-[13px] font-medium">
                      <span className="truncate">{user.display_name || "（无展示名）"}</span>
                      {user.role === "admin" ? (
                        <span className="rounded bg-stone-900 px-1.5 py-0.5 text-[10px] text-stone-50 dark:bg-stone-100 dark:text-stone-900">
                          管理员
                        </span>
                      ) : null}
                      <span
                        className={[
                          "rounded px-1.5 py-0.5 text-[10px]",
                          user.status === "active"
                            ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-500/15 dark:text-emerald-300"
                            : "bg-amber-100 text-amber-800 dark:bg-amber-500/15 dark:text-amber-300",
                        ].join(" ")}
                      >
                        {user.status === "active" ? "正常" : "已停用"}
                      </span>
                    </p>
                    <p className="mt-1 truncate font-mono text-[11px] text-stone-500 dark:text-stone-400">
                      {user.public_id}
                    </p>
                    <p className="mt-1 text-[11px] text-stone-500 dark:text-stone-400">
                      邮箱 {user.email_masked ?? "—"} · 注册 {formatTime(user.created_at)} · 最近活跃{" "}
                      {formatTime(user.last_seen_at)}
                    </p>
                  </div>
                  <div className="flex shrink-0 flex-wrap gap-2">
                    <button type="button" className={BUTTON_GHOST} onClick={() => setPending({ kind: "revoke", user })}>
                      撤销会话
                    </button>
                    {user.status === "active" ? (
                      <button
                        type="button"
                        className={BUTTON_DANGER}
                        onClick={() => setPending({ kind: "disable", user })}
                      >
                        停用
                      </button>
                    ) : (
                      <button
                        type="button"
                        className={BUTTON_PRIMARY}
                        onClick={() => setPending({ kind: "enable", user })}
                      >
                        恢复
                      </button>
                    )}
                  </div>
                </div>
              </article>
            ))
          ) : (
            <p className={CARD}>
              <span className="text-[12px] text-stone-500 dark:text-stone-400">
                没有匹配的用户。
              </span>
            </p>
          )}
        </div>

        <div className="mt-2 flex items-center justify-between text-[12px] text-stone-500 dark:text-stone-400">
          <span>
            共 {total} 个{offset > 0 ? ` · 从第 ${offset + 1} 个开始` : ""}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              className={BUTTON_GHOST}
              disabled={!canPrev}
              onClick={() => {
                const next = Math.max(0, offset - PAGE_SIZE);
                setOffset(next);
                void load(next, query);
              }}
            >
              上一页
            </button>
            <button
              type="button"
              className={BUTTON_GHOST}
              disabled={!canNext}
              onClick={() => {
                const next = offset + PAGE_SIZE;
                setOffset(next);
                void load(next, query);
              }}
            >
              下一页
            </button>
          </div>
        </div>
      </section>

      {/* 审计 */}
      <section aria-labelledby="audit-heading" className="mt-8">
        <h2 id="audit-heading" className="text-[13px] font-medium text-stone-500 dark:text-stone-400">
          最近操作审计
        </h2>
        <div className={`${CARD} mt-2 overflow-x-auto`}>
          {audit && audit.items.length > 0 ? (
            <ul className="divide-y divide-stone-200 dark:divide-stone-800">
              {audit.items.map((entry, index) => (
                <li
                  key={`${entry.created_at}-${index}`}
                  className="grid grid-cols-1 gap-x-3 gap-y-0.5 py-2 text-[12px] sm:grid-cols-[9rem_6rem_1fr_4rem]"
                >
                  <span className="tabular-nums text-stone-500 dark:text-stone-400">
                    {formatTime(entry.created_at)}
                  </span>
                  <span className="font-medium">{adminActionLabel(entry.action)}</span>
                  <span className="truncate font-mono text-[11px] text-stone-500 dark:text-stone-400">
                    {entry.target_public_id ?? "—"}
                  </span>
                  <span
                    className={
                      entry.result === "ok"
                        ? "text-emerald-700 dark:text-emerald-300"
                        : entry.result === "denied"
                          ? "text-amber-700 dark:text-amber-300"
                          : "text-red-700 dark:text-red-300"
                    }
                  >
                    {entry.result === "ok" ? "成功" : entry.result === "denied" ? "被拒绝" : "失败"}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-[12px] text-stone-500 dark:text-stone-400">还没有管理操作记录。</p>
          )}
        </div>
        <p className="mt-2 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
          审计只记录操作者与目标的 public_id、动作、时间、结果与请求 ID；
          不含邮箱、密码、令牌、IP 或任何用户内容。
        </p>
      </section>

      {pending ? (
        <ConfirmDialog
          action={pending}
          onClose={() => setPending(null)}
          onDone={(text) => {
            setPending(null);
            setNotice({ tone: "info", text });
            setOffset(0);
            void load(0, query);
          }}
        />
      ) : null}
    </div>
  );
}

function Frame({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto w-full max-w-3xl px-5 pt-14">
      <div className={CARD}>{children}</div>
    </div>
  );
}

/**
 * 危险操作的确认弹窗。
 *
 * 三件事必须同时出现：**作用于谁**（展示名 + public_id）、**会发生什么**（逐条写出）、
 * **本人确认**（重新输入当前密码）。缺任何一项，误操作的代价都会落在别人身上。
 */
function ConfirmDialog({
  action,
  onClose,
  onDone,
}: {
  action: PendingAction;
  onClose: () => void;
  onDone: (message: string) => void;
}) {
  const copy = ACTION_COPY[action.kind];
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);

  const target =
    action.kind === "registration"
      ? `全局注册开关 → ${action.nextOpen ? "开放" : "关闭"}`
      : `${action.user.display_name || "（无展示名）"} · ${action.user.public_id}`;

  async function run() {
    setBusy(true);
    setError(null);
    try {
      if (action.kind === "disable") {
        const result = await adminDisableUser(action.user.public_id, password);
        onDone(`已停用该账号，撤销了 ${result.revoked_sessions} 个会话。`);
      } else if (action.kind === "enable") {
        await adminEnableUser(action.user.public_id, password);
        onDone("已恢复该账号；对方需要重新登录。");
      } else if (action.kind === "revoke") {
        const result = await adminRevokeSessions(action.user.public_id, password);
        onDone(`已撤销 ${result.revoked_sessions} 个会话。`);
      } else {
        const result = await adminSetRegistration(action.nextOpen, password);
        onDone(result.open ? "注册已开放。" : "注册已关闭，新账号只能由管理员创建。");
      }
    } catch (caught) {
      setError(describeError(caught));
      setBusy(false);
    }
  }

  return (
    <div className="fixed inset-0 z-40 flex items-end justify-center bg-stone-900/40 p-3 sm:items-center">
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirm-title"
        className="w-full max-w-lg rounded-xl border border-stone-200 bg-white p-4 shadow-xl dark:border-stone-700 dark:bg-stone-900"
      >
        <h3 id="confirm-title" className="text-[15px] font-medium">
          {copy.title}
        </h3>
        <p className="mt-2 rounded-lg bg-stone-100 px-3 py-2 font-mono text-[11px] break-all text-stone-700 dark:bg-stone-800 dark:text-stone-200">
          {target}
        </p>
        <ul className="mt-3 list-disc space-y-1 pl-5 text-[12px] leading-6 text-stone-700 dark:text-stone-300">
          {copy.consequences.map((line) => (
            <li key={line}>{line.replace(/\*\*/g, "")}</li>
          ))}
        </ul>

        <label className="mt-4 block">
          <span className="mb-1 block text-[12px] text-stone-600 dark:text-stone-400">
            输入你自己的密码以确认
          </span>
          <input
            ref={inputRef}
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            className={FIELD}
            placeholder="当前账号的密码"
          />
        </label>

        {error ? (
          <p role="alert" className="mt-3 text-[12px] text-red-700 dark:text-red-300">
            {error}
          </p>
        ) : null}

        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <button type="button" className={BUTTON_GHOST} onClick={onClose} disabled={busy}>
            取消
          </button>
          <button
            type="button"
            className={action.kind === "enable" || (action.kind === "registration" && action.nextOpen) ? BUTTON_PRIMARY : BUTTON_DANGER}
            onClick={() => void run()}
            disabled={busy || password.length === 0}
          >
            {busy ? "执行中…" : copy.confirm}
          </button>
        </div>
      </div>
    </div>
  );
}
