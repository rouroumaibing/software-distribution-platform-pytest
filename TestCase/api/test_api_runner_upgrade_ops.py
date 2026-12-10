"""API-layer acceptance tests for the runner upgrade op lifecycle (O-1).

Covers the upgrade dispatch chain end to end on a live environment
(docs: docs/design/api/test_api_runner_upgrade_ops.md; scenario truth:
install-upgrade-executor-design §2.2):

- the approval gate: ``POST /targets/:id/upgrade`` lands the op in
  ``pending_approval`` — never directly dispatchable (B4);
- reject closes with the reason stamped onto the ledger row and the terminal
  state is immutable (a later approve is a 409);
- with ``runner.selfUpgrade.enabled=false`` (the default deployment form) an
  approved op is claimed, reported running, then fails fast with the runner's
  explicit "self-upgrade disabled" message — the initiator must learn
  immediately that the target cannot self-replace, not after a 15-minute
  reconciliation sweep;
- endpoint guards: unknown target → 404 before any row is written; terminal
  ops reject further transitions → 409;
- (gated) a real self-upgrade: the runner patches its own Deployment image,
  the new pod reconnects, and the hub reconciles ``succeeded`` from the
  identity frame's ``agent_version`` matching the op detail. Gated on the
  environment actually enabling self-upgrade with a matrix version ahead of
  the deployed one — otherwise SKIP with the observed facts in the message.

SKIP semantics: no online target → the dispatch surface cannot be exercised
(environment premise). The gated real-upgrade test skips on the environment's
self-declared state (pod env / version matrix), never fakes a pass.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from testkit.ssh.executor import SSHExecutor
from testkit.utils.wait import WaitHelper

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

NS = "sdp-workflow"
KUBECTL_TIMEOUT = 60
# approve → runner claim poll → disabled fast-fail: the claim poll interval is
# seconds; two minutes is generous for the disabled form.
APPROVE_POLL_TIMEOUT = 120.0
# real upgrade: patch → rollout → new pod reconnect → identity-frame reconcile.
# The hub's 15-min sweep is a fallback semantics, not the test's wait target.
UPGRADE_POLL_TIMEOUT = 300.0
POLL_INTERVAL = 5.0

TERMINAL_STATUSES = ("succeeded", "failed")
DISABLED_MSG_FRAGMENT = "self-upgrade disabled"
UPGRADED_MSG_PREFIX = "upgraded to"


# ------------------------------------------------------------ helpers


def _create_upgrade_op(client: HubClient, target_id: str) -> dict:
    """POST /targets/:id/upgrade → 202 Envelope(op). The endpoint answers 202
    (accepted for dispatch), not 200/201 — ``client.create`` rejects 202, so
    the raw request path is the contract here."""
    resp = client.request("POST", f"/targets/{target_id}/upgrade")
    assert resp.status_code == 202, (
        f"POST /targets/{target_id}/upgrade → HTTP {resp.status_code}: {resp.text[:200]}"
    )
    op = client.data(resp)
    assert op.get("id"), f"upgrade op create returned no data.id: {op}"
    return op


def _op(client: HubClient, op_id: str) -> dict:
    return client.get(f"/agent-ops/{op_id}")


def _approve(client: HubClient, op_id: str):
    return client.request("POST", f"/agent-ops/{op_id}/approve", json={})


def _reject(client: HubClient, op_id: str, reason: str):
    return client.request("POST", f"/agent-ops/{op_id}/reject", json={"reason": reason})


def _poll_terminal(client: HubClient, op_id: str, timeout: float) -> tuple[dict, list[str]]:
    """Poll until the op reaches a terminal status; return (op, observed path).

    The observed path is evidence only — the claim poll can step past
    dispatched/running between two polls, so intermediate statuses are never
    hard-asserted.
    """
    seen: list[str] = []

    def _terminal() -> bool:
        status = _op(client, op_id).get("status")
        seen.append(status or "")
        return status in TERMINAL_STATUSES

    WaitHelper(timeout=timeout, interval=POLL_INTERVAL).until_true(_terminal)
    return _op(client, op_id), seen


def _runner_upgrade_env(executor: SSHExecutor) -> str | None:
    """The runner pod's SDP_UPGRADE_DISABLED live value (pod env is the
    deployment's self-declared form). Empty/absent → self-upgrade enabled."""
    r = executor.execute(
        "kubectl exec -n " + NS + " "
        "$(kubectl get pods -n " + NS + " -l app=runner "
        "-o jsonpath='{.items[0].metadata.name}') -- printenv SDP_UPGRADE_DISABLED",
        timeout=KUBECTL_TIMEOUT,
    )
    return r.stdout.strip() or None


