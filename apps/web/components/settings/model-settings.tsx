"use client";

/**
 * 个人模型（BYOK）：添加、脱敏展示、测试、停用、删除，以及文本/视觉分别选择。
 *
 * ## 三条硬性界面约束
 *
 * 1. **密钥只在输入框里出现一次**：提交成功后立刻 `setApiKey("")`，不做任何本地
 *    持久化（不进 localStorage / sessionStorage / URL）。
 * 2. **不显示余额或账单**：我们没有向供应商查余额的接口，编一个数字比不显示更糟。
 *    只写清楚"个人 Key 调用，费用由该 Key 所属账号承担"。
 * 3. **测试连接是显式动作**：按钮旁边写明"会用一次真实请求，可能产生费用"。
 *    文本通过不等于能看图 —— 视觉状态单独展示，单独验证。
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import {
  ApiError,
  NetworkError,
  createPersonalModel,
  deletePersonalModel,
  modelsOverview,
  saveModelSelection,
  testPersonalModel,
  testPersonalModelVision,
  updatePersonalModel,
  type EffectiveModel,
  type ModelsOverview,
  type PersonalModelConfig,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

const CARD =
  "rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60";
const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3 py-1.5 text-[12px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";
const BUTTON_DANGER =
  "rounded-lg border border-red-300 px-3 py-1.5 text-[12px] text-red-700 transition-colors hover:bg-red-50 disabled:opacity-50 dark:border-red-500/40 dark:text-red-300 dark:hover:bg-red-500/10";

type Notice = { tone: "info" | "error"; text: string };

function describe(error: unknown, authenticated: boolean): string {
  if (error instanceof ApiError) {
    /*
     * `/models` 要求**正式会话**（`require_authenticated_session`）。开发身份
     * 下它同样返回 401，但用户此刻确实是"已登录"状态 —— 这时把 401 说成
     * "登录已失效，请重新登录"是在骗人：重新登录也解决不了。
     * 只有在应用层已经判定为未登录时，401 才是"会话过期"。
     */
    if (error.status === 401 && authenticated) {
      return "当前登录方式无法读取个人模型（开发身份不具备正式会话；用邮箱登录后可用）";
    }
    return error.userMessageFor("model");
  }
  if (error instanceof NetworkError) {
    return "无法连接后端服务，请确认 API 已启动";
  }
  return "操作未完成，请稍后重试";
}

function sourceLabel(side: EffectiveModel["text"]): string {
  if (side.source === "personal") {
    return side.label ? `个人：${side.label}` : "个人配置（不可用）";
  }
  if (side.source === "public") {
    return side.model ? `公共模型：${side.model}` : "公共模型（未配置）";
  }
  return "未选择";
}

const TEST_ERROR_HINTS: Record<string, string> = {
  truncated: "输出达到 max_tokens 上限被截断（连接与 Key 已通，不是认证问题）",
  empty_output: "模型没有返回文本（可能是思考占满预算或供应商空回）",
  auth_failed: "认证失败（Key 无效或没有该模型权限）",
  unavailable: "端点不可达或供应商暂时不可用",
  timeout: "调用超时",
  rate_limited: "被供应商限流",
  invalid_output: "返回内容不是约定的 JSON",
};

function describeTestError(category: string | null): string {
  const key = category ?? "unknown";
  return `${TEST_ERROR_HINTS[key] ?? "未知错误"}（${key}）`;
}

