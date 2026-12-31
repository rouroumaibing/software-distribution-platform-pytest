"""Run cancel & single-task rerun contract: translated from env/test/e2e-cancel-rerun.sh.

Scenario truth source: ``env/test/e2e-cancel-rerun.sh`` (11 PASS items, cloud
live trace). Same fixture-tree pattern as ``test_api_page_contract_smoke.py``:
module-scoped org -> service group -> service -> component -> environment
(kubeconfig access bound to the local cluster credential so the run
dispatches to the local exec),
plus two build pipelines -- one long-running (``sleep 600``) for the cancel
segment, one failing (``sleep 4; exit 1``) for the rerun segment.

Contracts asserted (per shell scenario, values from its live trace):
- POST /runs/{id}/cancel -> 200 while Running; phase reaches Cancelled
- cancel on a terminal run -> 409
- after cancel, task phase no longer reports Running
- POST /runs/{id}/tasks/{name}/rerun -> 200 on Failed run; a new attempt
  appears (phase leaves Failed or task completionTime cleared/changed)
- rerun with unknown task name -> rejected (non-200)

503 tolerance (2026-12-09 live finding): hub multi-replica holds the runner
WebSocket in a per-pod registry (gateway.HasLocalConn); a control command
landing on a connection-less replica maps ErrNoRunner to coded 503
(ErrRunnerOffline). The command IS deliverable when routed to the
connection-owning replica, so these cases retry 503 with backoff and assert
eventual delivery -- documenting the known-open WS-affinity gap without
downgrading the cancel/rerun contract itself.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from testkit.utils.wait import WaitHelper

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

RUN_RUNNING_TIMEOUT = 90.0  # sleep task: dispatch only, no pod completion needed
RUN_FAILED_TIMEOUT = 150.0  # sleep 4 + exit 1: dispatch + pod execution
CANCELLED_TIMEOUT = 90.0
RERUN_ATTEMPT_TIMEOUT = 90.0
POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


def _run_tasks(hub_client: HubClient, run_id: str) -> list[dict[str, Any]]:
    """GET /runs/{id}/tasks 的 data 直接是数组（契约快照 2026-12-09，非分页）。"""
    tasks = hub_client.get(f"/runs/{run_id}/tasks")
    return tasks if isinstance(tasks, list) else (tasks.get("items") or [])


# ------------------------------------------------------------ 资源树 fixture 链


@pytest.fixture(scope="module")
def cancel_org(hub_client: HubClient) -> Iterator[dict[str, Any]]:
    org = hub_client.create(
        "/orgs",
        {
            "name": f"取消重跑{int(time.time())}",
            "slug": _unique("e2e-cancel"),
        },
    )
    assert org.get("id"), "org create returned no data.id"
    try:
        yield org
    finally:
        try:
            hub_client.delete(f"/orgs/{org['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] org delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def cancel_group(hub_client: HubClient, cancel_org: dict) -> Iterator[dict[str, Any]]:
    grp = hub_client.create(
        "/service-groups",
        {"name": "取消重跑契约服务群", "orgId": cancel_org["id"]},
    )
    assert grp.get("id"), "service-group create returned no data.id"
    try:
        yield grp
    finally:
        try:
            hub_client.delete(f"/service-groups/{grp['id']}")
        except RuntimeError as exc:  # 下仍有服务时 409（环境性，非断言）
            print(f"[cleanup] service-group delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def cancel_service(hub_client: HubClient, cancel_group: dict) -> Iterator[dict]:
    svc = hub_client.create(
        "/services",
        {
            "serviceGroupId": cancel_group["id"],
            "key": "e2e-cancel-svc",
            "name": "取消重跑契约服务",
        },
    )
    assert svc.get("id"), "service create returned no data.id"
    try:
        yield svc
    finally:
        try:
            hub_client.delete(f"/services/{svc['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] service delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def cancel_component(hub_client: HubClient, cancel_service: dict) -> Iterator[dict]:
    comp = hub_client.create(
        "/components",
        {
            "serviceId": cancel_service["id"],
            "key": "e2e-cancel-comp",
            "name": "取消重跑契约组件",
            "repoUrl": "https://example.com/e2e-cancel.git",
            "defaultBranch": "main",
        },
    )
    assert comp.get("id"), "component create returned no data.id"
    try:
        yield comp
    finally:
        try:
            hub_client.delete(f"/components/{comp['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] component delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def cancel_environment(
    hub_client: HubClient, cancel_component: dict, e2e_kube_cred_id: str
) -> Iterator[dict]:
    env = hub_client.create(
        "/environments",
        {
            "componentId": cancel_component["id"],
            "key": "e2e-cancel-env",
            "name": "取消重跑契约环境",
            "type": "test",
            "access": "kubeconfig",
            "accessConfig": {"kubeSource": "ref", "kubeCredRef": e2e_kube_cred_id},
            "namespace": _unique("e2e-cancel"),
        },
    )
    assert env.get("id"), "environment create returned no data.id"
    try:
        yield env
    finally:
        try:
            hub_client.delete(f"/environments/{env['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] environment delete tolerated failure: {exc}")


def _make_pipeline(
    hub_client: HubClient,
    component_id: str,
    name: str,
    task_name: str,
    command: list[str],
    args: list[str],
) -> dict[str, Any]:
    """shell mk_pipeline 同构：pipeline(kind=build) + stage + task；返回 id 集合。"""
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": component_id,
            "name": name,
            "kind": "build",
        },
    )
    assert pipe.get("id"), "pipeline create returned no data.id"
    stage = hub_client.create(
        f"/pipelines/{pipe['id']}/stages",
        {
            "name": "s1",
            "sequence": 1,
        },
    )
    assert stage.get("id"), "stage create returned no data.id"
    task = hub_client.create(
        f"/stages/{stage['id']}/tasks",
        {
            "name": task_name,
            "type": "Build",
            "image": "busybox",
            "command": command,
            "args": args,
            "displayOrder": 1,
        },
    )
    assert task.get("id"), "task create returned no data.id"
    return {
        "pipeline": pipe,
        "stage_id": stage["id"],
        "task": task,
        "task_name": task_name,
    }


@pytest.fixture(scope="module")
def cancel_pipeline(hub_client: HubClient, cancel_component: dict) -> Iterator[dict]:
    """长任务流水线（sleep 600）：给取消留出 Running 窗口。"""
    built = _make_pipeline(
        hub_client,
        cancel_component["id"],
        f"cancel-{int(time.time())}",
        "long",
        ["sleep"],
        ["600"],
    )
    try:
        yield built
    finally:
        for path in (
            f"/tasks/{built['task']['id']}",
            f"/stages/{built['stage_id']}",
            f"/pipelines/{built['pipeline']['id']}",
        ):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def rerun_pipeline(hub_client: HubClient, cancel_component: dict) -> Iterator[dict]:
    """必败任务流水线（sleep 4 后 exit 1）：给重跑提供 Failed 态。"""
    built = _make_pipeline(
        hub_client,
        cancel_component["id"],
        f"rerun-{int(time.time())}",
        "flaky",
        ["sh", "-c"],
        ["sleep 4; exit 1"],
    )
    try:
        yield built
    finally:
        for path in (
            f"/tasks/{built['task']['id']}",
            f"/stages/{built['stage_id']}",
            f"/pipelines/{built['pipeline']['id']}",
        ):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")


def _trigger_run(hub_client: HubClient, pipeline_id: str, environment_id: str) -> str:
    """触发 run；契约：须带 environmentId，data 是数组取 [0].id。"""
    page = hub_client.create(
        f"/pipelines/{pipeline_id}/runs", {"environmentId": environment_id}
    )
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "trigger returned empty run list (contract: data is array)"
    run_id = runs[0].get("id")
    assert run_id, f"run list item missing id: {runs[0]}"
    return run_id


def _phase(hub_client: HubClient, run_id: str) -> str:
    return hub_client.get(f"/runs/{run_id}").get("phase", "")


OFFLINE_RETRIES = 8  # 503 重试上限：轮询路由下命中持有 WS 的副本窗口


def _dispatch_control_command(
    hub_client: HubClient, method: str, path: str
) -> tuple[int, str]:
    """发控制命令，多副本路由态按退避重试至命中。

    503 = ErrRunnerOffline（runner 真离线）；500 ERR.09503003 = 连接在
    别的 hub 副本。两者都承诺 "retry shortly"，重试直至命中持有副本。
    返回 (最终 status_code, body)；重试耗尽时原样返回，由用例判失败。
    """
    last_code, last_body = 0, ""
    for i in range(OFFLINE_RETRIES):
        resp = hub_client.request(method, path)
        retryable = resp.status_code == 503 or (
            resp.status_code == 500 and "ERR.09503003" in (resp.text or "")
        )
        if not retryable:
            return resp.status_code, resp.text
        last_code, last_body = resp.status_code, resp.text
        time.sleep(min(2.0 * (i + 1), 6.0))
    return last_code, last_body


# ------------------------------------------------------------ 取消段


def _wait_phase(
    hub_client: HubClient, run_id: str, want: tuple[str, ...], timeout: float
) -> str:
    WaitHelper(timeout=timeout, interval=POLL_INTERVAL).until_true(
        lambda: _phase(hub_client, run_id) in want
    )
    return _phase(hub_client, run_id)


def test_running_run_cancels_to_cancelled_and_rejects_second_cancel_with_409(
    hub_client: HubClient, cancel_pipeline: dict, cancel_environment: dict
) -> None:
    """Running 态 run 可取消到 Cancelled；终态重复取消被 409 拒绝。"""
    run_id = _trigger_run(
        hub_client, cancel_pipeline["pipeline"]["id"], cancel_environment["id"]
    )
    try:
        final = _wait_phase(hub_client, run_id, ("Running",), RUN_RUNNING_TIMEOUT)
        assert final == "Running", f"run never entered Running (phase={final})"

        # request 返回 raw response 且不抛 4xx（clients 契约），状态码直接断言；
        # 503（ErrRunnerOffline）为多副本路由态，重试至命中持有 WS 的副本
        code, body = _dispatch_control_command(
            hub_client, "POST", f"/runs/{run_id}/cancel"
        )
        assert code == 200, (
            f"POST /runs/:id/cancel -> {code} after {OFFLINE_RETRIES} attempts "
            f"(want 200; last body: {body[:200]})"
        )

        got = _wait_phase(hub_client, run_id, ("Cancelled",), CANCELLED_TIMEOUT)
        assert got == "Cancelled", f"run did not reach Cancelled (phase={got})"

        resp2 = hub_client.request("POST", f"/runs/{run_id}/cancel")
        assert resp2.status_code == 409, (
            f"cancel on terminal run -> {resp2.status_code} (want 409)"
        )
    finally:
        # 非 Cancelled/Succeeded 时兜底取消，避免 sleep 600 卡住父资源删除
        if _phase(hub_client, run_id) not in TERMINAL_PHASES:
            try:
                hub_client.request("POST", f"/runs/{run_id}/cancel")
            except Exception as exc:  # noqa: BLE001 - 兜底清理失败不掩盖主断言
                print(f"[cleanup] cancel fallback tolerated failure: {exc}")


def test_cancelled_run_tasks_no_longer_report_running_phase(
    hub_client: HubClient, cancel_pipeline: dict, cancel_environment: dict
) -> None:
    """取消后在途 TaskRun 被清理：run tasks 的 phase 不再是 Running。"""
    run_id = _trigger_run(
        hub_client, cancel_pipeline["pipeline"]["id"], cancel_environment["id"]
    )
    try:
        _wait_phase(hub_client, run_id, ("Running",), RUN_RUNNING_TIMEOUT)
        # 多副本路由态（503 ErrRunnerOffline / 500 ERR.09503003）统一重试
        code, body = _dispatch_control_command(
            hub_client, "POST", f"/runs/{run_id}/cancel"
        )
        assert code == 200, (
            f"POST /runs/:id/cancel -> {code} (want 200; last body: {body[:200]})"
        )
        _wait_phase(hub_client, run_id, ("Cancelled",), CANCELLED_TIMEOUT)
        tasks = _run_tasks(hub_client, run_id)
        assert tasks, "run tasks list empty after cancel (expect >=1 entry)"
        phases = [t.get("phase", "") for t in tasks]
        assert all(p != "Running" for p in phases), (
            f"in-flight task still Running after cancel: phases={phases}"
        )
    finally:
        if _phase(hub_client, run_id) not in TERMINAL_PHASES:
            try:
                hub_client.request("POST", f"/runs/{run_id}/cancel")
            except Exception as exc:  # noqa: BLE001
                print(f"[cleanup] cancel fallback tolerated failure: {exc}")


# ------------------------------------------------------------ 重跑段


def test_failed_run_task_rerun_starts_new_attempt(
    hub_client: HubClient, rerun_pipeline: dict, cancel_environment: dict
) -> None:
    """Failed run 的单任务重跑：200 且出现新一次尝试（完成时间被清空/相位离开 Failed）。"""
    run_id = _trigger_run(
        hub_client, rerun_pipeline["pipeline"]["id"], cancel_environment["id"]
    )
    got = _wait_phase(hub_client, run_id, ("Failed",), RUN_FAILED_TIMEOUT)
    assert got == "Failed", f"run never reached Failed (phase={got})"

    before = _run_tasks(hub_client, run_id)[0].get("completionTime", "")

    code, body = _dispatch_control_command(
        hub_client,
        "POST",
        f"/runs/{run_id}/tasks/{rerun_pipeline['task_name']}/rerun",
    )
    assert code == 200, (
        f"POST /runs/:id/tasks/:name/rerun -> {code} after {OFFLINE_RETRIES} "
        f"attempts (want 200; last body: {body[:200]})"
    )

    def _new_attempt() -> bool:
        phase = _phase(hub_client, run_id)
        after = (
            _run_tasks(hub_client, run_id)[0].get("completionTime", "")
            if _run_tasks(hub_client, run_id)
            else ""
        )
        return phase != "Failed" or after != before

    WaitHelper(timeout=RERUN_ATTEMPT_TIMEOUT, interval=POLL_INTERVAL).until_true(
        _new_attempt
    )
    final_phase = _phase(hub_client, run_id)
    after = _run_tasks(hub_client, run_id)[0].get("completionTime", "")
    assert final_phase != "Failed" or after != before, (
        f"no new attempt observed after rerun (phase={final_phase}, "
        f"completionTime {before!r} -> {after!r})"
    )

    # 代际归档：rerun 端点把旧代快照写入 task_run_attempts，历史端点可读。
    # 当前代仍在 /tasks 行里，不进历史 —— 两列表分离（#30）。
    def _archived() -> bool:
        body = hub_client.get(
            f"/runs/{run_id}/tasks/{rerun_pipeline['task_name']}/attempts"
        )
        attempts = body.get("attempts") if isinstance(body, dict) else None
        return isinstance(attempts, list) and len(attempts) >= 1

    WaitHelper(timeout=RERUN_ATTEMPT_TIMEOUT, interval=POLL_INTERVAL).until_true(
        _archived
    )


def test_rerun_unknown_task_name_is_rejected(
    hub_client: HubClient, rerun_pipeline: dict
) -> None:
    """未知任务名重跑被拒（非 200）——幽灵路径不应被静默接受。"""
    resp = hub_client.request(
        "POST", "/runs/00000000-0000-0000-0000-000000000000/tasks/ghost/rerun"
    )
    assert resp.status_code != 200, (
        f"rerun on unknown task unexpectedly succeeded ({resp.status_code})"
    )


def test_task_attempts_empty_before_any_rerun(
    hub_client: HubClient, rerun_pipeline: dict, cancel_environment: dict
) -> None:
    """未重跑的任务历史为空（当前态/历史分离：当前仍在 /tasks，不在 attempts）。"""
    run_id = _trigger_run(
        hub_client, rerun_pipeline["pipeline"]["id"], cancel_environment["id"]
    )
    body = hub_client.get(
        f"/runs/{run_id}/tasks/{rerun_pipeline['task_name']}/attempts"
    )
    assert isinstance(body, dict) and isinstance(body.get("attempts"), list), (
        f"attempts contract: expected {{attempts:[...]}} (got {body!r})"
    )
    assert body["attempts"] == [], (
        f"fresh run should have no archived generations (got {body['attempts']!r})"
    )


def test_rerun_revived_run_rejects_second_rerun_with_409(
    hub_client: HubClient, rerun_pipeline: dict, cancel_environment: dict
) -> None:
    """rerun 把 Failed/Succeeded CAS 成 Running；并发/第二次 rerun 撞 CAS → 409。"""
    run_id = _trigger_run(
        hub_client, rerun_pipeline["pipeline"]["id"], cancel_environment["id"]
    )
    got = _wait_phase(hub_client, run_id, ("Failed",), RUN_FAILED_TIMEOUT)
    assert got == "Failed", f"run never reached Failed (phase={got})"

    path = f"/runs/{run_id}/tasks/{rerun_pipeline['task_name']}/rerun"
    code, _ = _dispatch_control_command(hub_client, "POST", path)
    assert code == 200, f"first rerun should be accepted (got {code})"

    # run 已翻 Running，第二次 rerun 的 CAS(Failed/Succeeded→Running) 必失败。
    # runner 侧可能很快又把 run 打回 Failed（必败 fixture），因此用紧邻窗口内的
    # 立即第二次调用；若恰好被 runner 抢先落终态，则跳过（那是合法的新代失败，
    # 不是 CAS 语义的被测路径）。
    phase_after_first = _phase(hub_client, run_id)
    if phase_after_first == "Running":
        second = hub_client.request("POST", path)
        assert second.status_code == 409, (
            f"second rerun on revived Running run should be 409 "
            f"(got {second.status_code}; phase={phase_after_first})"
        )
    else:
        pytest.skip(
            f"runner already moved run to {phase_after_first} before second rerun; "
            "CAS-conflict window closed (not a contract failure)"
        )
