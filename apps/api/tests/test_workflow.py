"""受控工作流状态机的测试（Phase 10）。

不打数据库、不联网、不碰真实时钟：`WorkflowRunner` 的时钟可注入，所以"超时"
在毫秒级就能验证，不必真的等 15 秒。

覆盖的是**边界**，不是业务结果（那在 `test_recommendation_service.py`）：

| 场景 | 期望终态 |
|---|---|
| 正常跑完六步 | `completed`，步骤顺序与记录一致 |
| 有一步降级 | `completed_degraded`，`reason` 是降级原因 |
| 第一步就已被取消 | `cancelled`，`result is None` |
| 两步之间被取消 | `cancelled`，被打断那步记 `aborted` |
| 步骤间超预算 | `expired` |
| 步数超过上限 | `failed(step_limit)` |
| 未预期异常 | `failed(internal_error)`，且日志里**没有**异常消息 |
| 模型错误 | `failed(<类别>)` |
"""

from __future__ import annotations

import logging

import pytest
from app.llm.errors import LlmAuthError, LlmTimeout
from app.services.workflow import (
    CancellationToken,
    LiveRuns,
    StepLimitExceeded,
    StepStatus,
    WorkflowInputRejected,
    WorkflowOutcome,
    WorkflowRunner,
    new_execution_id,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


class _Clock:
    """可手动推进的单调时钟。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_runner(*, deadline_s: float = 5.0, max_steps: int = 8, clock: _Clock | None = None):
    clock = clock or _Clock()
    runner = WorkflowRunner(deadline_s=deadline_s, max_steps=max_steps, clock=clock)
    return runner, clock


def run(runner, body, *, execution_id: str = "abc123"):
    token = CancellationToken(runner.deadline_s, clock=runner.clock)
    return runner.execute(execution_id=execution_id, token=token, body=body)


# ---------------------------------------------------------------------------
# 状态流转
# ---------------------------------------------------------------------------


def test_steps_are_recorded_in_order_and_the_run_completes():
    runner, _clock = make_runner()

    def body(recorder):
        with recorder.step("validate_input"):
            pass
        recorder.note("build_candidates", StepStatus.succeeded, "candidates=3")
        return "payload"

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.completed
    assert run_.ok is True
    assert run_.result == "payload"
    assert [step.name for step in run_.steps] == ["validate_input", "build_candidates"]
    assert all(step.status is StepStatus.succeeded for step in run_.steps)
    assert run_.reason is None


def test_degrade_marks_the_run_as_completed_degraded():
    runner, _clock = make_runner()

    def body(recorder):
        with recorder.step("model_enhance"):
            recorder.degrade("timeout")
        recorder.degrade("invalid_output")  # 第二次不覆盖第一次
        return "still usable"

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.completed_degraded
    assert run_.ok is True
    assert run_.reason == "timeout"
    assert run_.result == "still usable"


def test_skipped_steps_keep_their_place_in_the_trace():
    runner, _clock = make_runner()

    def body(recorder):
        recorder.note("model_enhance", StepStatus.skipped, "not_requested")

    run_ = run(runner, body)

    assert run_.steps[0].status is StepStatus.skipped
    assert run_.outcome is WorkflowOutcome.completed


# ---------------------------------------------------------------------------
# 取消与超时
# ---------------------------------------------------------------------------


def test_cancelled_before_the_first_step_stops_the_pipeline():
    runner, _clock = make_runner()
    token = CancellationToken(5.0, clock=runner._clock)
    token.cancel("superseded")

    def body(recorder):
        with recorder.step("validate_input"):
            pytest.fail("取消之后不应再执行任何步骤")

    run_ = runner.execute(execution_id="cancelled-1", token=token, body=body)

    assert run_.outcome is WorkflowOutcome.cancelled
    assert run_.reason == "superseded"
    assert run_.result is None
    # 一步都没开始，但追踪里仍留下"卡在哪一步"的痕迹
    assert [step.name for step in run_.steps] == ["validate_input"]
    assert run_.steps[0].status is StepStatus.aborted


def test_cancel_between_steps_marks_the_interrupted_step_as_aborted():
    runner, _clock = make_runner()
    token = CancellationToken(5.0, clock=runner._clock)

    def body(recorder):
        with recorder.step("first"):
            pass
        token.cancel("superseded")
        with recorder.step("second"):
            pytest.fail("取消之后不应进入第二步")

    run_ = runner.execute(execution_id="cancelled-2", token=token, body=body)

    assert run_.outcome is WorkflowOutcome.cancelled
    assert [step.name for step in run_.steps] == ["first", "second"]
    assert run_.steps[0].status is StepStatus.succeeded
    assert run_.steps[1].status is StepStatus.aborted
    assert run_.result is None


def test_deadline_is_enforced_between_steps():
    clock = _Clock()
    runner, _ = make_runner(deadline_s=1.0, clock=clock)
    token = CancellationToken(1.0, clock=clock)

    def body(recorder):
        with recorder.step("slow"):
            clock.advance(1.5)
        with recorder.step("never"):
            pytest.fail("超预算之后不应再进入下一步")

    run_ = runner.execute(execution_id="expired-1", token=token, body=body)

    assert run_.outcome is WorkflowOutcome.expired
    assert run_.reason == "deadline"
    assert run_.result is None
    assert run_.steps[-1].status is StepStatus.aborted


def test_remaining_budget_shrinks_over_time():
    clock = _Clock()
    token = CancellationToken(10.0, clock=clock)

    assert token.remaining_s() == pytest.approx(10.0)
    clock.advance(4.0)
    assert token.remaining_s() == pytest.approx(6.0)
    clock.advance(100.0)
    assert token.remaining_s() == 0.0
    assert token.expired() is True


# ---------------------------------------------------------------------------
# 有界
# ---------------------------------------------------------------------------


def test_step_limit_stops_runaway_pipelines():
    runner, _clock = make_runner(max_steps=2)

    def body(recorder):
        for index in range(3):
            with recorder.step(f"step{index}"):
                pass
        pytest.fail("超过步数上限后不应继续")

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.failed
    assert run_.reason == "step_limit"
    assert len(run_.steps) == 2


def test_step_limit_also_applies_to_reported_steps():
    """业务服务报的步骤与工作流自己跑的同属一条流水线，共用同一个上限。"""
    runner, _clock = make_runner(max_steps=1)

    def body(recorder):
        recorder.note("first", StepStatus.succeeded)
        recorder.note("second", StepStatus.succeeded)

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.failed
    assert run_.reason == "step_limit"


def test_exceeding_the_limit_is_a_hard_error_not_a_silent_truncation():
    with pytest.raises(StepLimitExceeded):
        token = CancellationToken(5.0)
        from app.services.workflow import StepRecorder

        recorder = StepRecorder(token, max_steps=1)
        recorder.note("a", StepStatus.succeeded)
        recorder.note("b", StepStatus.succeeded)


# ---------------------------------------------------------------------------
# 失败分类
# ---------------------------------------------------------------------------


def test_unexpected_error_becomes_internal_error_without_leaking_the_message(caplog):
    runner, _clock = make_runner()

    def body(recorder):
        with recorder.step("read_wardrobe"):
            raise RuntimeError("password=hunter2 host=10.0.0.5")

    with caplog.at_level(logging.DEBUG, logger="app.services.workflow"):
        run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.failed
    assert run_.reason == "internal_error"
    assert run_.result is None
    assert run_.steps[0].status is StepStatus.failed
    assert "hunter2" not in caplog.text
    assert "10.0.0.5" not in caplog.text


def test_model_errors_are_classified_by_category():
    runner, _clock = make_runner()

    def body(recorder):
        raise LlmAuthError("invalid api key sk-live-123456")

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.failed
    assert run_.reason == "auth_failed"


def test_timeout_error_keeps_its_own_category():
    runner, _clock = make_runner()

    def body(recorder):
        raise LlmTimeout("too slow")

    run_ = run(runner, body)

    assert run_.reason == "timeout"


def test_workflow_input_rejection_is_reported_separately():
    runner, _clock = make_runner()

    def body(recorder):
        raise WorkflowInputRejected("note too long")

    run_ = run(runner, body)

    assert run_.outcome is WorkflowOutcome.failed
    assert run_.reason == "input_invalid"


# ---------------------------------------------------------------------------
# 同一用户的在跑运行
# ---------------------------------------------------------------------------


def test_a_newer_run_supersedes_the_previous_one_for_the_same_user():
    registry = LiveRuns()

    first_token, superseded = registry.start(1, "run-a", deadline_s=5.0)
    assert superseded is None
    assert first_token.cancelled is False

    second_token, superseded = registry.start(1, "run-b", deadline_s=5.0)

    assert superseded == "run-a"
    assert first_token.cancelled is True
    assert first_token.reason == "superseded"
    assert second_token.cancelled is False
    assert registry.live_count() == 1


def test_runs_of_different_users_do_not_cancel_each_other():
    registry = LiveRuns()

    alice, _ = registry.start(1, "run-a", deadline_s=5.0)
    bob, superseded = registry.start(2, "run-b", deadline_s=5.0)

    assert superseded is None
    assert alice.cancelled is False
    assert bob.cancelled is False
    assert registry.live_count() == 2


def test_finish_only_clears_its_own_entry():
    registry = LiveRuns()
    first, _ = registry.start(1, "run-a", deadline_s=5.0)
    registry.start(1, "run-b", deadline_s=5.0)

    # 旧运行收尾时不能把新运行的登记删掉
    registry.finish(1, "run-a")
    assert registry.live_count() == 1

    registry.finish(1, "run-b")
    assert registry.live_count() == 0
    # 重复收尾是幂等的
    registry.finish(1, "run-b")
    assert first.cancelled is True


def test_execution_ids_are_random_and_not_sequential():
    ids = {new_execution_id() for _ in range(50)}

    assert len(ids) == 50
    assert all(len(value) == 16 for value in ids)


def test_cancel_reason_is_not_overwritten_by_a_later_cancel():
    token = CancellationToken(5.0)

    token.cancel("superseded")
    token.cancel("client")

    assert token.reason == "superseded"
