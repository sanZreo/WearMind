"use client";

/**
 * 衣物编辑表单（名称 / 类别 / 颜色）。
 *
 * 只做"表单 → 补丁对象"的转换与本地校验；**请求由父组件发**。
 * 这样错误提示只有一处（父组件的 notice），不会出现表单内一条、页面上又一条。
 *
 * 用 `key={item.id}` 挂载：切换衣物即重挂载，草稿自然重置 ——
 * 若靠 effect 同步，切到另一件时会先闪一帧上一件的值。
 */

import { useState } from "react";

import {
  ITEM_CATEGORIES,
  ITEM_SEASONS,
  ITEM_THICKNESSES,
  OUTFIT_OCCASIONS,
  type Item,
  type ItemCategory,
  type ItemSeason,
  type ItemThickness,
  type OutfitOccasion,
} from "@/lib/api";

const FIELD =
  "w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-[14px] outline-none transition-colors placeholder:text-stone-400 focus:border-stone-900 dark:border-stone-700 dark:bg-stone-900 dark:focus:border-stone-200";

//: 可选属性的下拉框共用的"未填写"选项文案。
const UNSET = "未填写";

export type ItemPatch = {
  name: string;
  category: ItemCategory;
  color: string | null;
  season: ItemSeason | null;
  thickness: ItemThickness | null;
  material: string | null;
  occasion: OutfitOccasion | null;
  brand: string | null;
  size: string | null;
};

export function ItemEditor({
  item,
  pending,
  onSave,
  onCancel,
}: {
  item: Item;
  pending: boolean;
  onSave: (patch: ItemPatch) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState(item.name);
  const [category, setCategory] = useState<ItemCategory>(item.category);
  const [color, setColor] = useState(item.color ?? "");
  const [season, setSeason] = useState<ItemSeason | "">(item.season ?? "");
  const [thickness, setThickness] = useState<ItemThickness | "">(item.thickness ?? "");
  const [material, setMaterial] = useState(item.material ?? "");
  const [occasion, setOccasion] = useState<OutfitOccasion | "">(item.occasion ?? "");
  const [brand, setBrand] = useState(item.brand ?? "");
  const [size, setSize] = useState(item.size ?? "");
  const [localError, setLocalError] = useState<string | null>(null);

  function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setLocalError("衣物名称不能为空");
      return;
    }
    setLocalError(null);
    onSave({
      name: trimmed,
      category,
      color: color.trim() || null,
      season: season || null,
      thickness: thickness || null,
      material: material.trim() || null,
      occasion: occasion || null,
      brand: brand.trim() || null,
      size: size.trim() || null,
    });
  }

  return (
    <form onSubmit={handleSubmit} aria-label="编辑衣物" className="min-w-0">
      <h2 className="text-[13px] font-medium">编辑衣物</h2>
      <div className="mt-3 space-y-2.5">
        <label className="block">
          <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">名称</span>
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            maxLength={120}
            className={FIELD}
            aria-label="衣物名称"
            autoFocus
          />
        </label>
        <div className="flex flex-wrap gap-2">
          <label className="min-w-0 flex-1">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">类别</span>
            <select
              value={category}
              onChange={(event) => setCategory(event.target.value as ItemCategory)}
              className={FIELD}
              aria-label="类别"
            >
              {ITEM_CATEGORIES.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
          <label className="min-w-0 flex-1">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">
              颜色（可空）
            </span>
            <input
              value={color}
              onChange={(event) => setColor(event.target.value)}
              maxLength={32}
              className={FIELD}
              placeholder="例如：藏青"
              aria-label="颜色"
            />
          </label>
        </div>

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">季节</span>
            <select
              value={season}
              onChange={(event) => setSeason(event.target.value as ItemSeason | "")}
              className={FIELD}
              aria-label="季节"
            >
              <option value="">{UNSET}</option>
              {ITEM_SEASONS.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">厚薄</span>
            <select
              value={thickness}
              onChange={(event) => setThickness(event.target.value as ItemThickness | "")}
              className={FIELD}
              aria-label="厚薄"
            >
              <option value="">{UNSET}</option>
              {ITEM_THICKNESSES.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">场合</span>
            <select
              value={occasion}
              onChange={(event) => setOccasion(event.target.value as OutfitOccasion | "")}
              className={FIELD}
              aria-label="适用场合"
            >
              <option value="">{UNSET}</option>
              {OUTFIT_OCCASIONS.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">材质</span>
            <input
              value={material}
              onChange={(event) => setMaterial(event.target.value)}
              maxLength={32}
              className={FIELD}
              placeholder="例如：棉"
              aria-label="材质"
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">品牌</span>
            <input
              value={brand}
              onChange={(event) => setBrand(event.target.value)}
              maxLength={40}
              className={FIELD}
              placeholder="可空"
              aria-label="品牌"
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-stone-500 dark:text-stone-400">尺码</span>
            <input
              value={size}
              onChange={(event) => setSize(event.target.value)}
              maxLength={16}
              className={FIELD}
              placeholder="例如：M / 38"
              aria-label="尺码"
            />
          </label>
        </div>
      </div>

      {localError ? (
        <p role="alert" className="mt-2 text-[12px] text-red-600 dark:text-red-400">
          {localError}
        </p>
      ) : null}

      <div className="mt-4 flex flex-wrap gap-2">
        <button
          type="submit"
          disabled={pending}
          className="rounded-lg bg-stone-900 px-3.5 py-2 text-[13px] font-medium text-stone-50 transition-opacity hover:opacity-85 disabled:opacity-50 dark:bg-stone-100 dark:text-stone-900"
        >
          {pending ? "保存中…" : "保存"}
        </button>
        <button
          type="button"
          onClick={onCancel}
          disabled={pending}
          className="rounded-lg border border-stone-300 px-3.5 py-2 text-[13px] text-stone-700 transition-colors hover:bg-stone-100 disabled:opacity-50 dark:border-stone-700 dark:text-stone-300 dark:hover:bg-stone-800"
        >
          取消
        </button>
      </div>
    </form>
  );
}