export function ModelSettings() {
  const { status: authStatus } = useAuth();
  const authenticated = authStatus === "authenticated";
  const [data, setData] = useState<ModelsOverview | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  // 新增表单
  const [providerId, setProviderId] = useState<number | "">("");
  const [modelKey, setModelKey] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [apiKey, setApiKey] = useState("");

  // 选择
  const [textChoice, setTextChoice] = useState("none");
  const [visionChoice, setVisionChoice] = useState("none");

  const [pendingDelete, setPendingDelete] = useState<number | null>(null);

  /** 取数据（**不** setState）：让首屏 effect 只做"订阅外部系统"这一件事。 */
  const fetchOverview = useCallback(async () => {
    try {
      return { ok: true as const, data: await modelsOverview() };
    } catch (error) {
      return { ok: false as const, error };
    }
  }, []);

  const applyOverview = useCallback(
    (result: Awaited<ReturnType<typeof fetchOverview>>) => {
      if (!result.ok) {
        setNotice({ tone: "error", text: describe(result.error, authenticated) });
        return;
      }
      const next = result.data;
      setData(next);
      const toChoice = (side: { source: string; config_id: number | null }) =>
        side.source === "personal" && side.config_id !== null
          ? `personal:${side.config_id}`
          : side.source;
      setTextChoice(toChoice(next.selection.text));
      setVisionChoice(toChoice(next.selection.vision));
    },
    [authenticated],
  );

  useEffect(() => {
    void fetchOverview().then(applyOverview);
  }, [fetchOverview, applyOverview]);

  const load = useCallback(async () => {
    applyOverview(await fetchOverview());
  }, [applyOverview, fetchOverview]);

  const provider = useMemo(
    () => data?.providers.find((item) => item.id === providerId) ?? null,
    [data, providerId],
  );

  async function addConfig(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!providerId || !modelKey.trim() || !displayName.trim() || !apiKey.trim()) {
      setNotice({ tone: "error", text: "供应商、模型、展示名称与 API Key 都要填" });
      return;
    }
    setBusy("create");
    setNotice(null);
    try {
      await createPersonalModel({
        provider_id: Number(providerId),
        model_key: modelKey.trim(),
        display_name: displayName.trim(),
        api_key: apiKey.trim(),
      });
      // 提交成功后立刻清空密钥输入：它不该在内存里多留一秒
      setApiKey("");
      setDisplayName("");
      setModelKey("");
      setNotice({
        tone: "info",
        text: "已保存。密钥已加密存储，之后不会再显示；需要更换请直接输入新的 Key。",
      });
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  async function runTest(config: PersonalModelConfig) {
    setBusy(`test:${config.id}`);
    setNotice(null);
    try {
      const result = await testPersonalModel(config.id);
      setNotice(
        result.status === "ok"
          ? {
              tone: "info",
              text: `连接成功：${result.provider} / ${result.model}，${result.latency_ms ?? 0} ms。文本可用，视觉能力仍需单独测试。`,
            }
          : {
              tone: "error",
              text: `连接失败：${describeTestError(result.error_class)}。`,
            },
      );
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  async function runVisionTest(config: PersonalModelConfig, file: File) {
    setBusy(`vision:${config.id}`);
    setNotice(null);
    try {
      const result = await testPersonalModelVision(config.id, file);
      setNotice(
        result.status === "ok"
          ? {
              tone: "info",
              text: `视觉可用：${result.provider} / ${result.model}，${result.latency_ms ?? 0} ms。已标记为「视觉已验证」。`,
            }
          : {
              tone: "error",
              text: `视觉测试失败：${describeTestError(result.error_class)}。该模型仍标记为「未验证视觉」。`,
            },
      );
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  async function toggleEnabled(config: PersonalModelConfig) {
    setBusy(`toggle:${config.id}`);
    setNotice(null);
    try {
      await updatePersonalModel(config.id, { enabled: !config.enabled });
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  async function remove(config: PersonalModelConfig) {
    setBusy(`delete:${config.id}`);
    setNotice(null);
    try {
      await deletePersonalModel(config.id);
      setPendingDelete(null);
      setNotice({ tone: "info", text: `已删除「${config.display_name}」及其密钥。` });
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  async function saveSelection() {
    setBusy("selection");
    setNotice(null);
    const toSide = (choice: string) => {
      if (choice.startsWith("personal:")) {
        return { source: "personal" as const, config_id: Number(choice.split(":")[1]) };
      }
      if (choice === "public") {
        return { source: "public" as const, config_id: null };
      }
      return { source: "none" as const, config_id: null };
    };
    try {
      await saveModelSelection({ text: toSide(textChoice), vision: toSide(visionChoice) });
      setNotice({ tone: "info", text: "已保存模型选择。" });
      await load();
    } catch (error) {
      setNotice({ tone: "error", text: describe(error, authenticated) });
    } finally {
      setBusy(null);
    }
  }

  const disabled = busy !== null;
  const byokEnabled = data?.personal_keys_enabled ?? false;

  return (
    <section aria-label="个人模型" className={`${CARD} mt-4`}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-[13px] font-medium">个人模型（自带 API Key）</h2>
        <span className="text-[11px] text-stone-500 dark:text-stone-400">
          {byokEnabled ? "密钥加密存储，仅本人可用" : "服务端未启用密钥加密，暂不可用"}
        </span>
      </div>
      <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        用你自己的 Key 调用。<strong className="font-medium">费用由该 Key 所属账号承担</strong>
        ，我们无法查询你的余额或账单。选定的模型只决定「用哪个端点」，
        不会自动发送图片、偏好或历史 ——
        仍需要你在顾问页勾选增强、或在衣柜里主动点识别。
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

      {/* 当前生效 */}
      <div className="mt-4 grid gap-2 sm:grid-cols-2">
        <div className="rounded-lg border border-stone-200 px-3 py-2 dark:border-stone-800">
          <p className="text-[11px] text-stone-500 dark:text-stone-400">推荐与解释用</p>
          <p className="mt-0.5 text-[13px]">{sourceLabel(data?.effective.text ?? { source: "none", config_id: null, label: null, model: null, enabled: false, vision_verified: false })}</p>
        </div>
        <div className="rounded-lg border border-stone-200 px-3 py-2 dark:border-stone-800">
          <p className="text-[11px] text-stone-500 dark:text-stone-400">照片识别用</p>
          <p className="mt-0.5 text-[13px]">{sourceLabel(data?.effective.vision ?? { source: "none", config_id: null, label: null, model: null, enabled: false, vision_verified: false })}</p>
        </div>
      </div>

      {/* 我的配置 */}
      <div className="mt-4 space-y-2">
        {data && data.configs.length > 0 ? (
          data.configs.map((config) => (
            <div
              key={config.id}
              className="rounded-lg border border-stone-200 p-3 dark:border-stone-800"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="flex flex-wrap items-center gap-2 text-[13px] font-medium">
                    <span className="truncate">{config.display_name}</span>
                    {!config.enabled ? (
                      <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] text-amber-800 dark:bg-amber-500/15 dark:text-amber-300">
                        已停用
                      </span>
                    ) : null}
                    <span
                      className={[
                        "rounded px-1.5 py-0.5 text-[10px]",
                        config.vision_verified
                          ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-500/15 dark:text-emerald-300"
                          : "bg-stone-100 text-stone-600 dark:bg-stone-800 dark:text-stone-300",
                      ].join(" ")}
                    >
                      {config.vision_verified ? "视觉已验证" : "视觉未验证"}
                    </span>
                  </p>
                  <p className="mt-1 text-[11px] text-stone-500 dark:text-stone-400">
                    {config.provider_name} · {config.model_display_name}（{config.model_key}）
                  </p>
                  <p className="mt-0.5 text-[11px] text-stone-500 dark:text-stone-400">
                    密钥 已配置（不回显） · 最近测试{" "}
                    {config.last_test_at
                      ? `${config.last_test_status === "ok" ? "成功" : "失败（" + (config.last_test_error_class ?? "unknown") + "）"}`
                      : "尚未测试"}
                  </p>
                </div>
                <div className="flex shrink-0 flex-wrap gap-2">
                  <button
                    type="button"
                    className={BUTTON_GHOST}
                    disabled={disabled}
                    onClick={() => void runTest(config)}
                  >
                    {busy === `test:${config.id}` ? "测试中…" : "测试连接"}
                  </button>
                  <label
                    className={[
                      "cursor-pointer rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800",
                      disabled ? "pointer-events-none opacity-50" : "",
                    ].join(" ")}
                  >
                    {busy === `vision:${config.id}` ? "识别中…" : "测试看图"}
                    <input
                      type="file"
                      accept="image/jpeg,image/png"
                      className="sr-only"
                      disabled={disabled}
                      onChange={(event) => {
                        const file = event.target.files?.[0];
                        event.target.value = "";
                        if (file) {
                          void runVisionTest(config, file);
                        }
                      }}
                    />
                  </label>
                  <button
                    type="button"
                    className={BUTTON_GHOST}
                    disabled={disabled}
                    onClick={() => void toggleEnabled(config)}
                  >
                    {config.enabled ? "停用" : "启用"}
                  </button>
                  {pendingDelete === config.id ? (
                    <button
                      type="button"
                      className={BUTTON_DANGER}
                      disabled={disabled}
                      onClick={() => void remove(config)}
                    >
                      {busy === `delete:${config.id}` ? "删除中…" : "确认删除"}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className={BUTTON_DANGER}
                      disabled={disabled}
                      onClick={() => setPendingDelete(config.id)}
                    >
                      删除
                    </button>
                  )}
                </div>
              </div>
              {pendingDelete === config.id ? (
                <p className="mt-2 text-[11px] leading-5 text-red-700 dark:text-red-300">
                  删除会同时清掉密钥且无法恢复；如果它正被选中，选择会回到「未选择」。
                </p>
              ) : null}
            </div>
          ))
        ) : (
          <p className="rounded-lg border border-dashed border-stone-200 px-3 py-2 text-[12px] text-stone-400 dark:border-stone-700">
            还没有个人模型配置。
          </p>
        )}
      </div>

      {/* 添加 */}
      <form
        className="mt-4 rounded-lg border border-dashed border-stone-300 p-3 dark:border-stone-700"
        onSubmit={(event) => void addConfig(event)}
      >
        <p className="text-[12px] font-medium">添加一个</p>
        <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
          端点由管理员维护；本轮不开放自由填写地址。保存不会发起任何请求 ——
          要确认能不能用，请保存后点「测试连接」。
        </p>
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          <label className="block">
            <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
              供应商
            </span>
            <select
              className={FIELD}
              value={providerId}
              onChange={(event) => {
                const next = event.target.value;
                setProviderId(next ? Number(next) : "");
                setModelKey("");
              }}
              aria-label="模型供应商"
              disabled={!byokEnabled || disabled}
            >
              <option value="">选择供应商</option>
              {data?.providers.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.display_name}
                </option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
              模型
            </span>
            <select
              className={FIELD}
              value={modelKey}
              onChange={(event) => setModelKey(event.target.value)}
              aria-label="模型标识"
              disabled={!provider || disabled}
            >
              <option value="">选择模型</option>
              {provider?.models.map((entry) => (
                <option key={entry.id} value={entry.model_key}>
                  {entry.display_name}
                  {entry.supports_vision ? "（支持图片）" : ""}
                </option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
              展示名称
            </span>
            <input
              className={FIELD}
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
              maxLength={64}
              placeholder="例如：我的 DeepSeek"
              aria-label="模型展示名称"
              disabled={!byokEnabled || disabled}
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
              API Key（保存后不再显示）
            </span>
            <input
              className={FIELD}
              type="password"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              maxLength={512}
              autoComplete="off"
              spellCheck={false}
              placeholder="只提交一次，不写入浏览器存储"
              aria-label="模型 API Key"
              disabled={!byokEnabled || disabled}
            />
          </label>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="submit"
            className={BUTTON_PRIMARY}
            disabled={!byokEnabled || disabled}
          >
            {busy === "create" ? "保存中…" : "保存配置"}
          </button>
          <span className="text-[11px] text-stone-500 dark:text-stone-400">
            个人 Key 调用，费用由该 Key 所属账号承担；Key 只会发送到 HTTPS 端点
          </span>
        </div>
      </form>

      {/* 选择 */}
      <div className="mt-4 grid gap-2 sm:grid-cols-2">
        <label className="block">
          <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
            推荐与解释使用
          </span>
          <select
            className={FIELD}
            value={textChoice}
            onChange={(event) => setTextChoice(event.target.value)}
            aria-label="文本模型选择"
            disabled={disabled}
          >
            <option value="none">不使用（始终用规则结果）</option>
            <option value="public" disabled={!data?.effective.public_available}>
              公共模型{data?.effective.public_available ? "" : "（不可用）"}
            </option>
            {data?.configs.map((config) => (
              <option key={config.id} value={`personal:${config.id}`}>
                个人：{config.display_name}
                {config.enabled ? "" : "（已停用）"}
              </option>
            ))}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-[11px] text-stone-500 dark:text-stone-400">
            照片识别使用
          </span>
          <select
            className={FIELD}
            value={visionChoice}
            onChange={(event) => setVisionChoice(event.target.value)}
            aria-label="视觉模型选择"
            disabled={disabled}
          >
            <option value="none">不使用（识别按钮保持禁用）</option>
            <option value="public" disabled={!data?.effective.public_available}>
              公共模型{data?.effective.public_available ? "" : "（不可用）"}
            </option>
            {data?.configs.map((config) => (
              <option key={config.id} value={`personal:${config.id}`}>
                个人：{config.display_name}
                {config.vision_verified ? "（视觉已验证）" : "（视觉未验证）"}
              </option>
            ))}
          </select>
        </label>
      </div>
      <button
        type="button"
        className={`mt-2 ${BUTTON_PRIMARY}`}
        disabled={disabled}
        onClick={() => void saveSelection()}
      >
        {busy === "selection" ? "保存中…" : "保存模型选择"}
      </button>
      <p className="mt-2 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        没有选择时的差别：选「不使用」我们不会调用任何模型，规则推荐与手动录入照常可用；
        选个人配置后如果它不可用，本次会**降级为规则结果**，不会改用公共 Key。
      </p>
    </section>
  );
}

export default ModelSettings;
