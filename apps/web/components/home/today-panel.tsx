"use client";

/**
 * 首页右栏的"你的工作室"：衣柜概况 + 最近穿搭。
 *
 * 只读真实接口数据（`GET /items`、`GET /outfits`），不做任何推测或补全：
 * 没有衣物就显示空态，而不是画一条"看起来差不多"的分布。
 */

import Link from "next/link";
import { useEffect, useState } from "react";

import { BarList, EmptyHint, SectionCard, StatTile, type BarRow } from "@/components/ui/blocks";
import {
  ITEM_CATEGORIES,
  occasionLabel,
  request,
  type ItemList,
  type OutfitList,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

/**
 * 概览只取前 100 件。判断"衣柜长什么样"不需要全量数据，
 * 而全量拉取会让首页为了一件衣服多等几百毫秒。
 */
const OVERVIEW_LIMIT = 100;
const RECENT_LIMIT = 3;

export function TodayPanel() {
  const { status } = useAuth();
  const [items, setItems] = useState<ItemList | null>(null);
  const [outfits, setOutfits] = useState<OutfitList | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (status !== "authenticated") {
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const [itemPage, outfitPage] = await Promise.all([
          request<ItemList>(`/items?limit=${OVERVIEW_LIMIT}&offset=0`),
          request<OutfitList>(`/outfits?limit=${RECENT_LIMIT}&offset=0`),
        ]);
        if (cancelled) {
          return;
        }
        setItems(itemPage);
        setOutfits(outfitPage);
        setFailed(false);
      } catch {
        if (!cancelled) {
          setFailed(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [status]);

  if (status !== "authenticated") {
    return (
      <SectionCard kicker="YOUR ATELIER" title="你的工作室">
        <EmptyHint title="登录后这里会显示衣柜概况与最近穿搭">
          <Link href="/login" className="underline underline-offset-2">
            去登录
          </Link>
        </EmptyHint>
      </SectionCard>
    );
  }

  if (failed) {
    return (
      <SectionCard kicker="YOUR ATELIER" title="你的工作室">
        <EmptyHint title="概览暂时读不出来">刷新页面再试一次；这不影响其他功能。</EmptyHint>
      </SectionCard>
    );
  }

  if (!items || !outfits) {
    return (
      <SectionCard kicker="YOUR ATELIER" title="你的工作室">
        <p className="wm-section-note">正在读取衣柜与穿搭记录…</p>
      </SectionCard>
    );
  }

  const loaded = items.items.length;
  const withImage = items.items.filter((item) => item.image_ref).length;
  const counts = new Map<string, number>();
  for (const item of items.items) {
    counts.set(item.category, (counts.get(item.category) ?? 0) + 1);
  }
  const categoryRows: BarRow[] = ITEM_CATEGORIES.filter((entry) => (counts.get(entry.value) ?? 0) > 0)
    .map((entry) => ({
      key: entry.value,
      label: entry.label,
      value: counts.get(entry.value) ?? 0,
      max: loaded,
    }))
    .sort((a, b) => b.value - a.value);
  const truncated = items.total > loaded;

  return (
    <>
      <SectionCard
        kicker="WARDROBE"
        title="衣柜概况"
        action={
          <Link href="/wardrobe" className="text-[12px] underline underline-offset-2">
            去整理
          </Link>
        }
      >
        <div className="wm-stat-grid">
          <StatTile label="衣物总数" value={items.total} />
          <StatTile
            label="有图片"
            value={withImage}
            hint={loaded > 0 ? `占已加载的 ${Math.round((withImage / loaded) * 100)}%` : undefined}
          />
          <StatTile label="涉及类别" value={categoryRows.length} hint={`共 ${ITEM_CATEGORIES.length} 类`} />
        </div>
        {categoryRows.length > 0 ? (
          <>
            <BarList rows={categoryRows} />
            {truncated ? (
              <p className="wm-section-note mt-3">类别分布按前 {loaded} 件统计，衣柜里共有 {items.total} 件。</p>
            ) : null}
          </>
        ) : (
          <EmptyHint title="衣柜还是空的">到衣柜页添加第一件，概览会随之出现。</EmptyHint>
        )}
      </SectionCard>

      <SectionCard
        kicker="JOURNAL"
        title="最近穿搭"
        action={
          <Link href="/history" className="text-[12px] underline underline-offset-2">
            全部记录
          </Link>
        }
      >
        {outfits.items.length > 0 ? (
          <ul className="wm-recent-list">
            {outfits.items.map((entry) => (
              <li key={entry.id}>
                <Link href="/history">
                  <span>
                    {entry.worn_on} · {occasionLabel(entry.occasion)}
                  </span>
                  <small>{entry.item_count} 件</small>
                </Link>
              </li>
            ))}
          </ul>
        ) : (
          <EmptyHint title="还没有穿搭记录">穿过一套就记一笔，手账会自己长起来。</EmptyHint>
        )}
      </SectionCard>
    </>
  );
}