def _matrix_runner_version(executor: SSHExecutor) -> str:
    r = executor.execute(
        "kubectl get configmap package-versions -n " + NS + " "
        "-o jsonpath='{.data.runner}'",
        timeout=KUBECTL_TIMEOUT,
    )
    return r.stdout.strip()


def _hub_matrix_env(executor: SSHExecutor) -> str:
    r = executor.execute(
        "kubectl exec -n " + NS + " "
        "$(kubectl get pods -n " + NS + " -l app=hub "
        "-o jsonpath='{.items[0].metadata.name}') -- printenv PACKAGE_VERSION_RUNNER",
        timeout=KUBECTL_TIMEOUT,
    )
    return r.stdout.strip()


# ------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def online_target_id(hub_client: HubClient) -> Iterator[str]:
    page = hub_client.get("/targets", params={"page": 1, "pageSize": 100})
    items = page.get("items") or []
    online = [t for t in items if t.get("status") == "online"]
    if not online:
        pytest.skip("no online target (GET /targets): upgrade dispatch needs a live runner")
    yield online[0]["id"]


def _target_agent_version(hub_client: HubClient, target_id: str) -> str:
    detail = hub_client.get(f"/targets/{target_id}")
    return detail.get("agentVersion") or ""


# ------------------------------------------------------------ Tier A


def test_upgrade_op_enters_pending_approval_gate(
    hub_client: HubClient, online_target_id: str
) -> None:
    """下发即入审批闸：202 + pending_approval + detail 携带版本矩阵值。

    The 202-with-gate is the B4 contract: a self-upgrade is high-risk, so the
    op must never become dispatchable without a human decision — the create
    response itself is the evidence.
    """
    op = _create_upgrade_op(hub_client, online_target_id)
    assert op.get("opType") == "upgrade", f"opType={op.get('opType')!r}"
    assert op.get("status") == "pending_approval", (
        f"upgrade op must enter the approval gate, got status={op.get('status')!r}"
    )
    assert op.get("detail"), (
        "upgrade op carries no target version (hub PACKAGE_VERSION_RUNNER unset?)"
    )


def test_rejected_upgrade_closes_with_reason_and_immutable_terminal(
    hub_client: HubClient, online_target_id: str
) -> None:
    """reject 出闸：failed + reason 留痕；终态不可变（再 approve → 409）。"""
    reason = "pytest-reject-probe"
    op = _create_upgrade_op(hub_client, online_target_id)
    resp = _reject(hub_client, op["id"], reason)
    assert resp.status_code == 200, f"reject → HTTP {resp.status_code}: {resp.text[:200]}"

    row = _op(hub_client, op["id"])
    assert row.get("status") == "failed", f"rejected op status={row.get('status')!r}"
    assert reason in (row.get("message") or ""), (
        f"rejection reason not stamped on ledger row: message={row.get('message')!r}"
    )

    approve_after = _approve(hub_client, op["id"])
    assert approve_after.status_code == 409, (
        f"approve on a terminal op must 409 (terminal states are immutable), "
        f"got HTTP {approve_after.status_code}"
    )


