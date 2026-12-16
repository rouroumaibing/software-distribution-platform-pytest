"""API-layer acceptance tests for the 1:N runner identity model.

Scenario truth: docs/plans/RUNNER-IDENTITY-1N-2026-12-16.md（决策真源）；
enroll 语义 = enroll-only 设计 §1（TTL 窗口内同 target 可重复消费，每次消费
按 cluster-id upsert 一条 runner_instances；显式 revoke 只关注册）。

One group enroll token, consumed twice by two runner replicas (each with its
own locally persisted cluster-id), yields two independent runner_instances
rows — the hub gateway holds both WS connections concurrently (1:N), each
instance advancing its own lastHeartbeatAt. The tests observe that contract
through the console 同款 API:

- ``GET /targets/:id/runner-instances`` lists per-instance rows with distinct
  128-bit cluster-ids (GitLab system_id 同型) and live heartbeats;
- a fresh ``POST /targets/:id/enroll-token`` (new group token) and an explicit
  ``POST /targets/:id/enroll-token/revoke`` both succeed without disturbing
  already-registered instances — revoke 只关注册，不影响已注册实例;
- dual-WS coexistence: across a poll window the instance set is stable (no
  growth/shrink) and every instance's heartbeat strictly advances — per-instance
  credential rotation (if enabled) must appear only as "connection never
  drops"; grace-window semantics themselves are hub Go unit-test territory
  (internal/target/service/credential_test.go), not an API observable.

SKIP semantics: no target with registered runner instances → the 1:N surface
cannot be exercised (environment premise: runner deployed with the 1:N image,
multi-replica form).
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api]

POLL_INTERVAL = 17.0  # runner 心跳 ticker = 15s（pkg/connector/client.go）；窗口必须盖过它
HEARTBEAT_POLL_ROUNDS = 2
CLUSTER_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


# ------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def runner_target(hub_client: HubClient) -> Iterator[dict]:
    """一个已注册 runner 实例的 target（1:N 前提）；找不到 → SKIP。

    首选 status=online 的 target（实例在册且 WS 在线）；列表里没有任何
    带 runner-instances 的 target 属环境段缺失，不造假数据。
    """
    page = hub_client.get("/targets", params={"page": 1, "pageSize": 100})
    items = page.get("items") or []
    for target in items:
        tid = target.get("id")
        if not tid:
            continue
        instances = hub_client.get(f"/targets/{tid}/runner-instances")
        rows = (instances or {}).get("instances") or []
        if rows:
            yield {"id": tid, "name": target.get("name", "")}
            return
    pytest.skip(
        "no target with registered runner instances (GET /targets/*/runner-instances "
        "empty): deploy the 1:N runner form first"
    )


def _instances(hub_client: HubClient, target_id: str) -> list[dict]:
    payload = hub_client.get(f"/targets/{target_id}/runner-instances")
    return (payload or {}).get("instances") or []


# ------------------------------------------------------------ multi-consume


def test_multi_consume_yields_distinct_instances(
    hub_client: HubClient, runner_target: dict
) -> None:
    """同一 enroll token 被多个 runner 副本消费 → 每副本一条独立实例行。

    断言的是 1:N 的核心数据面：实例数 ≥ 2（多副本部署消费同一组级 token），
    cluster-id 两两不同且为 32 位 hex（GitLab system_id 同型，由 runner 启动
    派生 + 本地持久化），每条实例都有 lastHeartbeatAt（WS 在线心跳）。
    """
    rows = _instances(hub_client, runner_target["id"])
    assert len(rows) >= 2, (
        f"expected ≥2 runner instances (multi-consume of one group token), "
        f"got {len(rows)}: {rows}"
    )
    cluster_ids = [row["clusterId"] for row in rows]
    assert len(set(cluster_ids)) == len(cluster_ids), (
        f"cluster-ids must be distinct per instance, got: {cluster_ids}"
    )
    for cid in cluster_ids:
        assert CLUSTER_ID_PATTERN.match(cid), (
            f"cluster-id must be 128-bit lowercase hex (system_id 同型), got: {cid}"
        )
    for row in rows:
        assert row.get("lastHeartbeatAt"), f"instance {row.get('id')} has no heartbeat"


def test_instance_rows_target_scoped(
    hub_client: HubClient, runner_target: dict
) -> None:
    """实例行全部归属目标 target：targetId 一致（1:N 的归属面）。"""
    rows = _instances(hub_client, runner_target["id"])
    assert rows, "precondition lost: instances disappeared"
    for row in rows:
        assert row["targetId"] == runner_target["id"], (
            f"instance {row['id']} scoped to {row['targetId']}, "
            f"expected {runner_target['id']}"
        )
        assert row.get("id"), "instance row missing id"


# ------------------------------------------------------------ dual-WS coexistence


def test_dual_instances_advance_heartbeats_independently(
    hub_client: HubClient, runner_target: dict
) -> None:
    """双副本 WS 并存：轮询窗口内实例集稳定、每实例心跳独立前进。

    心跳前进 = 该实例的 WS 连接活着（heartbeat 帧按实例入列）；实例集
    不增长（enroll token 未被再次消费）也不收缩（无实例被踢出）。
    per-instance 轮换若启用，其唯一可见形态就是"连接不断"。
    """
    first = {row["id"]: row["lastHeartbeatAt"] for row in _instances(hub_client, runner_target["id"])}
    assert len(first) >= 2, "precondition lost: fewer than 2 instances"

    for round_no in range(HEARTBEAT_POLL_ROUNDS):
        time.sleep(POLL_INTERVAL)
        rows = _instances(hub_client, runner_target["id"])
        current = {row["id"]: row["lastHeartbeatAt"] for row in rows}
        assert set(current) == set(first), (
            f"instance set changed during poll round {round_no}: "
            f"was {sorted(first)}, now {sorted(current)} — no instance may "
            f"appear or vanish while both WS connections coexist"
        )
        for iid, beat in current.items():
            assert beat != first[iid], (
                f"instance {iid} heartbeat frozen across round {round_no} "
                f"({first[iid]} == {beat}) — its WS connection is not alive"
            )


# ------------------------------------------------------------ token lifecycle


def test_enroll_token_lifecycle_does_not_disturb_instances(
    hub_client: HubClient, runner_target: dict
) -> None:
    """发新组级 token 与显式 revoke 都只动 token，不动已注册实例。

    revoke 语义（拍板 3）：TTL 窗口内已消费的实例照常运行；revoke 后新
    enroll 消费被拒（该断言属于 hub Go 集成测试面——runner 侧消费不可从
    API 层伪造，这里只锁定 revoke 的 API 契约与实例面无扰动）。
    """
    before = {row["id"]: row["lastHeartbeatAt"] for row in _instances(hub_client, runner_target["id"])}

    resp = hub_client.request("POST", f"/targets/{runner_target['id']}/enroll-token")
    assert resp.status_code == 200, (
        f"POST /targets/:id/enroll-token → HTTP {resp.status_code}: {resp.text[:200]}"
    )

    resp = hub_client.request("POST", f"/targets/{runner_target['id']}/enroll-token/revoke")
    assert resp.status_code == 200, (
        f"POST /targets/:id/enroll-token/revoke → HTTP {resp.status_code}: "
        f"{resp.text[:200]}"
    )
    body = HubClient.data(resp)
    assert (body or {}).get("revoked") is True, f"revoke payload missing revoked=true: {body}"

    after_rows = _instances(hub_client, runner_target["id"])
    after = {row["id"]: row["lastHeartbeatAt"] for row in after_rows}
    assert set(after) == set(before), (
        f"instance set disturbed by token lifecycle: was {sorted(before)}, "
        f"now {sorted(after)} — revoke 只关注册"
    )
    assert len(after) >= 2, "instances dropped below the deployed replica count"
