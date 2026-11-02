/**
 * 导航配置的唯一来源。
 *
 * href 使用字面量联合类型，配合 Next.js 16 的类型化路由，
 * 写错路径会在编译期报错，而不是运行时 404。
 */

export type NavHref = "/wardrobe" | "/advisor" | "/history" | "/settings";

export type NavItem = {
  href: NavHref;
  label: string;
  hint: string;
  /** 是否已实现（Phase 8 起：衣柜、顾问、历史、设置四项均可用）。 */
  ready: boolean;
};

export const NAV_ITEMS: readonly NavItem[] = [
  {
    href: "/wardrobe",
    label: "衣柜",
    hint: "登录后管理你的数字衣柜：添加衣物、上传与替换图片",
    ready: true,
  },
  {
    href: "/advisor",
    label: "穿搭顾问",
    hint: "从你的衣柜里组出几套候选，说明它由什么组成",
    ready: true,
  },
  {
    href: "/history",
    label: "穿搭历史",
    hint: "手动记录每天穿了什么，回看当时的搭配",
    ready: true,
  },
  {
    href: "/settings",
    label: "设置",
    hint: "填写你明确的风格偏好与避免事项",
    ready: true,
  },
] as const;
