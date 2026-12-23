"use client";

/**
 * 单件衣物录入：照片/一句话 → 草稿 → 编辑 → 确认保存（Phase 9）。
 *
 * ## 为什么草稿必须是独立的一步
 *
 * 识别结果**不是**衣物。它可能只给出类别、颜色，可能什么都不确定。直接落库会留下
 * 一堆"没有名字的衣物"，而且用户没有任何机会纠正。所以这里的三步是硬性的：
 * 拿草稿 → 人改 → 点保存。保存走的是**既有的** `POST /items`，不是新造一个写入路径。
 *
 * ## 三条界面约束
 *
 * 1. **确定度必须可见**：每个字段旁边标「确定 / 待确认 / 未识别」，
 *    不写百分比（后端没有这个数，写出来就是编的）。
 * 2. **Fake 必须自曝**：`origin=fake` 时显示"测试数据（非真实识别）"，
 *    否则开发和演示时最容易把它当成真的识别效果。
 * 3. **识别不可用不影响录入**：没有视觉模型时按钮禁用并给出原因，
 *    文字与手动填写照常可用 —— 这是默认状态，不该让用户卡住。
 */

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  ApiError,
  CONFIDENCE_LABELS,
  DRAFT_ORIGIN_LABELS,
  ITEM_CATEGORIES,
  NetworkError,
  billingNote,
  request,
  type DraftAsset,
  type DraftCapability,
  type DraftConfidence,
  type Item,
  type ItemCategory,
  type ItemDraft,
  type RecommendationModelUsage,
  type VisionDraftResult,
} from "@/lib/api";

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";
const BUTTON_PRIMARY =
  "rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900";
const BUTTON_GHOST =
  "rounded-lg border border-stone-300 px-3 py-2 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

type Notice = { tone: "error" | "info"; text: string };

/** 三档确定度 → 颜色。`unknown` 与 `uncertain` 都不该看起来像"已确认"。 */
const CONFIDENCE_CLASS: Record<DraftConfidence, string> = {
  certain: "text-stone-500 dark:text-stone-400",
  uncertain: "text-amber-700 dark:text-amber-400",
  unknown: "text-stone-400 dark:text-stone-500",
};

