import { BarList, ChipRow, SectionCard, StatTile, type BarRow, type Chip } from "@/components/ui/blocks";
import { ITEM_CATEGORIES, type Item } from "@/lib/api";

/**
 * 衣柜概况：把"列表"变成"看得懂的衣柜"。
 *
 * 统计口径只有两个：总数来自后端 `total`，分布来自**已加载**的衣物。
 * 两者不一致时（还有"加载更多"没点）明确写出来，不让用户以为分布覆盖了全量。
 */
export function WardrobeInsights({ items, total }: { items: Item[]; total: number }) {
  const loaded = items.length;
  const withImage = items.filter((item) => item.image_ref).length;

  const categoryCounts = new Map<string, number>();
  const colorCounts = new Map<string, number>();
  for (const item of items) {
    categoryCounts.set(item.category, (categoryCounts.get(item.category) ?? 0) + 1);
    const color = (item.color ?? "").trim();
    if (color) {
      colorCounts.set(color, (colorCounts.get(color) ?? 0) + 1);
    }
  }

  const categoryRows: BarRow[] = ITEM_CATEGORIES.filter((entry) => (categoryCounts.get(entry.value) ?? 0) > 0)
    .map((entry) => ({
      key: entry.value,
      label: entry.label,
      value: categoryCounts.get(entry.value) ?? 0,
      max: loaded,
    }))
    .sort((a, b) => b.value - a.value);

  const colorChips: Chip[] = [...colorCounts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([label, count]) => ({ key: label, label, count }));

  const partial = total > loaded;

  return (
    <SectionCard kicker="INSIGHTS" title="衣柜概况">
      <div className="wm-stat-grid">
        <StatTile label="衣物总数" value={total} hint={partial ? `已加载 ${loaded} 件` : undefined} />
        <StatTile
          label="有图片"
          value={withImage}
          hint={loaded > 0 ? `占已加载的 ${Math.round((withImage / loaded) * 100)}%` : undefined}
        />
        <StatTile label="涉及类别" value={categoryRows.length} hint={`共 ${ITEM_CATEGORIES.length} 类`} />
      </div>

      <BarList rows={categoryRows} />

      {colorChips.length > 0 ? (
        <>
          <p className="wm-section-note mt-4">出现最多的颜色</p>
          <ChipRow items={colorChips} />
        </>
      ) : null}

      {partial ? (
        <p className="wm-section-note mt-3">
          分布按已加载的 {loaded} 件统计；继续「加载更多」会更完整。
        </p>
      ) : null}
    </SectionCard>
  );
}
