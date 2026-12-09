"""Control-plane action retry for multi-replica hubs.

Hub runs behind one Service with N replicas; the runner WebSocket lives on
exactly one of them. A control action (rerun / rollback / pause / promote)
POSTed to a replica that does not hold the connection answers 5xx
ERR.09503003 with an explicit "retry shortly" promise. These helpers turn
that promise into验收 semantics: retry the action until a non-owning replica
stops winning the LB round-robin.

All wrapped actions are goal-state convergent (rollback=weight→0, rerun=
reset+reschedule), so a redelivery after a lost connection is safe — and the
error path returns before the payload ever reaches a runner.
"""

from __future__ import annotations

import time
from typing import Any

# gateway.ErrNoRunner surfaced as "Runner connection not held by this replica"
RETRYABLE_CODE = "ERR.09503003"


def control_action_with_retry(
    hub: Any,
    method: str,
    path: str,
    *,
    attempts: int = 12,
    interval: float = 2.0,
    **kwargs: Any,
) -> Any:
    """POST/PUT a control action, retrying only the replica-affinity 5xx.

    Returns the last response; non-5xx and non-affinity errors surface
    immediately (assertions stay honest about real product failures).
    """
    last: Any = None
    for _ in range(attempts):
        last = hub.request(method, path, **kwargs)
        if last.status_code < 500 or RETRYABLE_CODE not in (last.text or ""):
            return last
        time.sleep(interval)
    return last
