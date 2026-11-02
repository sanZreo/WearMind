"""受控穿搭工作流（Phase 10）：确定性状态机 + 有界执行 + 可追踪。

## 状态图

```
        POST /recommendations（身份 + Origin + CSRF + 限流，全部在 HTTP 层）
                              │
                              ▼
                     ┌─────────────────┐
                     │ validate_input  │  归一化日期/说明，复核 schema 之外的边界
                     └────────┬────────┘
                              ▼
                     ┌─────────────────┐  tool: wardrobe.read
                     │ read_wardrobe   │  ← 归属来自 UserContext，参数里没有 user_id
                     └────────┬────────┘
                              ▼
                     ┌─────────────────┐  tool: preferences.read
                     │read_preferences │
                     └────────┬────────┘
                              ▼
                     ┌─────────────────┐  规则组合（plan_outfits，不复制算法）
                     │ build_candidates│
                     └────────┬────────┘
                              ▼
                     ┌─────────────────┐  未请求/未配置/隐私 → skipped
                     │  model_enhance  │  调用失败 → degraded（规则结果照常返回）
                     └────────┬────────┘
                              ▼
                     ┌─────────────────┐  幻觉编号/越权衣物 → degraded
                     │ validate_output │
                     └────────┬────────┘
                              ▼
                   终态：completed / completed_degraded
```

任何一步之前都会检查取消与总预算；越界即进入终态 `cancelled` / `expired`，
**不产出部分结果**。步数超过 `MAX_STEPS` 进入 `failed(step_limit)` —— 那是代码
错误（有人往流水线里加了太多步骤），不是用户错误。

## 为什么不是 Agent 框架

流水线是**固定顺序**的六步，没有"模型决定下一步调哪个工具"这一层：模型只能对
已经算好的候选排序与写理由，它没有工具可调。既然没有自主决策，就不需要 planner、
不需要工具路由器、也不需要多轮循环 —— 那些东西只有在"步骤由模型决定"时才有价值。
真要做工具调用，`ToolRegistry` 是唯一入口，且它现在只有两个只读工具。

## 日志边界

只写：执行 ID、步骤名、状态、耗时、错误类别、计数。**不写**提示词、备注、衣物
名称、偏好全文、模型输出正文、异常消息与堆栈。失败时按类别映射成固定字符串，
因此不会新增原始异常链日志。
"""

from __future__ import annotations

import logging
import secrets
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.llm import LlmError

logger = logging.getLogger(__name__)

#: 一次运行最多执行多少步。
#:
#: 固定流水线是 8 步（Phase 11 加了 `read_feedback` 与 `record_receipt`），
#: 这里留 2 步余量；**不**随流水线自动增长 —— 它的作用正是让"有人往流水线里
#: 无限加步骤"在上线前就炸掉。
MAX_STEPS = 10

#: 默认总预算（秒）。比模型增强的 8 秒宽，留给读库、规则计算与序列化。
DEFAULT_DEADLINE_S = 15.0


class StepStatus(StrEnum):
    succeeded = "succeeded"
    skipped = "skipped"
    #: 试过但失败了，调用方已回退到别的路径（例如规则结果）
    degraded = "degraded"
    #: 被取消/超时打断，**没有**完成
    aborted = "aborted"
    #: 这一步失败并导致整个运行失败
    failed = "failed"


class WorkflowOutcome(StrEnum):
    completed = "completed"
    #: 结果可用，但有一条路径降级了（例如模型不可用 → 规则结果）
    completed_degraded = "completed_degraded"
    failed = "failed"
    cancelled = "cancelled"
    expired = "expired"


class WorkflowAborted(Exception):
    """取消或超时。**不是错误**：调用方按 `expired` 决定终态。"""

    __slots__ = ("expired", "reason")

    def __init__(self, *, expired: bool, reason: str) -> None:
        super().__init__(reason)
        self.expired = expired
        self.reason = reason


