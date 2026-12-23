/**
 * 后端 API 客户端（唯一出口）。
 *
 * ## 三条约定
 *
 * 1. **会话只在 Cookie 里**：令牌是 `HttpOnly`，JS 读不到、也不需要读 ——
 *    所以每个请求都带 `credentials: "include"`，前端"是否已登录"完全由
 *    `GET /auth/me` 的返回决定，不从 localStorage 猜。
 * 2. **写操作必须带 CSRF 令牌**：令牌绑在当前会话上（`GET /auth/csrf` 可重取）。
 *    它**只存在内存里** —— 刷新页面就没了，所以写入遇到 `csrf_token_missing`
 *    时会自动重取并重试一次（见 `request`）。这不是"重试一切"：401/404/413
 *    一律直接抛给调用方。
 * 3. **不拼 URL 给 <img>**：图片要经过授权接口读取。`<img src="http://api/...">`
 *    在 API 与前端不同站点时不会带 `SameSite=Lax` 的 Cookie（同站跨端口才会），
 *    而且把 API 地址暴露在 DOM 里。统一用 `fetchImage()` 拿 Blob，
 *    再由组件生成 `blob:` URL。
 */

export const API_BASE = (
  process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000/api/v1"
).replace(/\/+$/, "");

export type ApiErrorPayload = {
  code: string;
  message: string;
  details?: unknown;
  request_id?: string;
};

/**
 * 请求根本没拿到 HTTP 响应（后端没启动、DNS 失败、连接被重置、超时）。
 *
 * 与 `ApiError` 分开是刻意的：**"服务器说不行"和"没连上服务器"是两件事**。
 * 混成一个"请求失败"，界面就只能说一句含糊的话，用户也无从判断该重试还是该改输入。
 */
export class NetworkError extends Error {
  constructor(message = "无法连接后端服务") {
    super(message);
    this.name = "NetworkError";
  }
}

/** 同一个 422 在不同接口下含义完全不同，提示必须按接口给。 */
export type ApiContext =
  | "auth"
  | "item"
  | "image"
  | "preference"
  | "outfit"
  | "recommendation"
  | "draft"
  | "feedback"
  | "model"
  | "shopping"
  | "admin";

function validationLocations(details: unknown): string[] {
  if (!Array.isArray(details)) {
    return [];
  }
  const locations: string[] = [];
  for (const entry of details) {
    if (typeof entry !== "object" || entry === null) {
      continue;
    }
    const loc = (entry as { loc?: unknown }).loc;
    if (!Array.isArray(loc)) {
      continue;
    }
    for (const part of loc) {
      if (typeof part === "string") {
        locations.push(part);
      }
    }
  }
  return locations;
}

function detailObject(details: unknown): Record<string, unknown> | null {
  if (typeof details !== "object" || details === null || Array.isArray(details)) {
    return null;
  }
  return details as Record<string, unknown>;
}

/**
 * 邮箱形状校验的原因码 → 用户能看懂的一句话。
 *
 * 后端只回原因码（不回显邮箱本身），所以这里必须自己翻译；
 * 未知原因码一律落到"邮箱格式不正确"，不会把原始码暴露到界面上。
 */
