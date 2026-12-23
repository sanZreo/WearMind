/**
 * 内容区块：重设计后各页面共用的"卡片外壳 + 数据块"。
 *
 * 全部是**纯展示**组件（没有 Hook、没有 "use client"），所以服务器组件也能直接用。
 * 样式统一在 `globals.css` 的 `.wm-section` / `.wm-stat` / `.wm-bars` 里，
 * 页面只负责往里放数据 —— 避免每加一块内容就复制一遍边框、圆角和字号。
 */

import type { ReactNode } from "react";

export function SectionCard({
  kicker,
  title,
  action,
  children,
  className,
}: {
  kicker?: string;
  title: string;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={["wm-section", className ?? ""].join(" ")}>
      <header className="wm-section-head">
        <div>
          {kicker ? <span className="wm-page-kicker">{kicker}</span> : null}
          <h2>{title}</h2>
        </div>
        {action}
      </header>
      {children}
    </section>
  );
}

/** 一个数字 + 它是什么。`hint` 用来交代口径（例如"基于已加载的 20 条"）。 */
export function StatTile({ label, value, hint }: { label: string; value: string | number; hint?: string }) {
  return (
    <div className="wm-stat">
      <span className="wm-stat-label">{label}</span>
      <strong className="wm-stat-value">{value}</strong>
      {hint ? <span className="wm-stat-hint">{hint}</span> : null}
    </div>
  );
}

export type BarRow = { key: string; label: string; value: number; max: number };

/** 横向分布条。`max` 由调用方给（通常是这一组的最大值），避免组件替它猜口径。 */
export function BarList({ rows }: { rows: readonly BarRow[] }) {
  return (
    <ul className="wm-bars">
      {rows.map((row) => (
        <li key={row.key}>
          <span className="wm-bars-label">{row.label}</span>
          <span className="wm-bars-track" aria-hidden="true">
            <span className="wm-bars-fill" style={{ inlineSize: `${row.max > 0 ? (row.value / row.max) * 100 : 0}%` }} />
          </span>
          <span className="wm-bars-value">{row.value}</span>
        </li>
      ))}
    </ul>
  );
}

export type Chip = { key: string; label: string; count?: number };

export function ChipRow({ items }: { items: readonly Chip[] }) {
  return (
    <ul className="wm-chips">
      {items.map((item) => (
        <li key={item.key}>
          {item.label}
          {typeof item.count === "number" ? <small>{item.count}</small> : null}
        </li>
      ))}
    </ul>
  );
}

/** 空态：区块里没有数据时用，比一行灰字更容易看懂"这里本来该有什么"。 */
export function EmptyHint({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="wm-empty wm-empty-compact">
      <strong>{title}</strong>
      {children ? <p>{children}</p> : null}
    </div>
  );
}