export function ItemDraftPanel({ onCreated }: { onCreated: (item: Item) => void }) {
  const [capability, setCapability] = useState<DraftCapability | null>(null);
  const [description, setDescription] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [draft, setDraft] = useState<ItemDraft | null>(null);
  const [name, setName] = useState("");
  const [category, setCategory] = useState<ItemCategory | "">("");
  const [color, setColor] = useState("");
  const [busy, setBusy] = useState<null | "text" | "vision" | "save" | "reupload">(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  /**
   * "衣物已经建好、只是图片没传上去"。
   *
   * 这个状态存在的唯一目的，是**不要让同一次录入再走一遍创建**：衣物已经落库了，
   * 再点一次"保存到衣柜"就会得到两件一模一样的衣物，而用户以为自己在修图。
   * 所以一旦进入这个状态，主按钮就换成"重试上传图片"，创建入口被隐藏。
   */
  const [pendingImage, setPendingImage] = useState<{ id: number; name: string } | null>(null);
  /**
   * "我确认把这张照片发给这个模型"。
   *
   * 识别是**一次真实外发**：图片会离开这台机器。默认不勾、换图后自动取消，
   * 就是为了让"发出去"永远由人按一次，而不是点一下"识别"就顺带发生。
   */
  const [sendConfirmed, setSendConfirmed] = useState(false);
  /** 上一次识别的真实用量；只用于展示，不做任何估算。 */
  const [usage, setUsage] = useState<RecommendationModelUsage | null>(null);
  const fileInput = useRef<HTMLInputElement | null>(null);

  const reportError = useCallback((error: unknown, context: "draft" | "item") => {
    if (error instanceof ApiError) {
      setNotice({ tone: "error", text: error.userMessageFor(context) });
      return;
    }
    if (error instanceof NetworkError) {
      setNotice({ tone: "error", text: "无法连接后端服务，请确认本地 API 已启动" });
      return;
    }
    setNotice({ tone: "error", text: "操作未完成，请稍后重试" });
  }, []);

  /** 能力探测的"重试计数"。放在 state 里，effect 只依赖它，不在 effect 里同步 setState。 */
  const [capabilityTick, setCapabilityTick] = useState(0);

  useEffect(() => {
    let live = true;
    request<DraftCapability>("/drafts/capability")
      .then((value) => {
        if (live) setCapability(value);
      })
      .catch(() => {
        // 拿不到能力信息时按"不可用"处理：宁可让人手动填，也不要给一个点不动的按钮
        if (live) setCapability(null);
      });
    return () => {
      live = false;
    };
  }, [capabilityTick]);

  /** 把草稿装进可编辑状态。**不清空用户已填的内容**，只覆盖草稿给出的部分。 */
  const applyDraft = useCallback((next: ItemDraft) => {
    setDraft(next);
    if (next.name) {
      setName(next.name);
    }
    if (next.category) {
      setCategory(next.category);
    }
    if (next.color) {
      setColor(next.color);
    }
  }, []);

  const generateFromText = useCallback(async () => {
    if (busy !== null) return;
    const text = description.trim();
    if (!text) {
      setNotice({ tone: "error", text: "先写一句描述，例如「白色棉质衬衫」" });
      return;
    }
    setBusy("text");
    setNotice(null);
    try {
      const result = await request<ItemDraft>("/drafts", {
        method: "POST",
        body: JSON.stringify({
          description: text,
          category: category || undefined,
          color: color.trim() || undefined,
        }),
      });
      applyDraft(result);
      setNotice({
        tone: "info",
        text: "已生成草稿。确认或修改下面的字段，再点「保存到衣柜」。",
      });
    } catch (error) {
      reportError(error, "draft");
    } finally {
      setBusy(null);
    }
  }, [applyDraft, busy, category, color, description, reportError]);

  const recognize = useCallback(async () => {
    if (busy !== null) return;
    if (!file) {
      setNotice({ tone: "error", text: "先选择一张照片（JPEG / PNG）" });
      return;
    }
    if (!sendConfirmed) {
      setNotice({ tone: "error", text: "请先确认这张照片可以发送给所选模型" });
      return;
    }
    if (capability && file.size > capability.max_asset_bytes) {
      setNotice({ tone: "error", text: "图片超过大小上限，请换一张更小的照片" });
      return;
    }

    setBusy("vision");
    setNotice(null);
    setUsage(null);
    try {
      const form = new FormData();
      form.append("file", file);
      const asset = await request<DraftAsset>("/drafts/images", {
        method: "POST",
        body: form,
      });
      const result = await request<VisionDraftResult>("/drafts/recognize", {
        method: "POST",
        body: JSON.stringify({ asset_id: asset.asset_id }),
      });

      if (result.status === "ok" && result.draft) {
        applyDraft(result.draft);
        setUsage(result.model);
        setNotice({
          tone: "info",
          text:
            result.draft.origin === "fake"
              ? "这是测试适配器的输出，不是真实识别结果。请按实际照片修改后保存。"
              : "已识别出草稿。请核对带「待确认」的字段后保存。",
        });
        return;
      }

      // unavailable / failed 都把原因摆出来，并**保留用户已选的文件与已填内容**
      setNotice({
        tone: "error",
        text: result.message ?? "这次没能识别，请手动填写名称、类别与颜色。",
      });
    } catch (error) {
      reportError(error, "draft");
    } finally {
      setBusy(null);
    }
  }, [applyDraft, busy, capability, file, reportError, sendConfirmed]);

  /** 上传图片并取回最新记录；失败返回 `null`，调用方负责提示。 */
  const uploadImage = useCallback(async (itemId: number, chosen: File) => {
    const form = new FormData();
    form.append("file", chosen);
    try {
      await request(`/items/${itemId}/image`, { method: "POST", body: form });
      // 上传会更新 image_ref；必须重新取一次，否则衣柜拿到的是"无图"的旧记录。
      return await request<Item>(`/items/${itemId}`);
    } catch {
      return null;
    }
  }, []);

  const resetDraftState = useCallback(() => {
    setDraft(null);
    setPendingImage(null);
    setDescription("");
    setFile(null);
    setSendConfirmed(false);
    setUsage(null);
    setName("");
    setCategory("");
    setColor("");
    if (fileInput.current) {
      fileInput.current.value = "";
    }
  }, []);

  const save = useCallback(async () => {
    if (busy !== null) return;
    if (!name.trim()) {
      setNotice({ tone: "error", text: "名称不能为空" });
      return;
    }
    if (!category) {
      setNotice({ tone: "error", text: "请先选择类别（草稿里可能没识别出来）" });
      return;
    }

    setBusy("save");
    setNotice(null);
    let created: Item | null = null;
    try {
      created = await request<Item>("/items", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          category,
          color: color.trim() || null,
        }),
      });
    } catch (error) {
      // 保存失败：草稿、输入、文件全部保留，用户改完可以直接重试
      reportError(error, "item");
      setBusy(null);
      return;
    }

    if (file) {
      const withImage = await uploadImage(created.id, file);
      if (withImage === null) {
        // 衣物已经建好了：如实说"图片没传上去"，不回滚、不假装成功，
        // 并且**把创建入口换成重试入口**（否则再点一次会多建一件）。
        setPendingImage({ id: created.id, name: created.name });
        setNotice({
          tone: "error",
          text: `已保存衣物「${created.name}」，但图片没有上传成功。可以在这里重试，或稍后在衣柜里补图。`,
        });
        onCreated(created);
        setBusy(null);
        return;
      }
      created = withImage;
    }

    onCreated(created);
    setNotice({ tone: "info", text: `已保存「${created.name}」到衣柜。` });
    resetDraftState();
    setBusy(null);
  }, [busy, category, color, file, name, onCreated, reportError, resetDraftState, uploadImage]);

  /** 只重传图片：衣物在前一次提交里已经建好了，这里不再创建任何东西。 */
  const retryImage = useCallback(async () => {
    if (busy !== null) return;
    if (!pendingImage) return;
    if (!file) {
      setNotice({ tone: "error", text: "照片已经不在选择框里了，请在衣柜里重新上传。" });
      return;
    }
    setBusy("reupload");
    setNotice(null);
    const updated = await uploadImage(pendingImage.id, file);
    if (updated === null) {
      setNotice({
        tone: "error",
        text: `图片还是没有上传成功。衣物「${pendingImage.name}」已经保存，可以稍后在衣柜里再试。`,
      });
      setBusy(null);
      return;
    }
    onCreated(updated);
    setNotice({ tone: "info", text: `图片已补上，「${updated.name}」可以从衣柜里看到了。` });
    resetDraftState();
    setBusy(null);
  }, [busy, file, onCreated, pendingImage, resetDraftState, uploadImage]);

  const disabled = busy !== null;
  const visionReady = capability?.available === true;

  return (
    <section
      aria-label="识别录入"
      className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
    >
      <h2 className="text-[13px] font-medium">从照片或一句话开始</h2>
      <p className="mt-1 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        先得到一份草稿，再确认保存。识别不会直接创建衣物，也不会改动你的偏好。
      </p>

      <div className="mt-3 space-y-2.5">
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            maxLength={200}
            placeholder="一句话，如：白色棉质衬衫"
            className={FIELD}
            aria-label="衣物描述"
          />
          <button
            type="button"
            onClick={() => void generateFromText()}
            disabled={disabled}
            className={`${BUTTON_GHOST} shrink-0 whitespace-nowrap`}
          >
            {busy === "text" ? "处理中…" : "生成草稿"}
          </button>
        </div>

        <div className="rounded-lg border border-dashed border-stone-200 p-2.5 dark:border-stone-700">
          <div className="flex flex-wrap items-center gap-2">
            <input
              ref={fileInput}
              type="file"
              accept="image/jpeg,image/png"
              onChange={(event) => {
                setFile(event.target.files?.[0] ?? null);
                // 换图 = 换了一份要外发的内容，上一张的确认不能顺延
                setSendConfirmed(false);
                setUsage(null);
              }}
              disabled={disabled}
              aria-label="选择照片"
              className="text-[11px] text-stone-600 file:mr-2 file:rounded-md file:border-0 file:bg-stone-100 file:px-2 file:py-1 file:text-[11px] file:text-stone-700 dark:text-stone-300 dark:file:bg-stone-800 dark:file:text-stone-200"
            />
            <button
              type="button"
              onClick={() => void recognize()}
              disabled={disabled || !visionReady || !file || !sendConfirmed}
              className={BUTTON_GHOST}
              title={
                visionReady
                  ? file
                    ? sendConfirmed
                      ? undefined
                      : "先勾选下面的确认，才发送这张照片"
                    : "先选择一张照片"
                  : (capability?.reason ?? "正在检查识别能力")
              }
            >
              {busy === "vision" ? "识别中…" : "识别这张图"}
            </button>
          </div>

          {file && visionReady ? (
            <label className="mt-2 flex items-start gap-2 rounded-md bg-stone-50 px-2 py-1.5 text-[11px] leading-5 text-stone-600 dark:bg-stone-800/60 dark:text-stone-300">
              <input
                type="checkbox"
                checked={sendConfirmed}
                onChange={(event) => setSendConfirmed(event.target.checked)}
                disabled={disabled}
                className="mt-0.5 h-3.5 w-3.5 accent-stone-900 dark:accent-stone-100"
                aria-label="确认发送这张照片用于识别"
              />
              <span>
                我确认把这一张照片发送给{" "}
                {capability?.provider_label ?? capability?.provider ?? "所选模型"}
                {capability?.model ? `（${capability.model}）` : ""} 用于本次识别。
                只发送这张图，不发送衣物、偏好或历史。
                {capability && billingNote(capability.billing) ? (
                  <span className="mt-0.5 block text-stone-500 dark:text-stone-400">
                    {billingNote(capability.billing)}
                  </span>
                ) : null}
              </span>
            </label>
          ) : null}

          {capability === null ? (
            <p className="mt-1.5 text-[11px] text-stone-400">正在检查识别能力…</p>
          ) : capability.available ? (
            <div className="mt-1.5 space-y-1">
              <p className="text-[11px] leading-5 text-stone-500 dark:text-stone-400">
                {capability.fake ? (
                  <span className="text-amber-700 dark:text-amber-400">
                    当前接的是测试适配器：识别结果仅供参考，界面会标「测试数据」。
                  </span>
                ) : (
                  <>
                    识别会把这张照片发送给 {capability.provider_label ?? capability.provider ?? "在线模型"}
                    {capability.model ? `（${capability.model}）` : ""}
                    ，仅用于生成本次草稿；临时图片 {capability.asset_ttl_hours} 小时后自动失效。
                  </>
                )}
              </p>
              {capability.vision_verified === false ? (
                <p className="text-[11px] leading-5 text-amber-700 dark:text-amber-400">
                  这条配置的视觉能力还没有验证过。文本连接成功不代表能看图，
                  识别失败时请以结果为准，必要时到设置里点「测试看图」。
                </p>
              ) : null}
            </div>
          ) : (
            <p className="mt-1.5 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
              {capability.reason ?? "暂不可识别"}{" "}
              {capability.reason_code &&
              (capability.reason_code.startsWith("vision_") ||
                capability.reason_code === "unsupported_capability") ? (
                <Link href="/settings" className="underline">
                  去设置选择视觉模型
                </Link>
              ) : null}{" "}
              <button
                type="button"
                onClick={() => setCapabilityTick((value) => value + 1)}
                className="underline"
              >
                重新检查
              </button>
            </p>
          )}
        </div>
      </div>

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

      {draft ? (
        <div className="mt-3 rounded-lg border border-stone-200 p-3 dark:border-stone-700">
          <div className="flex flex-wrap items-center gap-2">
            <span
              className={[
                "rounded-full px-2 py-0.5 text-[11px]",
                draft.origin === "fake"
                  ? "bg-amber-100 text-amber-800 dark:bg-amber-500/15 dark:text-amber-300"
                  : "bg-stone-100 text-stone-700 dark:bg-stone-800 dark:text-stone-300",
              ].join(" ")}
            >
              {DRAFT_ORIGIN_LABELS[draft.origin]}
            </span>
            {draft.uncertain_fields.length > 0 ? (
              <span className="text-[11px] text-stone-500 dark:text-stone-400">
                需要确认：{draft.uncertain_fields.map(labelOfField).join("、")}
              </span>
            ) : null}
          </div>

          {usage ? (
            <p className="mt-1.5 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
              识别来源：{usage.provider_label ?? usage.provider} / {usage.model}
              {usage.latency_ms !== null ? ` · ${usage.latency_ms}ms` : ""}
              {usage.prompt_tokens !== null || usage.completion_tokens !== null
                ? ` · 用量 输入 ${usage.prompt_tokens ?? "—"} / 输出 ${usage.completion_tokens ?? "—"} token`
                : ""}
              {billingNote(usage.billing) ? ` · ${billingNote(usage.billing)}` : ""}
            </p>
          ) : null}

          <div className="mt-2 space-y-2">
            <label className="block">
              <span className="mb-0.5 flex items-center justify-between text-[11px] text-stone-500 dark:text-stone-400">
                名称
                <span className={CONFIDENCE_CLASS[draft.confidence.name]}>
                  {CONFIDENCE_LABELS[draft.confidence.name]}
                </span>
              </span>
              <input
                value={name}
                onChange={(event) => setName(event.target.value)}
                maxLength={120}
                className={FIELD}
                aria-label="草稿名称"
              />
            </label>

            <div className="grid grid-cols-2 gap-2">
              <label className="block">
                <span className="mb-0.5 flex items-center justify-between text-[11px] text-stone-500 dark:text-stone-400">
                  类别
                  <span className={CONFIDENCE_CLASS[draft.confidence.category]}>
                    {CONFIDENCE_LABELS[draft.confidence.category]}
                  </span>
                </span>
                <select
                  value={category}
                  onChange={(event) => setCategory(event.target.value as ItemCategory | "")}
                  className={FIELD}
                  aria-label="草稿类别"
                >
                  <option value="">未确定</option>
                  {ITEM_CATEGORIES.map((entry) => (
                    <option key={entry.value} value={entry.value}>
                      {entry.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block">
                <span className="mb-0.5 flex items-center justify-between text-[11px] text-stone-500 dark:text-stone-400">
                  颜色
                  <span className={CONFIDENCE_CLASS[draft.confidence.color]}>
                    {CONFIDENCE_LABELS[draft.confidence.color]}
                  </span>
                </span>
                <input
                  value={color}
                  onChange={(event) => setColor(event.target.value)}
                  maxLength={32}
                  className={FIELD}
                  aria-label="草稿颜色"
                />
              </label>
            </div>
          </div>

          {draft.notes.length > 0 ? (
            <ul className="mt-2 space-y-0.5">
              {draft.notes.map((note) => (
                <li key={note} className="text-[11px] leading-5 text-stone-500 dark:text-stone-400">
                  · {note}
                </li>
              ))}
            </ul>
          ) : null}

          {pendingImage ? (
            <div className="mt-3 rounded-lg border border-amber-300 bg-amber-50 p-2.5 dark:border-amber-500/40 dark:bg-amber-500/10">
              <p className="text-[12px] leading-6 text-amber-900 dark:text-amber-200">
                衣物「{pendingImage.name}」已保存，只差图片。重试**只上传图片**，不会再建一件。
              </p>
              <div className="mt-2 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => void retryImage()}
                  disabled={disabled}
                  className={BUTTON_PRIMARY}
                >
                  {busy === "reupload" ? "上传中…" : "重试上传图片"}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setNotice({
                      tone: "info",
                      text: "已保存到衣柜，可以稍后在衣柜里补图。",
                    });
                    resetDraftState();
                  }}
                  disabled={disabled}
                  className={BUTTON_GHOST}
                >
                  稍后再补
                </button>
              </div>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => void save()}
              disabled={disabled}
              className={`mt-3 w-full ${BUTTON_PRIMARY}`}
            >
              {busy === "save" ? "保存中…" : "保存到衣柜"}
            </button>
          )}
        </div>
      ) : null}
    </section>
  );
}

function labelOfField(field: string): string {
  switch (field) {
    case "name":
      return "名称";
    case "category":
      return "类别";
    case "color":
      return "颜色";
    default:
      return field;
  }
}