const EMAIL_REASON_MESSAGES: Record<string, string> = {
  missing_at: "邮箱缺少 @ 符号",
  multiple_at: "邮箱里只能有一个 @ 符号",
  empty_local: "@ 前面的用户名不能为空",
  local_too_long: "@ 前面的用户名过长",
  local_edge_dot: "用户名不能以点开头或结尾",
  local_double_dot: "用户名里不能有连续的点",
  local_char: "用户名含有不支持的字符",
  empty_domain: "@ 后面必须有域名，例如 example.com",
  domain_char: "域名含有不支持的字符",
  domain_no_dot: "邮箱域名缺少点号，例如 example.com",
  domain_edge_dot: "域名不能以点开头或结尾",
  domain_empty_label: "域名里有空的段（例如连续的点）",
  domain_label_too_long: "域名中某一段过长",
  domain_label_edge_hyphen: "域名的段不能以连字符开头或结尾",
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: unknown;
  readonly requestId?: string;

  constructor(status: number, payload: ApiErrorPayload) {
    super(payload.message);
    this.name = "ApiError";
    this.status = status;
    this.code = payload.code;
    this.details = payload.details;
    this.requestId = payload.request_id;
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  /** 403 里只有 CSRF 这一类值得重试；`origin_not_allowed` 重试多少次都一样。 */
  get isCsrfFailure(): boolean {
    return (
      this.status === 403 &&
      (this.code === "csrf_token_missing" ||
        this.code === "csrf_token_invalid" ||
        this.code === "csrf_token_expired")
    );
  }

  /**
   * 给用户看的一句话。`context` 决定 422 怎么解释 —— 同一个状态码在登录、
   * 衣物表单、图片上传里是三种完全不同的错误，不能共用一句"图片无法解析"。
   */
  userMessageFor(context: ApiContext = "item"): string {
    switch (this.status) {
      case 401:
        return "登录已失效，请重新登录";
      case 403:
        if (this.isCsrfFailure) {
          return "安全校验未通过（CSRF），请重试";
        }
        // 管理面有三个 403，处置完全不同：没有权限 / 密码确认失败 / 注册关闭。
        // 混成一句"来源不被允许"会让人去查站点白名单，而问题根本不在那里。
        if (this.code === "admin_required") {
          return "需要管理员权限";
        }
        if (this.code === "password_confirmation_failed") {
          return "密码确认未通过，请重新输入当前账号的密码";
        }
        if (this.code === "registration_closed") {
          return "注册已关闭，请联系管理员开通账号";
        }
        return "请求来源不被允许（可能是站点地址未加入后端白名单）";
      case 404:
        return "内容不存在，或不属于当前账号";
      case 409:
        // 只有注册接口的 409 是"邮箱已注册"；别的接口（例如被更新的请求取代）
        // 复用同一个状态码，不能把登录文案套上去。
        if (context === "auth") {
          return "该邮箱已注册，请直接登录";
        }
        if (context === "admin") {
          // 管理面的 409 是守卫给出的**具体**原因（停用自己 / 最后一个管理员），
          // 服务端文案已经说清楚了目标与后果，这里原样展示比换成一句笼统的话有用。
          return this.message || "该操作被安全规则拒绝";
        }
        if (context === "model" || this.code === "model_config_conflict") {
          // 模型配置的 409 是"为什么不能这样用"（端点停用 / 模型不在目录 / 超上限），
          // 服务端文案本身就是给用户看的。
          return this.message || "该模型配置不允许这样使用";
        }
        if (this.code === "favorites_limit_reached") {
          return this.message || "收藏夹已满，请先移除一些";
        }
        return "这次请求与已有状态冲突，请重试";
      case 413:
        return "内容超过大小上限（图片最大 5 MiB）";
      case 415:
        return "只支持 JPEG / PNG 图片";
      case 422:
        return this._validationMessage(context);
      case 429:
        return "操作过于频繁，请稍后再试";
      case 500:
        return "服务器出错了，请稍后重试";
      case 502:
      case 504:
        return "后端暂时不可用，请稍后重试";
      case 503:
        // 唯一会主动返回 503 的业务是"未配置加密主密钥"：这不是临时故障，
        // 用户重试多少次都一样，得让运维去配。
        if (this.code === "model_keys_unavailable") {
          return "服务端尚未启用密钥加密，个人模型功能暂不可用（请联系管理员）";
        }
        if (this.code === "shopping_disabled") {
          return "购物平台好物推荐暂未开放";
        }
        return "后端暂时不可用，请稍后重试";
      default:
        return this.message || "请求失败，请稍后重试";
    }
  }

  private _validationMessage(context: ApiContext): string {
    if (context === "image" || this.code === "invalid_image") {
      return "图片无法解析，或尺寸/像素数超出限制";
    }

    if (this.code === "model_key_required") {
      return "请填写 API Key";
    }

    const fields = new Set(validationLocations(this.details));
    const details = detailObject(this.details);
    const reason = typeof details?.reason === "string" ? details.reason : null;

    if (context === "auth") {
      if (reason !== null) {
        // 密码策略：`blank` / `too_short` / `too_common` 只可能来自密码；
        // `too_long` 两个字段共用，用策略值区分（密码 128 / 邮箱 254）。
        const passwordOnly: Record<string, string> = {
          blank: "邮箱和密码都不能为空",
          too_short: "密码至少 8 位",
          too_common: "这个密码太常见了，请换一个",
        };
        if (passwordOnly[reason]) {
          return passwordOnly[reason];
        }
        if (reason === "too_long") {
          return details?.max_length === 128 ? "密码最多 128 位" : "邮箱过长";
        }
        return EMAIL_REASON_MESSAGES[reason] ?? "邮箱格式不正确";
      }

      if (fields.has("email")) {
        return "邮箱格式不正确";
      }
      if (fields.has("password")) {
        return "密码不符合要求（至少 8 位，最多 128 位）";
      }
      if (fields.has("display_name")) {
        return "昵称过长，请缩短到 64 字以内";
      }
      return "提交的信息未通过校验，请检查后重试";
    }

    if (fields.has("name")) {
      return "衣物名称不能为空，且最长 120 字";
    }
    if (fields.has("category")) {
      return "衣物类别不在允许范围内";
    }
    if (fields.has("color")) {
      return "颜色最长 32 字";
    }

    if (context === "preference") {
      if (fields.has("style") || fields.has("avoid")) {
        return "偏好未通过校验：每类最多 8 条，每条最多 32 字";
      }
      return "偏好未通过校验，请检查后重试";
    }

    if (context === "draft") {
      if (fields.has("description")) {
        return "描述不能为空，且最多 200 字";
      }
      if (fields.has("asset_id")) {
        return "这张图片的识别凭据无效，请重新选择图片";
      }
      return "请求未通过校验，请重新填写";
    }

    if (context === "recommendation") {
      if (fields.has("worn_on")) {
        return "日期不合法：不能早于 2000 年，也不能晚于今天";
      }
      if (fields.has("note")) {
        return "说明最多 200 字";
      }
      if (fields.has("occasion")) {
        return "场合不在允许范围内";
      }
      if (fields.has("variant")) {
        return "「换一批」的次数超出上限，请刷新页面重试";
      }
      if (fields.has("use_model")) {
        return "模型增强开关的取值不合法";
      }
      return "请求未通过校验，请刷新页面重试";
    }

    if (context === "shopping") {
      if (fields.has("min_price_cents") || fields.has("max_price_cents")) {
        return "价格区间不合法：最低价不能高于最高价";
      }
      if (fields.has("style") || fields.has("platform")) {
        return "所选风格或购物平台暂不支持";
      }
      if (fields.has("keyword") || fields.has("color")) {
        return "关键词或颜色最长 60 字";
      }
      if (fields.has("items")) {
        return "搭配单品数量需在 1–10 件之间";
      }
      return this.message || "筛选条件未通过校验，请检查后重试";
    }

    if (context === "outfit") {
      if (fields.has("worn_on")) {
        return "穿搭日期不合法：不能早于 2000 年，也不能晚于今天";
      }
      if (fields.has("item_ids")) {
        return "请选择 1–10 件自己的衣物";
      }
      if (fields.has("occasion")) {
        return "场合不在允许范围内";
      }
      if (fields.has("note")) {
        return "备注最多 200 字";
      }
      return "记录未通过校验，请检查后重试";
    }

    return "提交的信息未通过校验，请检查后重试";
  }

  /** 兼容旧调用点：不含接口上下文，422 走最保守的说法。 */
  get userMessage(): string {
    return this.userMessageFor("item");
  }
}

const WRITE_METHODS = new Set(["POST", "PATCH", "PUT", "DELETE"]);

/**
 * `fetch` 只在"没拿到响应"时抛 `TypeError`。这里把它翻译成 `NetworkError`，
 * 但**放行** `AbortError` —— 主动取消不是故障，调用方靠它区分"我取消了"。
 */
async function safeFetch(input: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    throw new NetworkError();
  }
}

let csrfToken: string | null = null;

