"""Tapis job status/condition -> Galaxy runner action mapping.

Pure data + pure functions, no Galaxy import, so it is fully unit-testable.

Two separate concerns:

* :func:`classify_status` maps a Tapis lifecycle status onto what the Galaxy
  async monitor should do on a poll tick (keep queued / mark running / reap
  success / reap failure / keep watching a transient state).

* :func:`route_terminal` decides, for a *terminal* outcome, whether the runner
  should push the job through Galaxy's normal finish/``check_tool_output`` path
  (a tool that ran and exited non-zero -- its stdout/stderr and configured error
  detection must be preserved) or fail it as infrastructure, and whether the
  failure maps onto a Galaxy resubmission trigger (walltime / memory).
"""

from __future__ import annotations

from enum import Enum


class TapisJobStatus(str, Enum):
    PENDING = "PENDING"
    PROCESSING_INPUTS = "PROCESSING_INPUTS"
    STAGING_INPUTS = "STAGING_INPUTS"
    STAGING_JOB = "STAGING_JOB"
    SUBMITTING_JOB = "SUBMITTING_JOB"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    ARCHIVING = "ARCHIVING"
    FINISHED = "FINISHED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    PAUSED = "PAUSED"

    @classmethod
    def coerce(cls, value: str) -> TapisJobStatus:
        """Map an arbitrary Tapis status string to the enum, tolerating unknowns."""
        try:
            return cls(value)
        except ValueError:
            # Unknown/newly-added status: treat as a transient state so the
            # monitor keeps watching rather than mis-reaping. Logged by caller.
            return cls.BLOCKED


class MonitorAction(str, Enum):
    """What the async monitor should do with a watched job on a poll tick."""

    KEEP_QUEUED = "keep_queued"  # leave running=False, keep watching
    MARK_RUNNING = "mark_running"  # set running + change_state(RUNNING)
    KEEP_WATCHING = "keep_watching"  # transient (BLOCKED/PAUSED): no state change
    FINISH = "finish"  # terminal success-or-tool-error -> finish_job
    FAIL = "fail"  # terminal infrastructure failure -> fail_job


# Pre-execution / scheduler-queue states: Galaxy job stays "queued".
_QUEUED_LIKE = frozenset(
    {
        TapisJobStatus.PENDING,
        TapisJobStatus.PROCESSING_INPUTS,
        TapisJobStatus.STAGING_INPUTS,
        TapisJobStatus.STAGING_JOB,
        TapisJobStatus.SUBMITTING_JOB,
        TapisJobStatus.QUEUED,
    }
)

# The app is executing or its outputs are being archived: Galaxy job "running".
_RUNNING_LIKE = frozenset({TapisJobStatus.RUNNING, TapisJobStatus.ARCHIVING})

# Recoverable / suspended: keep watching, no Galaxy state change.
_TRANSIENT = frozenset({TapisJobStatus.BLOCKED, TapisJobStatus.PAUSED})

_TERMINAL = frozenset({TapisJobStatus.FINISHED, TapisJobStatus.CANCELLED, TapisJobStatus.FAILED})


def is_terminal(status: TapisJobStatus) -> bool:
    return status in _TERMINAL


def classify_status(status: TapisJobStatus) -> MonitorAction:
    """Map a Tapis status onto a monitor action.

    Note both FINISHED and FAILED/CANCELLED return FINISH here for the *default*
    path -- the runner still inspects the wrapper-written exit code and Galaxy's
    ``check_tool_output`` to decide OK vs ERROR. Only when the terminal
    *condition* is genuinely infrastructural (see :func:`route_terminal`) should
    the runner divert to ``fail_job``. ``check_watched_item`` combines the two:
    it calls ``route_terminal`` on a terminal status and uses FAIL/FINISH from
    there; ``classify_status`` alone is used for the non-terminal ticks.
    """
    if status in _RUNNING_LIKE:
        return MonitorAction.MARK_RUNNING
    if status in _QUEUED_LIKE:
        return MonitorAction.KEEP_QUEUED
    if status in _TRANSIENT:
        return MonitorAction.KEEP_WATCHING
    # terminal
    return MonitorAction.FINISH


