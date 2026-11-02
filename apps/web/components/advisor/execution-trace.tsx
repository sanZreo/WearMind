"use client";

/**
 * 执行追踪（Phase 10）。
 *
 * 只展示后端下发的三样东西：**步骤名、状态、耗时**。提示词、工具参数、模型原始
 * 输出一律不出现在这里 —— 它们既不该给用户看，也不该出现在浏览器内存里。
 *
 * 默认折叠：用户先看到"执行 #abcd1234 · 用时 84ms · 六步全部完成"这一行，
 * 想追问细节时再展开。这比把六个步骤铺开更接近"简洁进度"的要求。
 */

import type { ExecutionOutcome, ExecutionStepStatus, RecommendationExecution } from "@/lib/api";

const STEP_LABELS: Record<string, string> = {
  validate_input: "校验输入",
  read_wardrobe: "读取衣柜",
  read_preferences: "读取偏好",
  build_candidates: "生成候选",
  model_enhance: "在线增强",
  validate_output: "校验结果",
};

const STATUS_LABELS: Record<ExecutionStepStatus, string> = {
  succeeded: "完成",
  skipped: "跳过",
  degraded: "已降级",
  aborted: "已中止",
  failed: "失败",
};

const STATUS_TONES: Record<ExecutionStepStatus, string> = {
  succeeded: "text-stone-600 dark:text-stone-300",
  skipped: "text-stone-400",
  degraded: "text-amber-700 dark:text-amber-300",
  aborted: "text-red-600 dark:text-red-400",
  failed: "text-red-600 dark:text-red-400",
};

const OUTCOME_LABELS: Record<ExecutionOutcome, string> = {
  completed: "完成",
  completed_degraded: "完成（有降级）",
  failed: "失败",
  cancelled: "已取消",
  expired: "已超时",
};

/** 未知步骤名不隐藏、也不翻译成编造的名字：直接显示原名，让人看得出契约变了。 */
function stepLabel(name: string): string {
  return STEP_LABELS[name] ?? name;
}

export function ExecutionTrace({ execution }: { execution: RecommendationExecution }) {
  const finished = execution.steps.filter((step) => step.status === "succeeded").length;

  return (
    <details className="rounded-lg border border-stone-200 bg-white/60 px-3 py-2 text-[11px] dark:border-stone-800 dark:bg-stone-900/40">
      <summary className="cursor-pointer list-none text-stone-500 dark:text-stone-400">
        执行 #{execution.id.slice(0, 8)} · {OUTCOME_LABELS[execution.outcome]} ·{" "}
        {execution.duration_ms}ms · {finished}/{execution.steps.length} 步完成
      </summary>
      <ol className="mt-2 space-y-1">
        {execution.steps.map((step, index) => (
          <li
            key={`${step.name}-${index}`}
            className="flex items-baseline justify-between gap-3"
          >
            <span className="text-stone-600 dark:text-stone-300">
              {index + 1}. {stepLabel(step.name)}
            </span>
            <span className="flex items-baseline gap-2">
              <span className={STATUS_TONES[step.status]}>{STATUS_LABELS[step.status]}</span>
              <span className="tabular-nums text-stone-400">{step.latency_ms}ms</span>
            </span>
          </li>
        ))}
      </ol>
      <p className="mt-2 leading-5 text-stone-400">
        这里只有步骤与耗时；提示词、模型原始输出与内部参数不会出现在页面或响应里。
      </p>
    </details>
  );
}
