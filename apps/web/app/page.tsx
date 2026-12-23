import Image from "next/image";
import Link from "next/link";

import { TodayOutfitCard } from "@/components/home/today-outfit";
import { TodayPanel } from "@/components/home/today-panel";
import { WeatherCard } from "@/components/weather/weather-card";

const shortcuts = [
  { href: "/wardrobe", name: "我的衣柜", action: "录入和整理衣物", image: "wardrobe" },
  { href: "/history", name: "穿搭手账", action: "回看穿过的组合", image: "history" },
  { href: "/settings", name: "风格偏好", action: "调整喜欢与避开的风格", image: "settings" },
] as const;

/**
 * 通用穿搭建议：与用户数据无关的静态内容，所以刻意不做个性化，
 * 并在区块右上角写明这一点 —— 免得被当成"系统根据你的衣柜给的建议"。
 */
const tips = [
  {
    tag: "PROPORTION",
    title: "比例：只让一处抢戏",
    body: "上短下长或上长下短，把腰线放在全身三等分的位置；同一套里只让一个部位成为重点，其余保持安静。",
  },
  {
    tag: "COLOR",
    title: "配色：主色不超过三种",
    body: "用同色不同深浅做层次，比撞色更稳。想加亮色时，把它放在面积最小的配件上。",
  },
  {
    tag: "LAYERING",
    title: "层次：外套是开关",
    body: "早晚温差大时，用可脱卸的薄外套代替加厚内搭，进出室内不必重新穿一遍。",
  },
  {
    tag: "OCCASION",
    title: "场合：先看行程",
    body: "先确定今天最重要的一场活动，再决定正式度；其余时间以舒适为准。",
  },
] as const;

export default function Home() {
  return (
    <div className="wm-front">
      <section className="wm-front-cover">
        <div className="wm-front-copy">
          <h1>今天，<br /><span>怎么穿？</span></h1>
          <p>从一套新灵感开始，或用衣柜里已有的衣服，为今天的行程搭一套。</p>
          <div className="wm-front-actions">
            <Link href="/advisor/free">全服装搭配 <span aria-hidden="true">↗</span></Link>
            <Link href="/advisor">按我的衣柜搭配 <span aria-hidden="true">→</span></Link>
          </div>
        </div>
        <Image className="wm-front-art" src="/atelier-entry.webp" alt="" width={1220} height={813} preload unoptimized />
      </section>

      {/* 今天：左边是天气（决定穿多厚），右边是"我的工作室"概览（决定从哪开始） */}
      <div className="wm-today">
        <WeatherCard />
        <div className="wm-today-stack">
          <TodayOutfitCard />
          <TodayPanel />
        </div>
      </div>

      <nav className="wm-front-links" aria-label="我的工作室">
        {shortcuts.map((entry) => (
          <Link href={entry.href} key={entry.href}>
            <Image src={`/atelier-${entry.image}.webp`} alt="" width={112} height={76} unoptimized />
            <span><strong>{entry.name}</strong><small>{entry.action}</small></span><b aria-hidden="true">↗</b>
          </Link>
        ))}
      </nav>

      <section className="wm-tips" aria-labelledby="tips-heading">
        <header className="wm-section-head">
          <div>
            <span className="wm-page-kicker">DRESSING NOTES</span>
            <h2 id="tips-heading">穿搭小贴士</h2>
          </div>
          <p className="wm-section-note">通用建议，与你的衣柜数据无关</p>
        </header>
        <div className="wm-tips-grid">
          {tips.map((tip) => (
            <article className="wm-tip" key={tip.tag}>
              <span>{tip.tag}</span>
              <h3>{tip.title}</h3>
              <p>{tip.body}</p>
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
