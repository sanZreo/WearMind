/**
 * 导航配置的唯一来源。
 *
 * href 使用字面量联合类型，配合 Next.js 16 的类型化路由，
 * 写错路径会在编译期报错，而不是运行时 404。
 */

export type NavHref = "/wardrobe" | "/advisor" | "/shopping" | "/history" | "/settings" | "/admin";

export type NavItem = {
  href: NavHref;
  label: string;
  hint: string;
  /** 是否已实现（Phase 8 起：衣柜、顾问、历史、设置四项均可用）。 */
  ready: boolean;
  /**
   * 仅管理员可见（Phase 16）。**这只影响导航是否渲染**：
   * 直接访问 `/admin` 或调用管理 API 时，服务端仍然独立校验权限。
   * 把它当成"隐藏即保护"是这类入口最典型的误用。
   */
  adminOnly?: boolean;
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
    href: "/shopping",
    label: "好物",
    hint: "连接购物平台，按价格、风格与平台挑选好物，或为搭配找同款",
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
  {
    href: "/admin",
    label: "管理",
    hint: "用户与注册开关、运行概览与操作审计",
    ready: true,
    adminOnly: true,
  },
] as const;

/**
 * 按角色过滤导航项。`role` 未知（未登录 / 还在探测）时**不显示**管理入口：
 * 先显示再收回，会让人看到一闪而过的入口，并怀疑是不是自己点坏了。
 */
export function navItemsFor(role: "user" | "admin" | null | undefined): readonly NavItem[] {
  return NAV_ITEMS.filter((item) => !item.adminOnly || role === "admin");
}
