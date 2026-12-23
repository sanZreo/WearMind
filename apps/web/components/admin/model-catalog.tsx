"use client";

/**
 * 管理端：模型供应商目录（BYOK 的可选端点）。
 *
 * ## 这里看不到任何用户的配置

 * 组件只调用 `/admin/model-providers` —— 服务端也没有"列出用户模型配置"的端点。
 * 管理员能改的是"哪些端点可以绑 Key"，不能改的是"别人绑了什么"。
 */

import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  NetworkError,
  adminCreateProvider,
  adminModelProviders,
  adminSetPublicModel,
  adminUpdateProvider,
  type AdminProvider,
  type AdminProviderList,
} from "@/lib/api";

const CARD =
  "rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60";
const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3 py-1.5 text-[12px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    return error.userMessageFor("admin");
  }
  if (error instanceof NetworkError) {
    return "无法连接后端服务，请确认 API 已启动";
  }
  return "操作未完成，请稍后重试";
}

export function ModelCatalogPanel() {
  const [data, setData] = useState<AdminProviderList | null>(null);
  const [notice, setNotice] = useState<{ tone: "info" | "error"; text: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // 目录写操作（新增/修改端点）与用户管理一样需要"近期密码确认"；
  // 一个输入框服务整个面板，不随每次操作清空。
  const [password, setPassword] = useState("");

  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [localService, setLocalService] = useState(false);
  const [modelDraft, setModelDraft] = useState<Record<number, { key: string; label: string; vision: boolean }>>({});

  const fetchList = useCallback(async () => {
    try {
      return { ok: true as const, data: await adminModelProviders() };
    } catch (error) {
      return { ok: false as const, error };
    }
  }, []);

  const apply = useCallback((result: Awaited<ReturnType<typeof fetchList>>) => {
    if (!result.ok) {
      setNotice({ tone: "error", text: describe(result.error) });
      return;
    }
    setData(result.data);
  }, []);

  useEffect(() => {
    void fetchList().then(apply);
  }, [apply, fetchList]);

  const reload = useCallback(async () => {
    apply(await fetchList());
  }, [apply, fetchList]);

  async function togglePublic() {
    if (!data) return;
    setBusy("public");
    try {
      await adminSetPublicModel(!data.public_model_enabled);
      await reload();
      setNotice({
        tone: "info",
        text: data.public_model_enabled
          ? "已关闭公共模型：用户即使选了它也会退回规则结果。"
          : "已允许使用公共模型。",
      });
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }

  async function patchProvider(
    provider: AdminProvider,
    patch: Omit<Parameters<typeof adminUpdateProvider>[1], "confirm_password">,
  ) {
    if (!password) {
      setNotice({ tone: "error", text: "请先在上方输入管理密码再修改目录" });
      return;
    }
    setBusy(`provider:${provider.id}`);
    try {
      await adminUpdateProvider(provider.id, { ...patch, confirm_password: password });
      await reload();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }

  async function addProvider(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!slug.trim() || !name.trim() || !baseUrl.trim()) {
      setNotice({ tone: "error", text: "slug、名称与地址都要填" });
      return;
    }
    if (!password) {
      setNotice({ tone: "error", text: "请先输入管理密码" });
      return;
    }
    setBusy("create");
    try {
      await adminCreateProvider({
        slug: slug.trim(),
        display_name: name.trim(),
        base_url: baseUrl.trim(),
        is_local_service: localService,
        confirm_password: password,
      });
      setSlug("");
      setName("");
      setBaseUrl("");
      setLocalService(false);
      setNotice({ tone: "info", text: "已添加端点。记得再给它加至少一个模型。" });
      await reload();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error) });
    } finally {
      setBusy(null);
    }
  }

  async function addModel(provider: AdminProvider) {
    const draft = modelDraft[provider.id];
    if (!draft?.key.trim()) {
      setNotice({ tone: "error", text: "先填模型标识" });
      return;
    }
    const existing = provider.models.map((model) => ({
      model_key: model.model_key,
      display_name: model.display_name,
      supports_vision: model.supports_vision,
      enabled: model.enabled,
    }));
    await patchProvider(provider, {
      models: [
        ...existing,
        {
          model_key: draft.key.trim(),
          display_name: draft.label.trim() || draft.key.trim(),
          supports_vision: draft.vision,
          enabled: true,
        },
      ],
    });
    setModelDraft((previous) => ({ ...previous, [provider.id]: { key: "", label: "", vision: false } }));
  }

  const disabled = busy !== null;

  return (
    <section aria-labelledby="model-catalog-heading" className="mt-8">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <h2
          id="model-catalog-heading"
          className="text-[13px] font-medium text-stone-500 dark:text-stone-400"
        >
          模型供应商目录
        </h2>
        <button type="button" className={BUTTON_GHOST} disabled={disabled} onClick={() => void togglePublic()}>
          {data?.public_model_enabled ? "关闭公共模型" : "允许公共模型"}
        </button>
      </div>
      <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        这里决定「用户能把 Key 绑到哪些端点」。地址由你维护，用户不能自填 ——
        未完成 SSRF 防护前不开放自由地址。目录里看不到任何人的 Key。
        已有用户绑定了 Key 的端点不能原地改地址（需新建端点让用户重选）。
        <strong className="font-medium">个人 Key 只发送到 HTTPS 端点</strong>
        ；本机 HTTP 端点可以登记在目录里，但不能绑定个人 Key。
      </p>

      <div className="mt-2 max-w-xs">
        <label className="block text-[11px] font-medium text-stone-600 dark:text-stone-300">
          管理密码（目录改动需确认）
          <input
            type="password"
            autoComplete="current-password"
            className={`${FIELD} mt-1`}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            disabled={disabled}
          />
        </label>
      </div>

      {notice ? (
        <p
          role="status"
          className={[
            "mt-2 rounded-lg px-3 py-2 text-[12px] leading-6",
            notice.tone === "error"
              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300",
          ].join(" ")}
        >
          {notice.text}
        </p>
      ) : null}

      <div className="mt-2 space-y-2">
        {data?.providers.map((provider) => (
          <article key={provider.id} className={CARD}>
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <p className="flex flex-wrap items-center gap-2 text-[13px] font-medium">
                  <span className="truncate">{provider.display_name}</span>
                  <span className="font-mono text-[10px] text-stone-500">{provider.slug}</span>
                  {provider.enabled ? null : (
                    <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] text-amber-800 dark:bg-amber-500/15 dark:text-amber-300">
                      已停用
                    </span>
                  )}
                  {provider.allow_personal_key ? null : (
                    <span className="rounded bg-stone-100 px-1.5 py-0.5 text-[10px] text-stone-600 dark:bg-stone-800 dark:text-stone-300">
                      不接受个人 Key
                    </span>
                  )}
                  {provider.is_local_service ? (
                    <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] text-sky-800 dark:bg-sky-500/15 dark:text-sky-300">
                      本机服务（不支持个人 Key）
                    </span>
                  ) : null}
                </p>
                <p className="mt-1 truncate font-mono text-[11px] text-stone-500 dark:text-stone-400">
                  {provider.base_url}
                </p>
              </div>
              <div className="flex max-w-full shrink-0 flex-wrap gap-2">
                <button
                  type="button"
                  className={BUTTON_GHOST}
                  disabled={disabled}
                  onClick={() => void patchProvider(provider, { enabled: !provider.enabled })}
                >
                  {provider.enabled ? "停用端点" : "启用端点"}
                </button>
                <button
                  type="button"
                  className={BUTTON_GHOST}
                  disabled={disabled || provider.base_url.startsWith("http://")}
                  title={
                    provider.base_url.startsWith("http://")
                      ? "HTTP 端点不支持个人 Key"
                      : undefined
                  }
                  onClick={() =>
                    void patchProvider(provider, {
                      allow_personal_key: !provider.allow_personal_key,
                    })
                  }
                >
                  {provider.base_url.startsWith("http://")
                    ? "HTTP 不支持个人 Key"
                    : provider.allow_personal_key
                      ? "禁止个人 Key"
                      : "允许个人 Key"}
                </button>
                <button
                  type="button"
                  className={BUTTON_GHOST}
                  disabled={disabled}
                  onClick={() =>
                    void patchProvider(provider, {
                      is_local_service: !provider.is_local_service,
                    })
                  }
                >
                  {provider.is_local_service ? "取消本机标记" : "标记本机服务"}
                </button>
              </div>
            </div>

            <ul className="mt-2 space-y-1">
              {provider.models.map((model) => (
                <li key={model.id} className="flex flex-wrap items-center gap-2 text-[12px]">
                  <span className="font-mono text-[11px]">{model.model_key}</span>
                  <span className="text-stone-500 dark:text-stone-400">{model.display_name}</span>
                  {model.supports_vision ? (
                    <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] text-emerald-800 dark:bg-emerald-500/15 dark:text-emerald-300">
                      图片
                    </span>
                  ) : null}
                  {model.enabled ? null : (
                    <span className="text-[10px] text-amber-700 dark:text-amber-400">已停用</span>
                  )}
                  <button
                    type="button"
                    className="text-[11px] underline disabled:opacity-50"
                    disabled={disabled}
                    onClick={() =>
                      void patchProvider(provider, {
                        models: provider.models.map((entry) => ({
                          model_key: entry.model_key,
                          display_name: entry.display_name,
                          supports_vision: entry.supports_vision,
                          enabled: entry.id === model.id ? !entry.enabled : entry.enabled,
                        })),
                      })
                    }
                  >
                    {model.enabled ? "停用" : "启用"}
                  </button>
                </li>
              ))}
              {provider.models.length === 0 ? (
                <li className="text-[11px] text-stone-400">还没有模型</li>
              ) : null}
            </ul>

            <div className="mt-2 flex flex-wrap items-end gap-2">
              <input
                className={`${FIELD} sm:w-40`}
                placeholder="模型标识"
                aria-label={`${provider.slug} 模型标识`}
                value={modelDraft[provider.id]?.key ?? ""}
                onChange={(event) =>
                  setModelDraft((previous) => ({
                    ...previous,
                    [provider.id]: {
                      key: event.target.value,
                      label: previous[provider.id]?.label ?? "",
                      vision: previous[provider.id]?.vision ?? false,
                    },
                  }))
                }
                disabled={disabled}
              />
              <input
                className={`${FIELD} sm:w-40`}
                placeholder="展示名"
                aria-label={`${provider.slug} 模型展示名`}
                value={modelDraft[provider.id]?.label ?? ""}
                onChange={(event) =>
                  setModelDraft((previous) => ({
                    ...previous,
                    [provider.id]: {
                      key: previous[provider.id]?.key ?? "",
                      label: event.target.value,
                      vision: previous[provider.id]?.vision ?? false,
                    },
                  }))
                }
                disabled={disabled}
              />
              <label className="flex items-center gap-1.5 text-[11px] text-stone-600 dark:text-stone-300">
                <input
                  type="checkbox"
                  className="h-3.5 w-3.5"
                  checked={modelDraft[provider.id]?.vision ?? false}
                  onChange={(event) =>
                    setModelDraft((previous) => ({
                      ...previous,
                      [provider.id]: {
                        key: previous[provider.id]?.key ?? "",
                        label: previous[provider.id]?.label ?? "",
                        vision: event.target.checked,
                      },
                    }))
                  }
                  disabled={disabled}
                />
                支持图片
              </label>
              <button
                type="button"
                className={BUTTON_GHOST}
                disabled={disabled}
                onClick={() => void addModel(provider)}
              >
                添加模型
              </button>
            </div>
          </article>
        ))}
      </div>

      <form className={`${CARD} mt-2`} onSubmit={(event) => void addProvider(event)}>
        <p className="text-[12px] font-medium">新增端点</p>
        <div className="mt-2 grid gap-2 sm:grid-cols-3">
          <input
            className={FIELD}
            placeholder="slug（小写字母/数字/连字符）"
            aria-label="供应商 slug"
            value={slug}
            onChange={(event) => setSlug(event.target.value)}
            disabled={disabled}
          />
          <input
            className={FIELD}
            placeholder="展示名称"
            aria-label="供应商名称"
            value={name}
            onChange={(event) => setName(event.target.value)}
            disabled={disabled}
          />
          <input
            className={FIELD}
            placeholder="https://api.example.com/v1"
            aria-label="供应商地址"
            value={baseUrl}
            onChange={(event) => setBaseUrl(event.target.value)}
            disabled={disabled}
          />
        </div>
        <label className="mt-2 flex items-center gap-1.5 text-[11px] text-stone-600 dark:text-stone-300">
          <input
            type="checkbox"
            className="h-3.5 w-3.5"
            checked={localService}
            onChange={(event) => setLocalService(event.target.checked)}
            disabled={disabled}
          />
          本机 / 内网服务（HTTP；不能绑定个人 Key，个人 Key 仅限 HTTPS）
        </label>
        <button type="submit" className={`mt-2 ${BUTTON_PRIMARY}`} disabled={disabled}>
          {busy === "create" ? "添加中…" : "添加端点"}
        </button>
        <p className="mt-2 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
          地址必须写到 `/v1`（适配器会自己拼 `/chat/completions`）。本机 Ollama
          这类回环地址只能由你在这里登记并勾选「本机服务」；它不接受个人 Key，
          本机模型的认证方案后续单独提供。
        </p>
      </form>
    </section>
  );
}

export default ModelCatalogPanel;