def test_approved_upgrade_fails_fast_when_self_upgrade_disabled(
    hub_client: HubClient, online_target_id: str, deploy_ssh_executor: SSHExecutor
) -> None:
    """approve → 领取 → running → disabled 显式 failed（默认部署形态全链）。

    Expected message comes from the runner code constant
    (``executeUpgrade`` first branch), not from observed behavior — the
    initiator must learn the target cannot self-replace immediately.
    """
    env = _runner_upgrade_env(deploy_ssh_executor)
    if env != "true":
        pytest.skip(
            f"runner self-upgrade is enabled (SDP_UPGRADE_DISABLED={env!r}); "
            "this test covers the disabled deployment form"
        )

    op = _create_upgrade_op(hub_client, online_target_id)
    resp = _approve(hub_client, op["id"])
    assert resp.status_code == 200, f"approve → HTTP {resp.status_code}: {resp.text[:200]}"

    final, _path = _poll_terminal(hub_client, op["id"], APPROVE_POLL_TIMEOUT)
    assert final.get("status") == "failed", (
        f"disabled-form upgrade must fail fast, got {final.get('status')!r}: "
        f"message={final.get('message')!r}"
    )
    assert DISABLED_MSG_FRAGMENT in (final.get("message") or ""), (
        f"expected '{DISABLED_MSG_FRAGMENT}' in message, got {final.get('message')!r}"
    )


def test_upgrade_endpoint_rejects_unknown_target_and_nonpending_ops(
    hub_client: HubClient, online_target_id: str
) -> None:
    """负例：unknown target 404（先于建行拒绝）；终态 op 再 reject → 409。"""
    resp = hub_client.request("POST", f"/targets/{uuid.uuid4()}/upgrade")
    assert resp.status_code == 404, (
        f"unknown target must 404 before any row is written, got HTTP {resp.status_code}"
    )

    op = _create_upgrade_op(hub_client, online_target_id)
    assert _reject(hub_client, op["id"], "pytest-negative-probe").status_code == 200
    again = _reject(hub_client, op["id"], "pytest-negative-probe-2")
    assert again.status_code == 409, (
        f"reject on a terminal op must 409, got HTTP {again.status_code}"
    )


# ------------------------------------------------------------ Tier B（门控）


def test_real_upgrade_reconciles_succeeded_via_agent_version(
    hub_client: HubClient, online_target_id: str, deploy_ssh_executor: SSHExecutor
) -> None:
    """真实升级全链：approve → patch → rollout → 重连 → agent_version 对账 succeeded。

    Gate = the environment's self-declared state, three facts read over ssh:
    pod env not disabled / matrix version ahead of the deployed one / hub env
    refreshed to the matrix value. Any premise missing → SKIP with the facts;
    a mismatched matrix (stale bare-SemVer key) is a deployment-chain gap, not
    a pass.
    """
    if _runner_upgrade_env(deploy_ssh_executor) == "true":
        pytest.skip("runner self-upgrade disabled (chart runner.selfUpgrade.enabled=false)")

    matrix = _matrix_runner_version(deploy_ssh_executor)
    current = _target_agent_version(hub_client, online_target_id)
    if not matrix or matrix == current:
        pytest.skip(
            f"version matrix has no upgrade target: matrix={matrix!r} "
            f"current agent_version={current!r}"
        )
    hub_env = _hub_matrix_env(deploy_ssh_executor)
    if hub_env != matrix:
        pytest.skip(
            f"hub PACKAGE_VERSION_RUNNER stale (restart pending): env={hub_env!r} "
            f"matrix={matrix!r}"
        )

    op = _create_upgrade_op(hub_client, online_target_id)
    assert op.get("detail") == matrix, (
        f"op detail {op.get('detail')!r} must equal the matrix version {matrix!r}"
    )
    resp = _approve(hub_client, op["id"])
    assert resp.status_code == 200, f"approve → HTTP {resp.status_code}: {resp.text[:200]}"

    final, path = _poll_terminal(hub_client, op["id"], UPGRADE_POLL_TIMEOUT)
    assert final.get("status") == "succeeded", (
        f"real upgrade did not reconcile to succeeded: status={final.get('status')!r} "
        f"message={final.get('message')!r} observed_path={path}"
    )
    assert UPGRADED_MSG_PREFIX in (final.get("message") or ""), (
        f"expected '{UPGRADED_MSG_PREFIX}' in message, got {final.get('message')!r}"
    )
    after = _target_agent_version(hub_client, online_target_id)
    assert after == matrix, (
        f"reconciled agent_version {after!r} != target version {matrix!r} "
        "(identity-frame evidence missing)"
    )
