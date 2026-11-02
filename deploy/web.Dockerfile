# WearMind 前端镜像（Next.js 16，App Router）
#
# 三个决定：
# 1. **`NEXT_PUBLIC_API_BASE_URL=/api/v1`（相对路径）**：浏览器与页面同源，
#    请求经反向代理到 API。镜像因此与域名无关，换域名不用重新构建；
#    同时也避免了把后端地址暴露在 DOM 里。
# 2. **三阶段**：builder 里跑 `next build`，runner 只留 `.next` + 生产依赖。
# 3. 以非 root 运行；根文件系统只读（compose 里 `read_only: true`），
#    Next 的运行时缓存目录单独挂 tmpfs。

FROM node:22-slim AS deps
WORKDIR /app
# 只拷锁文件：源码改动不会让依赖层缓存失效
COPY package.json package-lock.json ./
# `npm ci` 严格按 lock 安装；不允许静默升级依赖
RUN npm ci

FROM node:22-slim AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ARG NEXT_PUBLIC_API_BASE_URL=/api/v1
ENV NEXT_PUBLIC_API_BASE_URL=${NEXT_PUBLIC_API_BASE_URL}
RUN npm run build

FROM node:22-slim AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000

COPY package.json package-lock.json ./
# 运行只需要生产依赖；dev 依赖不进最终镜像
RUN npm ci --omit=dev && npm cache clean --force

COPY --from=builder /app/.next ./.next
COPY --from=builder /app/public ./public
COPY --from=builder /app/next.config.ts ./next.config.ts

USER node
EXPOSE 3000

CMD ["npx", "next", "start", "-p", "3000"]
