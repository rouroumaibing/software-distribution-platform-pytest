"""验证门禁：三档灰度 + 会话内拦截谓词 + 连续失败转人。

跨领域实证来源：
- Gerrit Verified / Code-Review 双 label：签名者与权限分离；
- GitHub required checks：判定绑最新 commit，推新提交作废；
- Kyverno audit→enforce：observe 必须写持久化且被消费的 PolicyReport；
- Step Functions Retry MaxAttempts + Catch：超限转 fallback；redrive 会重置计数，
  必须封等价口子；
- K8s CrashLoopBackOff：成功运行一段时间后才重置退避；podFailurePolicy 按退出码
  区分可重试与不可重试。

本模块只产出判定事实，不执行任何写操作；是否拦截由调用方决定。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MODE_OFF = "off"
MODE_OBSERVE = "observe"
MODE_ENFORCE = "enforce"
VALID_MODES = (MODE_OFF, MODE_OBSERVE, MODE_ENFORCE)

# 与三仓 redlines.yaml 的 max_consecutive_gate_failures: 3 对齐。
DEFAULT_MAX_FAILURES = 3
# 成功后需稳定运行的窗口，防止 history 失败永远清不掉（CrashLoopBackOff 语义）。
DEFAULT_RESET_WINDOW_MINUTES = 10


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class VerificationAct:
    """一次会话内的验证动作事实；由执行器按真实退出码写入，不靠自述。"""

    name: str
    exit_code: int
    at: datetime = field(default_factory=_now)
    # 区分可重试（瞬时网络）与不可重试（编译错误）：对齐 podFailurePolicy。
    retryable: bool = True


@dataclass
class InterceptionDecision:
    """拦截判定结果，供 observe 报告与 enforce 共用。"""

    would_block: bool
    reason: str
    mode: str
    missing_actions: list[str]


def predicate_session_actions(
    acts: list[VerificationAct], required: list[str]
) -> InterceptionDecision:
    """拦截谓词：只认会话内真实执行过（exit 0）的验证动作，不看任何文本戳。

    ``required`` 为空表示无强制动作；``mode`` 由 ``decide_gate`` 叠加。
    """
    done = {act.name for act in acts if act.exit_code == 0}
    missing = [name for name in required if name not in done]
    return InterceptionDecision(
        would_block=bool(missing),
        reason=("missing in-session verification actions" if missing else "all required acts observed"),
        mode=MODE_ENFORCE,
        missing_actions=missing,
    )


def decide_gate(
    decision: InterceptionDecision, mode: str
) -> InterceptionDecision:
    """叠加三档：off 不记录拦截、observe 记录但不拦、enforce 真拦。"""
    if mode not in VALID_MODES:
        raise ValueError(f"invalid gate mode: {mode}")
    if mode == MODE_OFF:
        return InterceptionDecision(False, "gate off", MODE_OFF, decision.missing_actions)
    if mode == MODE_OBSERVE:
        # 关键：would_block 保持 True 供报告记录，但调用方不应拦——用 would_block
        # 表达「本会被拦」，另加 blocked 语义由 enforce 分支兑现。
        return InterceptionDecision(
            decision.would_block,
            f"observe: {decision.reason}",
            MODE_OBSERVE,
            decision.missing_actions,
        )
    return InterceptionDecision(
        decision.would_block, decision.reason, MODE_ENFORCE, decision.missing_actions
    )


def should_block(decision: InterceptionDecision) -> bool:
    """唯一兑现拦截的入口：仅 enforce 档且谓词命中才拦。"""
    return decision.mode == MODE_ENFORCE and decision.would_block


@dataclass
class FailureState:
    """连续失败计数；绑定"会话身份"以防 redrive 重置。"""

    session_id: str
    consecutive_failures: int = 0
    last_success_at: datetime | None = None
    escalated: bool = False


def record_outcome(
    state: FailureState,
    act: VerificationAct,
    *,
    max_failures: int = DEFAULT_MAX_FAILURES,
    reset_window_minutes: int = DEFAULT_RESET_WINDOW_MINUTES,
) -> dict[str, Any]:
    """写入一次验证结果，返回转人判定事实。

    - exit 0：更新成功时间（但退避重置需满足稳定窗口）；
    - 非 0：retryable 且未达上限则计数 +1；不可重试直接转人；
    - 达上限：escalated=True，要求后续转人，禁止继续自动重试。
    """
    now = act.at
    if act.exit_code == 0:
        # 用"上一次成功"到现在的跨度判断稳定窗口，再登记本次成功时间。
        # 防 redrive 式瞬时成功规避：单次 exit 0 不足以清零。
        window = timedelta(minutes=reset_window_minutes)
        stable = bool(
            state.last_success_at and now - state.last_success_at >= window
        )
        if stable:
            state.consecutive_failures = 0
            state.escalated = False
        state.last_success_at = now
        return {
            "escalate": state.escalated,
            "count": state.consecutive_failures,
            "action": "success",
            "resetWindowMet": stable,
        }

    if not act.retryable:
        state.escalated = True
        return {"escalate": True, "count": state.consecutive_failures, "action": "non_retryable"}

    state.consecutive_failures += 1
    if state.consecutive_failures >= max_failures:
        state.escalated = True
    return {
        "escalate": state.escalated,
        "count": state.consecutive_failures,
        "action": "failure",
    }


def write_observe_report(decisions: list[InterceptionDecision], out_dir: Path) -> Path:
    """observe 档必须落盘且可被消费，否则是静默失败（Kyverno PolicyReport 教训）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "gate-observe-report.json"
    would_block = sum(1 for d in decisions if d.would_block)
    payload = {
        "mode": MODE_OBSERVE,
        "evaluated": len(decisions),
        "wouldBlock": would_block,
        "decisions": [
            {
                "wouldBlock": d.would_block,
                "reason": d.reason,
                "missingActions": d.missing_actions,
            }
            for d in decisions
        ],
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path