/** 登录/注册响应里带 `csrf_token`，登录成功后必须写进这里。 */
export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

type RequestOptions = {
  method?: string;
  body?: BodyInit | null;
  headers?: HeadersInit;
  signal?: AbortSignal;
  /** 内部用：CSRF 重取后重试时置 true，避免无限递归。 */
  retried?: boolean;
};

async function toApiError(response: Response): Promise<ApiError> {
  let payload: ApiErrorPayload = {
    code: `http_${response.status}`,
    message: response.statusText || "请求失败",
  };
  try {
    const data = (await response.json()) as { error?: ApiErrorPayload };
    if (data?.error?.code) {
      payload = data.error;
    }
  } catch {
    // 响应不是 JSON（例如反向代理返回的 HTML 502）：保留状态码级别的信息即可
  }
  return new ApiError(response.status, payload);
}

async function refreshCsrfToken(): Promise<boolean> {
  try {
    const data = await request<{ csrf_token: string }>("/auth/csrf", {
      method: "GET",
      retried: true,
    });
    csrfToken = data.csrf_token;
    return true;
  } catch {
    // 没有会话时这里会 401：交给调用方按"未登录"处理
    return false;
  }
}

/** 发一个请求；`204` 返回 `undefined`。 */
export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const isWrite = WRITE_METHODS.has(method);

  const headers = new Headers(options.headers);
  if (isWrite && csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  if (options.body && typeof options.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await safeFetch(`${API_BASE}${path}`, {
    method,
    headers,
    body: options.body ?? null,
    credentials: "include",
    cache: "no-store",
    signal: options.signal,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  if (!response.ok) {
    const error = await toApiError(response);
    // 只在"写操作 + 明确是 CSRF 问题 + 还没重试过"时重取令牌重试一次。
    // 其它失败一律原样上抛 —— 把 401 也自动重试只会把用户卡在加载态。
    if (error.isCsrfFailure && isWrite && !options.retried && (await refreshCsrfToken())) {
      return request<T>(path, { ...options, retried: true });
    }
    throw error;
  }

  return (await response.json()) as T;
}

/**
 * 取一张图片的 Blob。**必须**带凭据，所以不能换成 `<img src>`。
 *
 * 404 有两种含义（没图 / 不是我的一件衣服），前端都按"没有可显示的图片"处理。
 */
export async function fetchImage(itemId: number, signal?: AbortSignal): Promise<Blob> {
  const response = await safeFetch(`${API_BASE}/items/${itemId}/image`, {
    method: "GET",
    credentials: "include",
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    throw await toApiError(response);
  }
  return response.blob();
}

// ---------------------------------------------------------------------------
// 数据类型（与后端 schema 一一对应，不另造字段）
// ---------------------------------------------------------------------------

export type ItemCategory = "top" | "bottom" | "outerwear" | "dress" | "shoes" | "accessory" | "other";

export const ITEM_CATEGORIES: readonly { value: ItemCategory; label: string }[] = [
  { value: "top", label: "上装" },
  { value: "bottom", label: "下装" },
  { value: "outerwear", label: "外套" },
  { value: "dress", label: "连衣裙" },
  { value: "shoes", label: "鞋" },
  { value: "accessory", label: "配饰" },
  { value: "other", label: "其他" },
] as const;

export type ItemSeason = "spring" | "summer" | "autumn" | "winter";

export const ITEM_SEASONS: readonly { value: ItemSeason; label: string }[] = [
  { value: "spring", label: "春" },
  { value: "summer", label: "夏" },
  { value: "autumn", label: "秋" },
  { value: "winter", label: "冬" },
] as const;

export type ItemThickness = "thin" | "medium" | "thick";

export const ITEM_THICKNESSES: readonly { value: ItemThickness; label: string }[] = [
  { value: "thin", label: "薄" },
  { value: "medium", label: "适中" },
  { value: "thick", label: "厚" },
] as const;

export function seasonLabel(season: ItemSeason): string {
  return ITEM_SEASONS.find((entry) => entry.value === season)?.label ?? season;
}

export function thicknessLabel(thickness: ItemThickness): string {
  return ITEM_THICKNESSES.find((entry) => entry.value === thickness)?.label ?? thickness;
}

export type Item = {
  id: number;
  name: string;
  category: ItemCategory;
  color: string | null;
  /**
   * 后端用它表示"有没有图"。当前实现里它的值是一个随机存储键 ——
   * 界面**不展示**它（存储细节不该出现在客户端），只判断是否为 `null`。
   */
  image_ref: string | null;
  /** Phase 23：可选属性，null = 未填写（不是"四季通用"）。 */
  season: ItemSeason | null;
  thickness: ItemThickness | null;
  material: string | null;
  occasion: OutfitOccasion | null;
  brand: string | null;
  size: string | null;
  created_at: string;
  updated_at: string;
};

export type ItemList = {
  items: Item[];
  total: number;
  limit: number;
  offset: number;
};

export type ItemImageMeta = {
  item_id: number;
  content_type: string;
  byte_size: number;
  width: number;
  height: number;
};

export type Me = {
  public_id: string;
  display_name: string | null;
  email: string | null;
  /**
   * 角色。**只用于决定是否显示 `/admin` 入口** —— 真正的授权在每个管理端点里
   * 独立校验。把它当成"前端已经授权"是这类功能最常见的错误。
   */
  role: "user" | "admin";
};

export type AuthResult = {
  user: { public_id: string; display_name: string | null };
  csrf_token: string;
};

export function categoryLabel(category: ItemCategory): string {
  return ITEM_CATEGORIES.find((entry) => entry.value === category)?.label ?? category;
}

// ---------------------------------------------------------------------------
// Phase 6：显式偏好与穿搭记录（与后端 schema 一一对应）
// ---------------------------------------------------------------------------

export type PreferenceSource = "user_explicit" | "model_inferred";

export type PreferenceTag = {
  label: string;
  /** 本轮只会出现 `user_explicit`；`model_inferred` 是给后续阶段预留的来源标记。 */
  source: PreferenceSource;
};

export type PreferenceLimit = {
  max_per_kind: number;
  max_tag_length: number;
};

export type Preferences = {
  style: PreferenceTag[];
  avoid: PreferenceTag[];
  updated_at: string | null;
  limits: PreferenceLimit;
};

export type OutfitOccasion =
  | "work"
  | "casual"
  | "date"
  | "party"
  | "sport"
  | "travel"
  | "formal"
  | "other";

export const OUTFIT_OCCASIONS: readonly { value: OutfitOccasion; label: string }[] = [
  { value: "work", label: "通勤 / 上班" },
  { value: "casual", label: "日常休闲" },
  { value: "date", label: "约会" },
  { value: "party", label: "聚会" },
  { value: "sport", label: "运动" },
  { value: "travel", label: "出行 / 旅行" },
  { value: "formal", label: "正式场合" },
  { value: "other", label: "其他" },
] as const;

export function occasionLabel(occasion: OutfitOccasion): string {
  return OUTFIT_OCCASIONS.find((entry) => entry.value === occasion)?.label ?? occasion;
}

/** 一条快照。`item_id` 为 null 表示衣物已从衣柜删除，名称/类别/颜色仍然可读。 */
export type OutfitItemSnapshot = {
  item_id: number | null;
  name: string;
  category: ItemCategory;
  color: string | null;
  position: number;
  item_available: boolean;
};

export type OutfitSummary = {
  id: number;
  worn_on: string;
  occasion: OutfitOccasion;
  note: string | null;
  item_count: number;
  preview: string[];
  created_at: string;
  source: "wardrobe" | "inspiration";
};

export type Outfit = {
  id: number;
  worn_on: string;
  occasion: OutfitOccasion;
  note: string | null;
  items: OutfitItemSnapshot[];
  created_at: string;
  updated_at: string;
  source: "wardrobe" | "inspiration";
};

export type OutfitList = {
  items: OutfitSummary[];
  total: number;
  limit: number;
  offset: number;
};

// ---------------------------------------------------------------------------
// Phase 8：穿搭推荐（`POST /recommendations`）
// ---------------------------------------------------------------------------

export type RecommendationStatus = "ok" | "empty_wardrobe" | "insufficient_items";
export type RecommendationSource = "rules" | "model";
export type ReasonSource = "rules" | "model";

export type CandidateItem = {
  item_id: number;
  name: string;
  category: ItemCategory;
  color: string | null;
  /** 有图时前端走授权图片接口取缩略图；为 false 时连请求都不发。 */
  has_image: boolean;
};

export type RecommendationCandidate = {
  /** 只在这份响应内有效：它不是一个可以长期保存的 id。 */
  candidate_id: number;
  items: CandidateItem[];
  reasons: string[];
  reason_source: ReasonSource;
  matched_preferences: string[];
};

export type RecommendationModelUsage = {
  provider: string;
  /** 面向用户的供应商名（个人配置展示名 / 「服务端公共模型」）；null 时退回 provider */
  provider_label: string | null;
  model: string;
  fake: boolean;
  latency_ms: number | null;
  /** 这次花的是谁的额度：personal = 用户自己的 Key；public = 服务端公共模型 */
  billing: "personal" | "public" | "none";
  /** 供应商没返回 usage 时为 null —— 不估算 */
  prompt_tokens: number | null;
  completion_tokens: number | null;
};

export type ExecutionStepStatus =
  | "succeeded"
  | "skipped"
  | "degraded"
  | "aborted"
  | "failed";

export type ExecutionOutcome =
  | "completed"
  | "completed_degraded"
  | "failed"
  | "cancelled"
  | "expired";

export type ExecutionStep = {
  /** 固定流水线的步骤名（后端定义，前端只做展示映射）。 */
  name: string;
  status: ExecutionStepStatus;
  latency_ms: number;
};

/**
 * 一次运行的追踪信息。
 *
 * 后端只下发 `名字 / 状态 / 毫秒`：没有提示词、没有工具参数、没有堆栈。
 * `id` 只是用来和日志对上的随机串，不是凭据，别拿它去换任何数据。
 */
export type RecommendationExecution = {
  id: string;
  outcome: ExecutionOutcome;
  duration_ms: number;
  steps: ExecutionStep[];
  reason: string | null;
};

export type Recommendation = {
  status: RecommendationStatus;
  worn_on: string;
  occasion: OutfitOccasion;
  note: string | null;
  variant: number;
  source: RecommendationSource;
  /** 请求了模型增强却降级时的原因；纯规则模式为 null。 */
  fallback_reason: string | null;
  model: RecommendationModelUsage | null;
  /** 这次到底用了多少件衣物 —— 截断时必须如实告诉用户。 */
  wardrobe: {
    total: number;
    considered: number;
    truncated: boolean;
    note: string | null;
  };
  weather: { available: boolean; note: string };
  execution: RecommendationExecution;
  /** 服务端发出的可验证凭据；为 null 时这次不能反馈（没有候选 / 凭据没写成）。 */
  recommendation_id: string | null;
  candidates: RecommendationCandidate[];
  missing_categories: ItemCategory[];
  message: string | null;
};

/**
 * 降级原因 → 给用户看的一句话。
 *
 * 后端只回机器可读的原因码，文案在前端，因为"要不要提到模型"是展示决策。
 * 未知原因一律落到"在线增强不可用"，不会把原始码甩到界面上。
 */
export const FALLBACK_REASON_LABELS: Record<string, string> = {
  not_configured: "在线模型未配置，本次由规则生成",
  fake_provider: "当前接的是测试用假模型，结果按规则展示",
  privacy_local_only: "隐私设置为仅本地，未调用在线模型",
  timeout: "在线模型超时，本次由规则生成",
  rate_limited: "在线模型限流，本次由规则生成",
  unavailable: "在线模型暂时不可用，本次由规则生成",
  auth_failed: "在线模型凭据无效，本次由规则生成",
  invalid_output: "模型输出未通过校验，本次由规则生成",
  budget_exceeded: "模型调用配额已用尽，本次由规则生成",
  unsupported_capability: "当前模型不支持所需能力，本次由规则生成",
  input_too_long: "内容过长，模型未参与本次推荐",
  unexpected_error: "在线增强出现意外错误，本次由规则生成",
};

export function fallbackLabel(reason: string): string {
  return FALLBACK_REASON_LABELS[reason] ?? "在线增强不可用，本次由规则生成";
}

/** 费用归属的唯一一份文案：不显示余额，也不猜金额。 */
export function billingNote(billing: "personal" | "public" | "none"): string | null {
  if (billing === "personal") return "个人 Key 调用，费用由该 Key 所属账号承担";
  if (billing === "public") return "服务端公共模型额度";
  return null;
}

// ---------------------------------------------------------------------------
// Phase 9：识别草稿（`/drafts` 系列）
// ---------------------------------------------------------------------------

/** 三档确定度。**没有百分比** —— 后端不造，前端也不显示。 */
export type DraftConfidence = "certain" | "uncertain" | "unknown";
/** `fake` = 测试适配器的输出，界面必须标「测试数据」。 */
export type DraftOrigin = "text" | "vision" | "fake";

export type ItemDraft = {
  origin: DraftOrigin;
  name: string | null;
  category: ItemCategory | null;
  color: string | null;
  confidence: {
    name: DraftConfidence;
    category: DraftConfidence;
    color: DraftConfidence;
  };
  /** 需要用户确认的字段名（`uncertain` 与 `unknown` 都算）。 */
  uncertain_fields: string[];
  notes: string[];
};

export type DraftCapability = {
  available: boolean;
  provider: string | null;
  /** 面向用户的供应商名；null 时退回 provider */
  provider_label: string | null;
  model: string | null;
  fake: boolean;
  reason: string | null;
  /** `vision_not_selected` 等；前端据此决定要不要给「去设置选择视觉模型」的入口 */
  reason_code: string | null;
  /** 只有视觉探针成功过才是 true；null = 无从判断（不是「已验证」） */
  vision_verified: boolean | null;
  billing: "personal" | "public" | "none";
  max_asset_bytes: number;
  asset_ttl_hours: number;
};

export type DraftAsset = {
  asset_id: number;
  expires_at: string;
  content_type: string;
  byte_size: number;
  width: number;
  height: number;
};

export type VisionDraftResult = {
  status: "ok" | "unavailable" | "failed";
  reason: string | null;
  message: string | null;
  draft: ItemDraft | null;
  model: RecommendationModelUsage | null;
};

export const CONFIDENCE_LABELS: Record<DraftConfidence, string> = {
  certain: "确定",
  uncertain: "待确认",
  unknown: "未识别",
};

export const DRAFT_ORIGIN_LABELS: Record<DraftOrigin, string> = {
  text: "文本推测",
  vision: "图片识别",
  fake: "测试数据（非真实识别）",
};

// ---------------------------------------------------------------------------
// Phase 11：推荐反馈（`/feedback`）
// ---------------------------------------------------------------------------

export type FeedbackVerdict = "like" | "dislike";
export type FeedbackReason =
  | "fit"
  | "not_my_style"
  | "color_mismatch"
  | "wrong_occasion"
  | "uncomfortable"
  | "other";

export type FeedbackSnapshotItem = {
  item_id: number;
  name: string;
  category: ItemCategory;
  color: string | null;
};

/**
 * 一条反馈。
 *
 * `recommendation_id` 是**服务端发出的凭据**：没有它就不能打分，也不能事后假装
 * "我打过这一套的分"。`items` 是打分那一刻的快照 —— 衣物后来被删，这条记录仍然读得懂。
 */
export type Feedback = {
  id: number;
  recommendation_id: string;
  candidate_id: number;
  verdict: FeedbackVerdict;
  reason: FeedbackReason | null;
  items: FeedbackSnapshotItem[];
  worn_on: string;
  occasion: OutfitOccasion;
  source: string;
  rules_version: string;
  created_at: string;
  updated_at: string;
};

export type FeedbackList = {
  items: Feedback[];
  total: number;
  limit: number;
  offset: number;
};

export const FEEDBACK_VERDICT_LABELS: Record<FeedbackVerdict, string> = {
  like: "喜欢",
  dislike: "不喜欢",
};

/** 原因只有这几项：可聚合、有界，不会变成一段关于用户的自由文本侧写。 */
export const FEEDBACK_REASONS: readonly { value: FeedbackReason; label: string }[] = [
  { value: "fit", label: "合身/好看" },
  { value: "not_my_style", label: "不是我的风格" },
  { value: "color_mismatch", label: "颜色不搭" },
  { value: "wrong_occasion", label: "不适合这个场合" },
  { value: "uncomfortable", label: "穿着不舒服" },
  { value: "other", label: "其他" },
] as const;

export function feedbackReasonLabel(reason: FeedbackReason | null): string | null {
  if (reason === null) return null;
  return FEEDBACK_REASONS.find((entry) => entry.value === reason)?.label ?? reason;
}

// ---------------------------------------------------------------------------
// Phase 16：管理后台（`/admin` 系列）
//
// 这些接口**全部**由服务端独立鉴权：`role` 只决定入口是否显示，不构成授权。
// 因此页面即使被普通用户直接打开，拿到的也是 403，而不是数据。
// ---------------------------------------------------------------------------

export type AdminRole = "user" | "admin";
export type AdminStatus = "active" | "disabled";

/** 管理列表的一行。邮箱是**打码**后的（`a***@example.com`），后端不下发完整地址。 */
export type AdminUser = {
  public_id: string;
  display_name: string | null;
  email_masked: string | null;
  role: AdminRole;
  status: AdminStatus;
  created_at: string;
  last_seen_at: string | null;
};

export type AdminUserPage = {
  items: AdminUser[];
  total: number;
  limit: number;
  offset: number;
};

export type AdminWorkerRun = {
  task: string;
  status: string;
  started_at: string;
  duration_ms: number;
  error_class: string | null;
  counts: Record<string, number>;
};

/** 运行概览。**只有计数与状态**：没有日志正文、SQL、路径或配置值。 */
export type AdminOverview = {
  database: { state: string; latency_ms: number | null };
  users: { total: number; active: number; admins: number };
  cleanup: { pending: number; dead: number };
  recent_runs: AdminWorkerRun[];
};

export type AdminUserStatusResult = {
  public_id: string;
  status: AdminStatus;
  revoked_sessions: number;
};

export type AdminAuditEntry = {
  created_at: string;
  actor_public_id: string | null;
  action: string;
  target_public_id: string | null;
  result: "ok" | "denied" | "failed";
  error_class: string | null;
  request_id: string | null;
};

export type AdminAuditPage = { items: AdminAuditEntry[]; limit: number; offset: number };

export const ADMIN_ACTION_LABELS: Record<string, string> = {
  "user.create": "受控建号",
  "user.disable": "停用账号",
  "user.enable": "恢复账号",
  "user.revoke_sessions": "撤销会话",
  "registration.close": "关闭注册",
  "registration.open": "开放注册",
  "role.grant": "授予管理员",
  "role.revoke": "撤销管理员",
};

export function adminActionLabel(action: string): string {
  return ADMIN_ACTION_LABELS[action] ?? action;
}

export function adminOverview(): Promise<AdminOverview> {
  return request<AdminOverview>("/admin/overview");
}

export function adminUsers(params: {
  q?: string;
  limit?: number;
  offset?: number;
} = {}): Promise<AdminUserPage> {
  const search = new URLSearchParams();
  if (params.q?.trim()) {
    search.set("q", params.q.trim());
  }
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params.offset !== undefined) {
    search.set("offset", String(params.offset));
  }
  const suffix = search.toString() ? `?${search.toString()}` : "";
  return request<AdminUserPage>(`/admin/users${suffix}`);
}

/**
 * 停用 / 恢复 / 撤销会话共用同一个形状：`confirm_password` 是"近期密码确认"。
 *
 * 为什么密码走请求体而不是某个"确认令牌"：它是操作者本人的凭据，一次一用、
 * 不落库、不进审计，也没有可被重放的中间态。
 */
export function adminDisableUser(
  publicId: string,
  confirmPassword: string,
): Promise<AdminUserStatusResult> {
  return request<AdminUserStatusResult>(`/admin/users/${publicId}/disable`, {
    method: "POST",
    body: JSON.stringify({ confirm_password: confirmPassword }),
  });
}

export function adminEnableUser(
  publicId: string,
  confirmPassword: string,
): Promise<AdminUserStatusResult> {
  return request<AdminUserStatusResult>(`/admin/users/${publicId}/enable`, {
    method: "POST",
    body: JSON.stringify({ confirm_password: confirmPassword }),
  });
}

export function adminRevokeSessions(
  publicId: string,
  confirmPassword: string,
): Promise<{ public_id: string; revoked_sessions: number }> {
  return request<{ public_id: string; revoked_sessions: number }>(
    `/admin/users/${publicId}/revoke-sessions`,
    { method: "POST", body: JSON.stringify({ confirm_password: confirmPassword }) },
  );
}

export function adminRegistration(): Promise<{ open: boolean }> {
  return request<{ open: boolean }>("/admin/registration");
}

export function adminSetRegistration(
  open: boolean,
  confirmPassword: string,
): Promise<{ open: boolean }> {
  return request<{ open: boolean }>("/admin/registration", {
    method: "PUT",
    body: JSON.stringify({ open, confirm_password: confirmPassword }),
  });
}

export function adminAudit(limit = 20): Promise<AdminAuditPage> {
  return request<AdminAuditPage>(`/admin/audit?limit=${limit}`);
}

// ---------------------------------------------------------------------------
// Phase 17 补充：个人模型（BYOK）
//
// 这里的类型只描述**能看见的东西**：密钥永远不在响应里，所以类型里也没有它。
// 服务端返回的 `key_configured` 恒为 true（能列出这一行就说明密钥已存）。
// ---------------------------------------------------------------------------

export type ModelSource = "none" | "public" | "personal";

export type CatalogModel = {
  id: number;
  model_key: string;
  display_name: string;
  supports_vision: boolean;
};

export type CatalogProvider = {
  id: number;
  slug: string;
  display_name: string;
  base_url: string;
  models: CatalogModel[];
};

export type PersonalModelConfig = {
  id: number;
  display_name: string;
  provider_id: number;
  provider_name: string;
  model_key: string;
  model_display_name: string;
  enabled: boolean;
  /** 只有跑过**视觉**测试并成功才为 true；文本测试通过不会改它。 */
  vision_verified: boolean;
  last_test_at: string | null;
  last_test_status: "ok" | "failed" | null;
  last_test_error_class: string | null;
  created_at: string;
  updated_at: string;
  key_configured: boolean;
};

export type ModelSelectionSide = {
  source: ModelSource;
  config_id: number | null;
};

export type ModelSelection = {
  text: ModelSelectionSide;
  vision: ModelSelectionSide;
};

export type EffectiveModelSide = {
  source: ModelSource;
  config_id: number | null;
  label: string | null;
  model: string | null;
  enabled: boolean;
  vision_verified: boolean;
};

export type EffectiveModel = {
  text: EffectiveModelSide;
  vision: EffectiveModelSide;
  public_available: boolean;
  personal_keys_enabled: boolean;
};

export type ModelsOverview = {
  personal_keys_enabled: boolean;
  providers: CatalogProvider[];
  configs: PersonalModelConfig[];
  selection: ModelSelection;
  effective: EffectiveModel;
};

export type ModelTestResult = {
  status: "ok" | "failed";
  provider: string;
  model: string;
  latency_ms: number | null;
  error_class: string | null;
  vision_verified: boolean;
};

export function modelsOverview(): Promise<ModelsOverview> {
  return request<ModelsOverview>("/models");
}

export function createPersonalModel(input: {
  provider_id: number;
  model_key: string;
  display_name: string;
  api_key: string;
}): Promise<PersonalModelConfig> {
  return request<PersonalModelConfig>("/models/configs", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

/** `api_key` 缺省或空白 = 保留原密钥。清空密钥只能删除配置。 */
export function updatePersonalModel(
  id: number,
  patch: {
    display_name?: string;
    model_key?: string;
    api_key?: string;
    enabled?: boolean;
  },
): Promise<PersonalModelConfig> {
  return request<PersonalModelConfig>(`/models/configs/${id}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
}

export function deletePersonalModel(id: number): Promise<void> {
  return request<void>(`/models/configs/${id}`, { method: "DELETE" });
}

/** 一次有界请求（不重试、64 token、15 秒上限），可能产生费用。 */
export function testPersonalModel(id: number): Promise<ModelTestResult> {
  return request<ModelTestResult>(`/models/configs/${id}/test`, { method: "POST" });
}

export function testPersonalModelVision(id: number, file: File): Promise<ModelTestResult> {
  const form = new FormData();
  form.append("file", file);
  return request<ModelTestResult>(`/models/configs/${id}/test-vision`, {
    method: "POST",
    body: form,
  });
}

export function saveModelSelection(selection: ModelSelection): Promise<EffectiveModel> {
  return request<EffectiveModel>("/models/selection", {
    method: "PUT",
    body: JSON.stringify(selection),
  });
}

// --- 管理端目录 -------------------------------------------------------------

export type AdminCatalogModel = CatalogModel & { enabled: boolean };

export type AdminProvider = {
  id: number;
  slug: string;
  display_name: string;
  protocol: string;
  base_url: string;
  enabled: boolean;
  allow_personal_key: boolean;
  is_local_service: boolean;
  note: string | null;
  models: AdminCatalogModel[];
};

export type AdminProviderList = {
  providers: AdminProvider[];
  public_model_enabled: boolean;
};

export function adminModelProviders(): Promise<AdminProviderList> {
  return request<AdminProviderList>("/admin/model-providers");
}

export function adminCreateProvider(input: {
  slug: string;
  display_name: string;
  base_url: string;
  is_local_service?: boolean;
  note?: string | null;
  confirm_password: string;
}): Promise<AdminProvider> {
  return request<AdminProvider>("/admin/model-providers", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function adminUpdateProvider(
  id: number,
  patch: {
    display_name?: string;
    base_url?: string;
    enabled?: boolean;
    allow_personal_key?: boolean;
    is_local_service?: boolean;
    note?: string | null;
    models?: { model_key: string; display_name: string; supports_vision: boolean; enabled: boolean }[];
    confirm_password: string;
  },
): Promise<AdminProvider> {
  return request<AdminProvider>(`/admin/model-providers/${id}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}

export function adminSetPublicModel(enabled: boolean): Promise<{ enabled: boolean }> {
  return request<{ enabled: boolean }>("/admin/public-model", {
    method: "PUT",
    body: JSON.stringify({ enabled }),
  });
}

// ---------------------------------------------------------------------------
// 个人数据管理（Phase 19）
// ---------------------------------------------------------------------------

export type ExportState = "ready" | "failed" | "expired";

export type ExportJob = {
  id: number;
  state: ExportState;
  size_bytes: number | null;
  counts: Record<string, number>;
  expires_at: string | null;
  created_at: string;
  download_filename: string | null;
};

export type DeletionJob = {
  id: number;
  state: "pending" | "completed";
  requested_at: string;
  completed_at: string | null;
  message: string;
};

export function createExport(confirmPassword: string): Promise<ExportJob> {
  return request<ExportJob>("/me/export", {
    method: "POST",
    body: JSON.stringify({ confirm_password: confirmPassword }),
  });
}

export function latestExport(): Promise<ExportJob | null> {
  return request<ExportJob | null>("/me/export/latest");
}

/**
 * 下载导出文件。**必须**走授权接口：这不是 `<a href>` 能替代的
 * （Cookie 要带、且响应是附件）。文件名由服务端 Content-Disposition 给出。
 */
export async function downloadExport(id: number): Promise<Blob> {
  const response = await safeFetch(`${API_BASE}/me/export/${id}/download`, {
    credentials: "include",
    cache: "no-store",
  });
  if (!response.ok) {
    throw await toApiError(response);
  }
  return await response.blob();
}

export function requestAccountDeletion(
  confirmPassword: string,
): Promise<DeletionJob> {
  return request<DeletionJob>("/me/deletion", {
    method: "POST",
    body: JSON.stringify({
      confirm_password: confirmPassword,
      confirm: "delete_my_account",
    }),
  });
}

export function deletionStatus(): Promise<DeletionJob | null> {
  return request<DeletionJob | null>("/me/deletion");
}

/**
 * 认证能力摘要（公开端点，不含任何账号信息）。
 *
 * 申请找回密码**无论邮箱是否存在都返回 202**（防枚举），所以从响应上分辨不出
 * 信有没有发出去。`MAIL_BACKEND` 未启用时界面只能靠这个字段说"暂未开放"，
 * 而不是显示"已发送"。
 */
export function authCapabilities(): Promise<{
  password_reset: boolean;
  email_verification: boolean;
}> {
  return request<{ password_reset: boolean; email_verification: boolean }>(
    "/auth/capabilities",
  );
}

/**
 * 修改密码（`POST /auth/password`）。
 *
 * 需要当前密码；成功后会撤销**其他**会话，当前会话保留。
 * 邮件通道关闭时，这是用户唯一能主动轮换口令的路径。
 */
export function changePassword(
  currentPassword: string,
  newPassword: string,
): Promise<{ revoked_sessions: number }> {
  return request<{ revoked_sessions: number }>("/auth/password", {
    method: "POST",
    body: JSON.stringify({
      current_password: currentPassword,
      new_password: newPassword,
    }),
  });
}

export function requestPasswordReset(email: string): Promise<{ status: "accepted" }> {
  return request<{ status: "accepted" }>("/auth/password-reset/request", {
    method: "POST",
    body: JSON.stringify({ email }),
  });
}

export function confirmPasswordReset(
  token: string,
  newPassword: string,
): Promise<{ revoked_sessions: number }> {
  return request<{ revoked_sessions: number }>("/auth/password-reset/confirm", {
    method: "POST",
    body: JSON.stringify({ token, new_password: newPassword }),
  });
}

// ---------------------------------------------------------------------------
// Phase 21：购物平台好物推荐（`/shopping/*`）
// ---------------------------------------------------------------------------

export type ShoppingSort = "relevance" | "price_asc" | "price_desc";

export type ShoppingStyleOption = { id: string; label: string };
export type ShoppingPlatformOption = { id: string; name: string };
export type ShoppingPricePreset = {
  id: string;
  label: string;
  min_price_cents: number | null;
  max_price_cents: number | null;
};
export type ShoppingSortOption = { value: ShoppingSort; label: string };

export type ShoppingMeta = {
  enabled: boolean;
  provider: string | null;
  data_source: string | null;
  disclaimer: string;
  styles: ShoppingStyleOption[];
  platforms: ShoppingPlatformOption[];
  price_presets: ShoppingPricePreset[];
  sorts: ShoppingSortOption[];
  max_limit: number;
  default_limit: number;
};

export type ShoppingProduct = {
  offer_id: string;
  title: string;
  category: ItemCategory;
  color: string | null;
  styles: ShoppingStyleOption[];
  /** 整数分；展示时换算成元 */
  price_cents: number;
  currency: string;
  platform: string;
  platform_name: string;
  shop: string;
  /** 外部购物平台地址（仅 https）；打开时必须带 noopener noreferrer */
  url: string;
  /** 商品主图（仅 https）；null 表示平台没给图，应显示品类图标而不是占位图 */
  image_url: string | null;
  /** 同款推荐里说明匹配了哪些条件；普通搜索为 null */
  reason: string | null;
};

export type ShoppingSearchRequest = {
  keyword?: string;
  category?: ItemCategory;
  color?: string;
  style?: string;
  platform?: string;
  min_price_cents?: number;
  max_price_cents?: number;
  sort?: ShoppingSort;
  limit?: number;
  offset?: number;
};

export type ShoppingSearchResult = {
  items: ShoppingProduct[];
  total: number;
  limit: number;
  offset: number;
  provider: string;
  data_source: string;
  disclaimer: string;
  /** 如实说明：某个平台本轮没查成、部分商品因缺链接/价格被跳过。必须展示给用户。 */
  notes: string[];
};

export type ShoppingOutfitItem = {
  name: string;
  category: ItemCategory;
  color?: string | null;
};

export type ShoppingOutfitRequest = {
  items: ShoppingOutfitItem[];
  style?: string;
  platform?: string;
  min_price_cents?: number;
  max_price_cents?: number;
  sort?: ShoppingSort;
  per_category?: number;
};

export type ShoppingGroup = {
  category: ItemCategory;
  source_item_name: string;
  color: string | null;
  offers: ShoppingProduct[];
  note: string | null;
};

export type ShoppingOutfitResult = {
  groups: ShoppingGroup[];
  style: string | null;
  platform: string | null;
  min_price_cents: number | null;
  max_price_cents: number | null;
  per_category: number;
  provider: string;
  data_source: string;
  disclaimer: string;
  /** 本次同款推荐收集到的平台说明（去重）；含义同搜索接口的 `notes`。 */
  notes: string[];
};

export type ShoppingPreferences = {
  min_price_cents: number | null;
  max_price_cents: number | null;
  style: string | null;
  platform: string | null;
  updated_at: string | null;
};

export function fetchShoppingMeta(signal?: AbortSignal): Promise<ShoppingMeta> {
  return request<ShoppingMeta>("/shopping/meta", { signal });
}

export function searchShopping(
  payload: ShoppingSearchRequest,
  signal?: AbortSignal,
): Promise<ShoppingSearchResult> {
  return request<ShoppingSearchResult>("/shopping/search", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function recommendShoppingOutfit(
  payload: ShoppingOutfitRequest,
  signal?: AbortSignal,
): Promise<ShoppingOutfitResult> {
  return request<ShoppingOutfitResult>("/shopping/outfit", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function getShoppingPreferences(signal?: AbortSignal): Promise<ShoppingPreferences> {
  return request<ShoppingPreferences>("/shopping/preferences", { signal });
}

export function saveShoppingPreferences(
  payload: {
    min_price_cents: number | null;
    max_price_cents: number | null;
    style: string | null;
    platform: string | null;
  },
  signal?: AbortSignal,
): Promise<ShoppingPreferences> {
  return request<ShoppingPreferences>("/shopping/preferences", {
    method: "PUT",
    body: JSON.stringify(payload),
    signal,
  });
}

// ---------------------------------------------------------------------------
// Phase 24：购物收藏与比价（`/shopping/favorites*`）
// ---------------------------------------------------------------------------

export type ShoppingPriceAlert = {
  /** 同类、且严格比收藏价便宜的商品条数 */
  cheaper_count: number;
  best_price_cents: number;
  best_platform_name: string;
};

export type ShoppingFavorite = {
  offer_id: string;
  title: string;
  category: ItemCategory;
  color: string | null;
  price_cents: number;
  currency: string;
  platform: string;
  platform_name: string;
  shop: string;
  url: string;
  created_at: string;
  /** 同类更低价提示；没有更便宜的同类商品时为 null */
  price_alert: ShoppingPriceAlert | null;
};

export type ShoppingFavoritesResult = {
  items: ShoppingFavorite[];
  total: number;
};

export function fetchShoppingFavorites(signal?: AbortSignal): Promise<ShoppingFavoritesResult> {
  return request<ShoppingFavoritesResult>("/shopping/favorites", { signal });
}

export function addShoppingFavorite(product: {
  offer_id: string;
  title: string;
  category: ItemCategory;
  color: string | null;
  price_cents: number;
  currency: string;
  platform: string;
  platform_name: string;
  shop: string;
  url: string;
}): Promise<ShoppingFavorite> {
  return request<ShoppingFavorite>("/shopping/favorites", {
    method: "POST",
    body: JSON.stringify({
      offer_id: product.offer_id,
      title: product.title,
      category: product.category,
      color: product.color,
      price_cents: product.price_cents,
      currency: product.currency,
      platform: product.platform,
      platform_name: product.platform_name,
      shop: product.shop,
      url: product.url,
    }),
  });
}

export function removeShoppingFavorite(offerId: string): Promise<void> {
  return request<void>(`/shopping/favorites/${encodeURIComponent(offerId)}`, {
    method: "DELETE",
  });
}
