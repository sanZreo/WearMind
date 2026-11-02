"use client";

/**
 * 标签编辑器（偏好用）。
 *
 * 本地校验的三条与后端一致：非空、单条长度、每类数量。这里先拦一次不是
 * "不信任后端"，而是让用户不必等一次往返才知道"最多 8 条"。
 * 后端仍然是唯一裁决者（它还会做去重与数据库约束兜底）。
 */

import { useState } from "react";

const INPUT =
  "min-w-0 flex-1 rounded-lg border border-stone-300 bg-white px-3 py-2 text-[13px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";

export function TagEditor({
  title,
  description,
  values,
  maxItems,
  maxLength,
  disabled,
  onChange,
}: {
  title: string;
  description: string;
  values: string[];
  maxItems: number;
  maxLength: number;
  disabled: boolean;
  onChange: (next: string[]) => void;
}) {
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);

  function add() {
    const label = draft.trim();
    if (!label) {
      setError("请输入内容");
      return;
    }
    if (label.length > maxLength) {
      setError(`单条最多 ${maxLength} 字`);
      return;
    }
    if (values.includes(label)) {
      setError("这条已经在列表里了");
      return;
    }
    if (values.length >= maxItems) {
      setError(`最多 ${maxItems} 条，先删掉一条再添加`);
      return;
    }
    setError(null);
    setDraft("");
    onChange([...values, label]);
  }

  return (
    <section
      aria-label={title}
      className="rounded-xl border border-stone-200 bg-white p-4 dark:border-stone-800 dark:bg-stone-900/60"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-[14px] font-medium">{title}</h2>
        <span className="text-[11px] text-stone-400">
          {values.length}/{maxItems} 条
        </span>
      </div>
      <p className="mt-1 text-[12px] leading-5 text-stone-500 dark:text-stone-400">{description}</p>

      {values.length > 0 ? (
        <ul className="mt-3 flex flex-wrap gap-2" aria-label={`${title}列表`}>
          {values.map((value) => (
            <li
              key={value}
              className="flex max-w-full items-center gap-1.5 rounded-full bg-stone-100 py-1 pr-1.5 pl-3 text-[12px] dark:bg-stone-800"
            >
              <span className="truncate">{value}</span>
              <button
                type="button"
                disabled={disabled}
                onClick={() => {
                  setError(null);
                  onChange(values.filter((entry) => entry !== value));
                }}
                aria-label={`删除 ${value}`}
                className="grid h-5 w-5 shrink-0 place-items-center rounded-full text-stone-500 transition-colors hover:bg-stone-300 hover:text-stone-900 disabled:opacity-50 dark:text-stone-400 dark:hover:bg-stone-700 dark:hover:text-stone-100"
              >
                ×
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-3 rounded-lg border border-dashed border-stone-200 px-3 py-2 text-[12px] text-stone-400 dark:border-stone-700">
          还没有设置
        </p>
      )}

      <div className="mt-3 flex gap-2">
        <input
          value={draft}
          onChange={(event) => {
            setDraft(event.target.value);
            setError(null);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              // 回车即添加；不提交外层表单（偏好页没有 form，仍然显式阻止更稳）
              event.preventDefault();
              add();
            }
          }}
          maxLength={maxLength}
          disabled={disabled || values.length >= maxItems}
          placeholder={values.length >= maxItems ? `已达 ${maxItems} 条上限` : "输入后按回车添加"}
          aria-label={`添加${title}`}
          className={INPUT}
        />
        <button
          type="button"
          onClick={add}
          disabled={disabled || values.length >= maxItems}
          className="shrink-0 rounded-lg border border-stone-300 px-3 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
        >
          添加
        </button>
      </div>

      {error ? (
        <p role="alert" className="mt-2 text-[12px] text-red-600 dark:text-red-400">
          {error}
        </p>
      ) : null}
    </section>
  );
}