class TapisCondition(str, Enum):
    """Terminal condition codes reported by Tapis (jobs.rst)."""

    NORMAL_COMPLETION = "NORMAL_COMPLETION"
    CANCELLED_BY_USER = "CANCELLED_BY_USER"
    SCHEDULER_TIMEOUT = "SCHEDULER_TIMEOUT"
    SCHEDULER_OUT_OF_MEMORY = "SCHEDULER_OUT_OF_MEMORY"
    JOB_LAUNCH_FAILURE = "JOB_LAUNCH_FAILURE"
    JOB_EXECUTION_MONITORING_TIMEOUT = "JOB_EXECUTION_MONITORING_TIMEOUT"
    JOB_REMOTE_OUTCOME_ERROR = "JOB_REMOTE_OUTCOME_ERROR"
    JOB_UNABLE_TO_STAGE_INPUTS = "JOB_UNABLE_TO_STAGE_INPUTS"
    JOB_TRANSFER_FAILED_OR_CANCELLED = "JOB_TRANSFER_FAILED_OR_CANCELLED"
    JOB_ARCHIVING_FAILED = "JOB_ARCHIVING_FAILED"

    @classmethod
    def coerce(cls, value: str | None) -> TapisCondition | None:
        if value is None:
            return None
        try:
            return cls(value)
        except ValueError:
            return None


class TerminalRoute(str, Enum):
    """How the runner should reap a terminal Tapis job."""

    # The wrapper ran; go through Galaxy's normal finish/check_tool_output so the
    # tool's stdout/stderr and configured stdio error detection are honored.
    FINISH_VIA_TOOL_CHECK = "finish_via_tool_check"
    # Infrastructure failure before/around the tool -> fail_job (stop_job=False,
    # the remote job is already terminal).
    INFRA_FAIL = "infra_fail"
    # User cancellation.
    CANCELLED = "cancelled"


# Conditions where Galaxy's resubmission handlers should be able to fire. The
# runner maps these onto the matching Galaxy runner_state so existing
# walltime/memory resubmit rules activate; everything else is a plain failure.
RESUBMIT_WALLTIME_CONDITIONS = frozenset(
    {TapisCondition.SCHEDULER_TIMEOUT, TapisCondition.JOB_EXECUTION_MONITORING_TIMEOUT}
)
RESUBMIT_MEMORY_CONDITIONS = frozenset({TapisCondition.SCHEDULER_OUT_OF_MEMORY})


def route_terminal(status: TapisJobStatus, condition: TapisCondition | None) -> TerminalRoute:
    """Decide how to reap a terminal job from its status + condition code.

    * FINISHED, or FAILED with ``JOB_REMOTE_OUTCOME_ERROR`` (the wrapper ran and
      returned non-zero) -> FINISH_VIA_TOOL_CHECK. Galaxy inspects the
      wrapper-written exit code + tool stdio; a non-zero tool exit is a *tool*
      error, not an infra error.
    * CANCELLED -> CANCELLED.
    * Any other FAILED condition -> INFRA_FAIL.
    """
    if status == TapisJobStatus.FINISHED:
        return TerminalRoute.FINISH_VIA_TOOL_CHECK
    if status == TapisJobStatus.CANCELLED:
        return TerminalRoute.CANCELLED
    # status == FAILED
    if condition == TapisCondition.JOB_REMOTE_OUTCOME_ERROR:
        return TerminalRoute.FINISH_VIA_TOOL_CHECK
    return TerminalRoute.INFRA_FAIL


def resubmit_kind(condition: TapisCondition | None) -> str | None:
    """Return a Galaxy runner_state hint for resubmission, or None.

    Returns one of ``"walltime_reached"``, ``"memory_limit_reached"`` (matching
    Galaxy's JobState.runner_states) or ``None``. Kept as strings here to avoid a
    Galaxy import; the runner maps them onto ``JobState.runner_states``.
    """
    if condition in RESUBMIT_WALLTIME_CONDITIONS:
        return "walltime_reached"
    if condition in RESUBMIT_MEMORY_CONDITIONS:
        return "memory_limit_reached"
    return None