class StepLimitExceeded(Exception):
    """流水线超出自身上限。属代码错误，不是用户输入问题。"""


class WorkflowInputRejected(Exception):
    """工作流边界复核失败（schema 之外那一层）。"""


class StepReporter(Protocol):
    """给业务服务用的最小回调面：只说"这一步结束了、什么状态"。"""

    def note(self, name: str, status: StepStatus, detail: str | None = None) -> None: ...


def new_execution_id() -> str:
    """16 位十六进制。只为把一次请求的日志串起来，**不是**访问凭据。"""
    return secrets.token_hex(8)


# ---------------------------------------------------------------------------
# 取消 / 预算
# ---------------------------------------------------------------------------


class CancellationToken:
    """取消标记 + 总截止时间。

    时钟可注入，因此"超时"可以在测试里一秒内走完，不必真的等 15 秒。

    取消是**协作式**的：它只在步骤边界生效。已经在进行的模型调用不会被强行
    打断（Python 线程无法安全中断），但它的结果不会被采用 —— 这正是
    `WorkflowAborted` 在下一步之前抛出的原因。
    """

    __slots__ = ("_cancelled", "_clock", "_deadline", "_lock", "_reason")

    def __init__(
        self,
        deadline_s: float = DEFAULT_DEADLINE_S,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._deadline = clock() + max(0.0, deadline_s)
        self._lock = threading.Lock()
        self._cancelled = False
        self._reason = ""

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason or "cancelled"

    def cancel(self, reason: str = "client") -> None:
        """第一次取消生效；后来的调用不覆盖原因。

        否则"被更新的一次请求取代"会被随后的超时检查改写成 `deadline`，
        用户看到的解释就变成了另一回事。
        """
        with self._lock:
            if not self._cancelled:
                self._cancelled = True
                self._reason = reason

    def expired(self) -> bool:
        return self._clock() >= self._deadline

    def remaining_s(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def check(self) -> None:
        if self.cancelled:
            raise WorkflowAborted(expired=False, reason=self.reason)
        if self.expired():
            raise WorkflowAborted(expired=True, reason="deadline")


# ---------------------------------------------------------------------------
# 步骤记录
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepRecord:
    name: str
    status: StepStatus
    #: 距上一步结束（或运行开始）的毫秒数。业务内部步骤没有自己的计时器，
    #: 用相邻事件的时间差归属 —— 这是**实测**，不是编出来的数。
    latency_ms: int
    #: 机器可读的短标记（`candidates=3` / `fallback=timeout`），**不**给最终用户看。
    detail: str | None = None


class StepRecorder:
    """收集步骤，并在每次进入新步骤前把"还能不能继续"检查一遍。"""

    __slots__ = ("_clock", "_degraded", "_last", "_max_steps", "_steps", "_token")

    def __init__(
        self,
        token: CancellationToken,
        *,
        max_steps: int = MAX_STEPS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token = token
        self._max_steps = max_steps
        self._clock = clock
        self._steps: list[StepRecord] = []
        self._last = clock()
        self._degraded: str | None = None

    @property
    def steps(self) -> tuple[StepRecord, ...]:
        return tuple(self._steps)

    @property
    def degraded(self) -> str | None:
        return self._degraded

    def degrade(self, reason: str) -> None:
        """标记"结果可用但有路径降级了"。第一次生效，避免被后续原因覆盖。"""
        if self._degraded is None:
            self._degraded = reason

    def remaining_s(self) -> float:
        """本次运行还剩多少秒。业务层据此收紧自己的模型预算。"""
        return self._token.remaining_s()

    def _admit(self) -> None:
        self._token.check()
        if len(self._steps) >= self._max_steps:
            raise StepLimitExceeded(f"workflow exceeded {self._max_steps} steps")

    def _record(self, name: str, status: StepStatus, latency_ms: int, detail: str | None) -> None:
        self._steps.append(
            StepRecord(name=name, status=status, latency_ms=latency_ms, detail=detail)
        )

    def note(self, name: str, status: StepStatus, detail: str | None = None) -> None:
        """记录一个**已经完成**的步骤（由业务服务的回调触发）。"""
        self._admit()
        now = self._clock()
        self._record(name, status, max(0, int((now - self._last) * 1000)), detail)
        self._last = now

    @contextmanager
    def step(self, name: str, detail: str | None = None) -> Iterator[None]:
        """执行并记录一个由工作流自己编排的步骤。"""
        try:
            self._admit()
        except WorkflowAborted:
            # 步骤**没有开始**：记一条 aborted 而不是"什么都没发生"。
            # 否则追踪里看不出"流水线是在哪一步被取消挡住的"。
            now = self._clock()
            self._record(
                name, StepStatus.aborted, max(0, int((now - self._last) * 1000)), "aborted"
            )
            self._last = now
            raise

        started = self._clock()
        try:
            yield
        except BaseException:
            now = self._clock()
            # 被打断与"真正失败"要分开：前者是取消/超时，后者是这一步自己出错。
            # 失败时不记录异常消息（可能带 SQL、DSN 或提示词片段），只留类别。
            aborted = isinstance(sys.exc_info()[1], WorkflowAborted)
            self._record(
                name,
                StepStatus.aborted if aborted else StepStatus.failed,
                max(0, int((now - started) * 1000)),
                "aborted" if aborted else "error",
            )
            self._last = now
            raise
        ended = self._clock()
        self._record(name, StepStatus.succeeded, max(0, int((ended - started) * 1000)), detail)
        self._last = ended


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowRun[T]:
    execution_id: str
    outcome: WorkflowOutcome
    steps: tuple[StepRecord, ...]
    duration_ms: int
    #: 终态原因：`superseded` / `deadline` / `step_limit` / 模型错误类别 / `internal_error`。
    #: 完成时为降级原因或 `None`。
    reason: str | None = None
    #: 只有 `completed*` 才有值；取消、超时、失败一律为 `None`（不返回部分结果）。
    result: T | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in (WorkflowOutcome.completed, WorkflowOutcome.completed_degraded)


class WorkflowRunner:
    """执行一条固定流水线。自身不依赖任何业务类型，测试可以塞任意 `body`。"""

    __slots__ = ("_clock", "_deadline_s", "_max_steps")

    def __init__(
        self,
        *,
        deadline_s: float = DEFAULT_DEADLINE_S,
        max_steps: int = MAX_STEPS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._deadline_s = deadline_s
        self._max_steps = max_steps
        self._clock = clock

    @property
    def deadline_s(self) -> float:
        return self._deadline_s

    @property
    def clock(self) -> Callable[[], float]:
        """暴露时钟，让测试能造一个**同源**的取消令牌（否则两边时间轴不一致）。"""
        return self._clock

    def start(self) -> tuple[str, CancellationToken]:
        return new_execution_id(), CancellationToken(self._deadline_s, clock=self._clock)

    def execute[T](
        self,
        *,
        execution_id: str,
        token: CancellationToken,
        body: Callable[[StepRecorder], T],
    ) -> WorkflowRun[T]:
        started = self._clock()
        recorder = StepRecorder(token, max_steps=self._max_steps, clock=self._clock)
        outcome = WorkflowOutcome.completed
        reason: str | None = None
        result: T | None = None

        try:
            result = body(recorder)
        except WorkflowAborted as exc:
            outcome = WorkflowOutcome.expired if exc.expired else WorkflowOutcome.cancelled
            reason = exc.reason
        except StepLimitExceeded:
            outcome = WorkflowOutcome.failed
            reason = "step_limit"
        except WorkflowInputRejected:
            outcome = WorkflowOutcome.failed
            reason = "input_invalid"
        except LlmError as exc:
            outcome = WorkflowOutcome.failed
            reason = exc.category.value
        except Exception:  # noqa: BLE001 - 工作流边界必须收口，且**不得**记录异常内容
            outcome = WorkflowOutcome.failed
            reason = "internal_error"
        else:
            if recorder.degraded is not None:
                outcome = WorkflowOutcome.completed_degraded
                reason = recorder.degraded

        run = WorkflowRun(
            execution_id=execution_id,
            outcome=outcome,
            steps=recorder.steps,
            duration_ms=max(0, int((self._clock() - started) * 1000)),
            reason=reason,
            result=result,
        )
        _log_run(run)
        return run


def _log_run(run: WorkflowRun[object]) -> None:
    counts = Counter(step.status for step in run.steps)
    write = logger.info if run.ok else logger.warning
    write(
        "workflow.finished execution=%s outcome=%s steps=%d ok=%d skipped=%d "
        "degraded=%d aborted=%d failed=%d duration_ms=%d reason=%s",
        run.execution_id,
        run.outcome.value,
        len(run.steps),
        counts[StepStatus.succeeded],
        counts[StepStatus.skipped],
        counts[StepStatus.degraded],
        counts[StepStatus.aborted],
        counts[StepStatus.failed],
        run.duration_ms,
        run.reason or "-",
    )
    # 步骤名与耗时是可记录的（要求里明确允许）；提示词、备注、衣物名一律不在这里。
    for step in run.steps:
        logger.debug(
            "workflow.step execution=%s name=%s status=%s latency_ms=%d detail=%s",
            run.execution_id,
            step.name,
            step.status.value,
            step.latency_ms,
            step.detail or "-",
        )


# ---------------------------------------------------------------------------
# 同一用户的在跑运行（最新优先）
# ---------------------------------------------------------------------------


class LiveRuns:
    """每个用户同时只保留一次在跑的运行。

    存在的理由不是"省资源"，而是**旧请求不能覆盖新选择**：用户改了日期又点了一次
    "生成"，第一次的响应即使晚到也不该被采用。前端有请求序号，服务端这一层再把
    第一次的模型调用开销省掉（它已经不再被需要）。

    只保存"正在跑"的令牌，跑完即删 —— 它不是运行历史，不落库、不留输入输出。
    """

    __slots__ = ("_live", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[int, tuple[str, CancellationToken]] = {}

    def start(
        self, user_id: int, execution_id: str, *, deadline_s: float
    ) -> tuple[CancellationToken, str | None]:
        """登记一次新运行，并取消同一用户上一次还在跑的运行。

        返回 `(本次的令牌, 被取代的执行 ID 或 None)`。
        """
        token = CancellationToken(deadline_s)
        with self._lock:
            previous = self._live.get(user_id)
            self._live[user_id] = (execution_id, token)
        superseded: str | None = None
        if previous is not None and previous[0] != execution_id:
            previous[1].cancel("superseded")
            superseded = previous[0]
        return token, superseded

    def finish(self, user_id: int, execution_id: str) -> None:
        with self._lock:
            current = self._live.get(user_id)
            if current is not None and current[0] == execution_id:
                del self._live[user_id]

    def live_count(self) -> int:
        with self._lock:
            return len(self._live)


#: 进程内单例。多 worker 部署时各自一份 —— 它只影响"同一用户并发请求"的取舍，
#: 不影响正确性（最坏情况是两次都跑完，前端仍按序号丢弃旧的那个）。
live_runs = LiveRuns()


__all__ = [
    "DEFAULT_DEADLINE_S",
    "MAX_STEPS",
    "CancellationToken",
    "LiveRuns",
    "StepLimitExceeded",
    "StepRecord",
    "StepRecorder",
    "StepReporter",
    "StepStatus",
    "WorkflowAborted",
    "WorkflowInputRejected",
    "WorkflowOutcome",
    "WorkflowRun",
    "WorkflowRunner",
    "live_runs",
    "new_execution_id",
]
