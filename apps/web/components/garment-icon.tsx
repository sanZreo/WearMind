import type { ItemCategory } from "@/lib/api";

const outlines: Record<ItemCategory, string> = {
  top: "M8 5 4 7 1 14l5 2 2-4v19h16V12l2 4 5-2-3-7-4-2c-1 5-15 5-16 0Z",
  bottom: "M7 4h18l2 27h-9l-2-18-2 18H5L7 4Zm0 5h18M16 4v9",
  outerwear: "M11 4 5 7 1 25l6 2 3-12v16h12V15l3 12 6-2-4-18-6-3-5 7-5-7Zm5 7v20",
  dress: "M11 3h10l-2 9 9 19H4l9-19-2-9Zm2 9h6",
  shoes: "M4 13h8l5 7 11 3 2 5H2v-6l2-9Zm12 7-3 4M21 21l-3 4",
  accessory: "M6 12h20l3 19H3l3-19Zm5 0V8a5 5 0 0 1 10 0v4",
  other: "M16 3 29 10v15l-13 7L3 25V10l13-7Zm0 14v15M3 10l13 7 13-7",
};

export function GarmentIcon({ category }: { category: ItemCategory }) {
  return (
    <span className={`wm-garment-icon wm-category-${category}`} aria-hidden="true">
      <svg viewBox="0 0 34 36" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" strokeLinecap="round">
        <path d={outlines[category]} />
      </svg>
    </span>
  );
}
