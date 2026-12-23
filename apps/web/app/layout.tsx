import type { Metadata } from "next";

import { SiteHeader } from "@/components/site-header";
import { WeatherProvider } from "@/components/weather/weather-provider";
import { AuthProvider } from "@/lib/auth";

import "./globals.css";

export const metadata: Metadata = {
  title: {
    default: "WearMind · AI 个人穿搭顾问",
    template: "%s · WearMind",
  },
  description:
    "用照片或文字建立数字衣柜，结合场合与个人偏好，发现已有衣物的搭配可能。",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  // 接口文档入口只在开发期显示：生产环境的 `/docs` 是关闭的（见 `apps/api/app/main.py`），
  // 留着就是一个"点开必然失败"的链接。`NODE_ENV` 在构建期被静态替换，所以生产产物
  // 里这段链接会被直接摇掉，不依赖运行时判断，也不需要额外的环境变量。
  const showApiDocs = process.env.NODE_ENV !== "production";

  return (
    <html lang="zh-CN" className="h-full antialiased">
      <body className="flex min-h-full flex-col bg-stone-50 font-sans text-stone-900 selection:bg-amber-200/60 dark:bg-stone-950 dark:text-stone-100 dark:selection:bg-amber-500/30">
        {/* 登录态放在根部：页头与各页面共用同一份 `/auth/me` 结果，不各查一次 */}
        <AuthProvider>
          <WeatherProvider>
            {/* 键盘用户的第一站：页头有 4–5 个导航链接，跳过它们才到正文 */}
            <a href="#main" className="wm-skip-link">
              跳到主要内容
            </a>
            <SiteHeader />
            <main id="main" className="flex flex-1 flex-col">
              {children}
            </main>
          <footer className="border-t border-stone-200/80 dark:border-stone-800">
            <div className="mx-auto flex max-w-5xl flex-col gap-1.5 px-5 py-6 text-[12px] text-stone-500 sm:flex-row sm:items-center sm:justify-between dark:text-stone-500">
              <span>WearMind · 数字衣柜与每日穿搭建议</span>
              {showApiDocs ? (
                <span>
                  后端接口文档位于{" "}
                  <a
                    href="http://localhost:8000/docs"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="underline underline-offset-4 hover:text-stone-800 dark:hover:text-stone-300"
                  >
                    localhost:8000/docs
                  </a>
                  （需先启动后端）
                </span>
              ) : null}
            </div>
          </footer>
          </WeatherProvider>
        </AuthProvider>
      </body>
    </html>
  );
}
