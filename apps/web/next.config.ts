import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // 不回显框架名：`X-Powered-By` 对攻击者是免费的指纹，对本项目没有作用。
  // Caddy 侧也删一次（见 deploy/Caddyfile），两边都做是为了"绕过代理直连
  // web 容器"的排障场景也不泄漏。
  poweredByHeader: false,
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
