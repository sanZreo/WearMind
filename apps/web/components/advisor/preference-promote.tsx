"use client";

/**
 * 把一句话变成**长期偏好**（Phase 11）。
 *
 * 这是与"给这套组合打分"完全分开的第二个动作。分开的理由不是洁癖：一次点赞只能
 * 说明"这一套还行"，说明不了"我长期喜欢针织"。要变成长久生效的东西，必须由用户
 * **确认具体标签**。
 *
 * 实现上复用既有的 `PUT /preferences`（整体替换显式偏好）：先读、合并、再写。
 * 因此不会覆盖 `model_inferred` 的条目 —— 服务端的替换语句本来就只动
 * `source='user_explicit'`。
 */

import { useState } from "react";

import { request, type Preferences } from "@/lib/api";

const BUTTON =
  "rounded-lg border border-stone-300 px-3 py-1.5 text-[12px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800";

export function PreferencePromote({
  disabled,
  onDone,
  onError,
}: {
  disabled: boolean;
  onDone: (text: string) => void;
  onError: (error: unknown) => void;
}) {
  const [label, setLabel] = useState("");
  const [busy, setBusy] = useState<null | "style" | "avoid">(null);

  const add = async (kind: "style" | "avoid") => {
    const value = label.trim();
    if (!value) return;
    setBusy(kind);
    try {
      const current = await request<Preferences>("/preferences");
      const same = kind === "style" ? current.style : current.avoid;
      const other = kind === "style" ? current.avoid : current.style;

      if (same.some((tag) => tag.label === value)) {
        onDone(`「${value}」已经在你的${kind === "style" ? "风格偏好" : "避免事项"}里了`);
        return;
      }
      if (same.length >= current.limits.max_per_kind) {
        onDone(
          `最多 ${current.limits.max_per_kind} 条，请先到「设置」里删掉一条再添加「${value}」`,
        );
        return;
      }

      // 只提交显式条目：服务端的替换语句只动 source='user_explicit'
      const style = (kind === "style" ? [...same, { label: value }] : other).map((tag) => tag.label);
      const avoid = (kind === "avoid" ? [...same, { label: value }] : other).map((tag) => tag.label);

      await request<Preferences>("/preferences", {
        method: "PUT",
        body: JSON.stringify({ style, avoid }),
      });
      setLabel("");
      onDone(`已把「${value}」加入${kind === "style" ? "风格偏好" : "避免事项"}（长期生效）`);
    } catch (error) {
      onError(error);
    } finally {
      setBusy(null);
    }
  };

  return (
    <details className="mt-3 rounded-lg border border-dashed border-stone-200 px-3 py-2 dark:border-stone-700">
      <summary className="cursor-pointer list-none text-[11px] text-stone-500 dark:text-stone-400">
        把某个词加入我的偏好 / 避免事项（独立动作，长期生效）
      </summary>
      <p className="mt-2 text-[11px] leading-5 text-stone-500 dark:text-stone-400">
        这里加的是一条**长期偏好**，会出现在「设置」里，也会影响以后所有推荐。
        与上面这套组合的打分是两件事。
      </p>
      <div className="mt-2 flex flex-col gap-2 sm:flex-row">
        <input
          value={label}
          onChange={(event) => setLabel(event.target.value)}
          maxLength={32}
          placeholder="例如：针织、通勤、荧光色"
          aria-label="要加入的偏好标签"
          className="w-full rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-[12px] outline-none focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200"
        />
        <div className="flex shrink-0 gap-2">
          <button
            type="button"
            disabled={disabled || busy !== null || label.trim().length === 0}
            onClick={() => void add("style")}
            className={BUTTON}
          >
            加入偏好
          </button>
          <button
            type="button"
            disabled={disabled || busy !== null || label.trim().length === 0}
            onClick={() => void add("avoid")}
            className={BUTTON}
          >
            加入避免事项
          </button>
        </div>
      </div>
    </details>
  );
}
