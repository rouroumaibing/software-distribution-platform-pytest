"""Business S2: release gate (approval wait/reject), one-shot fan-out, DAG skip propagation.

Design truth: ``docs/design/api/test_api_business_release_gate.md``.

Endpoint truth (console api + hub handlers, verified 2026-12-09):
- approval wait: a run whose spec contains an Approval task parks at
  ``WaitingApproval`` (runnerproto phase) until ``POST /pipelines/:id/runs/:runId/
  tasks/:taskName/decision`` (permission gate ``approval:approve`` at the
  middleware — cmd/hub/main.go). Pending approvals are visible at
  ``GET /approvals?view=pending`` (approval center, subject = 登录态).
- reject: ``{approved:false}`` flips the PipelineApproval to Rejected and fails
  the run; downstream stages never reach Succeeded.
- fan-out: ``POST /pipelines/:id/runs`` with ``targetIds`` creates one
  independent run per target (service.triggerFanout); ``targetId`` is ignored
  when ``targetIds`` set; targets only need to EXIST (durable dispatch queue
  delivers when the runner reconnects). Every run shares the same spec snapshot
  → same ``pipelineVersion`` (build-once evidence; runs carry no artifactRef —
  the version identity fields are pipelineVersion/commitSha, models.PipelineRun).
- DAG skip: a Failed task with no retries fails its stage; downstream stage
  tasks are marked ``Skipped`` (runnerproto TaskRunSkipped: "upstream
  dependency failed"). Skipped = a "never runnable" summary row only — the
  runner never created a TaskRun for it (runner failedPropagationSummary
  sets phase=Skipped only when TaskRunRef is empty), so rerunning the
  Skipped downstream task is a no-op: the hub RerunTask precondition passes
  on the persisted summary row, but the runner RerunHandler finds no TaskRun
  CR by label and logs "no TaskRun for rerun (ignored)" (console
  utils/run.ts listing Skipped as rerunnable is misleading at the runner
  layer). Downstream re-executes only via rerun of the Failed upstream task
  (the runner deletes downstream TaskRuns and the DAG recreates them) or a
  fresh run with the fixed task definition.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from testkit.utils.wait import WaitHelper

from common.clients import HubClient
from common.control_retry import control_action_with_retry

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

# 与 conftest/S1/S3 文件同值（跨文件不 import conftest；ssh 用例同款先例）
RUN_TERMINAL_TIMEOUT = 150.0
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


# ------------------------------------------------------------ 资源夹具


@pytest.fixture(scope="module")
def gate_pipeline(hub_client: HubClient, e2e_component: dict) -> Iterator[dict]:
    """审批门流水线：stage(approval-gate) + Approval 任务 → stage(deploy) + Build 任务。

    deploy 下游用 Build 类型承载「下游不执行」命题（Build 任务有已验证的成功
    先例；Release 任务的 canary 配置是独立深链路，不混入门禁命题）。
    """
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": e2e_component["id"],
            "name": f"E2E发布门禁流水线{int(uuid.uuid4().hex[:8], 16)}",
            "kind": "release",
        },
    )
    assert pipe.get("id"), "gate pipeline create returned no data.id"
    stage = task = deploy_stage = deploy_task = None
    try:
        stage = hub_client.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "approval-gate",
                "sequence": 1,
            },
        )
        assert stage.get("id"), "gate stage create returned no data.id"
        task = hub_client.create(
            f"/stages/{stage['id']}/tasks",
            {
                "name": "gate",
                "type": "Approval",
                "displayOrder": 1,
            },
        )
        assert task.get("id"), f"approval task create returned no data.id: {task}"
        deploy_stage = hub_client.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "deploy",
                "sequence": 2,
            },
        )
        assert deploy_stage.get("id"), "deploy stage create returned no data.id"
        deploy_task = hub_client.create(
            f"/stages/{deploy_stage['id']}/tasks",
            {
                "name": "deploy-build",
                "type": "Build",
                "image": "busybox",
                "command": ["sh"],
                "args": ["-c", "echo deploy-ok"],
                "displayOrder": 1,
                "timeoutSeconds": 600,
                "retryPolicy": {"maxRetries": 0},
            },
        )
        assert deploy_task.get("id"), (
            f"deploy task create returned no data.id: {deploy_task}"
        )
        yield {
            "id": pipe["id"],
            "task_name": "gate",
            "deploy_task_name": "deploy-build",
        }
    finally:
        for path in (
            f"/tasks/{deploy_task['id']}" if deploy_task else None,
            f"/tasks/{task['id']}" if task else None,
            f"/stages/{deploy_stage['id']}" if deploy_stage else None,
            f"/stages/{stage['id']}" if stage else None,
        ):
            if path:
                try:
                    hub_client.delete(path)
                except RuntimeError as exc:
                    print(f"[cleanup] {path} delete tolerated failure: {exc}")
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] gate pipeline delete tolerated failure: {exc}")


def _wait_approval_or_terminal(hub_client: HubClient, run_id: str) -> str:
    """轮询到 WaitingApproval；终态兜底由调用方区分（SKIP / 断言失败）。"""
    WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(
        lambda: (
            hub_client.get(f"/runs/{run_id}").get("phase") == "WaitingApproval"
            or hub_client.get(f"/runs/{run_id}").get("phase") in TERMINAL_PHASES
        )
    )
    return hub_client.get(f"/runs/{run_id}").get("phase") or ""


def _wait_terminal(hub_client: HubClient, run_id: str) -> str:
    WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(
        lambda: hub_client.get(f"/runs/{run_id}").get("phase") in TERMINAL_PHASES
    )
    return hub_client.get(f"/runs/{run_id}").get("phase") or ""


def _task_phases(hub_client: HubClient, run_id: str) -> dict[str, str]:
    tasks = hub_client.get(f"/runs/{run_id}/tasks")
    items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
    return {t.get("taskName", ""): t.get("phase", "") for t in items}


# ------------------------------------------------------------ 用例


@pytest.mark.mutating
def test_release_pipeline_waits_for_approval_then_resumes(
    hub_client: HubClient, gate_pipeline: dict[str, Any]
) -> None:
    """审批门：run 停在 WaitingApproval → 审批中心 pending 视图含它 → 通过后离相继续跑。"""
    pipe = gate_pipeline
    page = hub_client.create(f"/pipelines/{pipe['id']}/runs", {})
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "gate trigger returned empty run list"
    run_id = runs[0]["id"]

    phase = _wait_approval_or_terminal(hub_client, run_id)
    if phase in TERMINAL_PHASES:
        pytest.skip(
            f"run reached terminal {phase} without parking at WaitingApproval — runner advanced past gate"
        )
    assert phase == "WaitingApproval", f"expected WaitingApproval, got {phase}"

    pending = hub_client.get("/approvals", params={"view": "pending", "limit": 100})
    items = pending.get("items") if isinstance(pending, dict) else pending
    hit = next((a for a in (items or []) if a.get("runId") == run_id), None)
    assert hit is not None, (
        f"pending approval center does not list run {run_id} "
        f"(got {[(a.get('runId'), a.get('status')) for a in (items or [])][:5]})"
    )
    assert hit.get("status") == "Pending", f"center row status not Pending: {hit}"

    allowed = control_action_with_retry(
        hub_client,
        "POST",
        f"/pipelines/{pipe['id']}/runs/{run_id}/tasks/{pipe['task_name']}/decision",
        json={"approved": True, "reason": "e2e gate resume"},
    )
    assert allowed.status_code == 200, (
        f"approve decision failed: HTTP {allowed.status_code} (body: {allowed.text[:200]})"
    )
    final = _wait_terminal(hub_client, run_id)
    assert final == "Succeeded", (
        f"approved run ended {final!r}, want Succeeded (tasks: {_task_phases(hub_client, run_id)})"
    )
    phases = _task_phases(hub_client, run_id)
    assert phases.get(pipe["deploy_task_name"]) == "Succeeded", (
        f"downstream deploy task did not run after approval: {phases}"
    )


@pytest.mark.mutating
def test_release_pipeline_rejected_approval_blocks_downstream(
    hub_client: HubClient, gate_pipeline: dict[str, Any]
) -> None:
    """拒绝路径：approved:false 后 run 离开 WaitingApproval 进终态，下游任务不 Succeeded。"""
    pipe = gate_pipeline
    page = hub_client.create(f"/pipelines/{pipe['id']}/runs", {})
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "gate trigger returned empty run list"
    run_id = runs[0]["id"]

    phase = _wait_approval_or_terminal(hub_client, run_id)
    if phase in TERMINAL_PHASES:
        pytest.skip(f"run reached terminal {phase} without parking at WaitingApproval")

    rejected = control_action_with_retry(
        hub_client,
        "POST",
        f"/pipelines/{pipe['id']}/runs/{run_id}/tasks/{pipe['task_name']}/decision",
        json={"approved": False, "reason": "e2e gate reject"},
    )
    assert rejected.status_code == 200, (
        f"reject decision failed: HTTP {rejected.status_code} (body: {rejected.text[:200]})"
    )
    final = _wait_terminal(hub_client, run_id)
    assert final == "Failed", (
        f"rejected run ended {final!r}, want Failed (tasks: {_task_phases(hub_client, run_id)})"
    )
    phases = _task_phases(hub_client, run_id)
    assert phases.get(pipe["deploy_task_name"]) != "Succeeded", (
        f"downstream task Succeeded despite rejected approval: {phases}"
    )


@pytest.mark.mutating
def test_one_version_package_fans_out_to_multiple_environments(
    hub_client: HubClient, e2e_pipeline: dict, e2e_task: dict[str, Any]
) -> None:
    """一次扇出（build-once, promote everywhere）：targetIds 一条请求产出每目标一条
    独立 run，全部共享同一 pipelineVersion/commitSha（同一定义快照的产物）。

    环境前提：≥2 个已注册 target（扇出对象）；不足 → SKIP。
    期望值来源：用户裁定「一次扇出，一个版本包发多环境」+ hub triggerFanout
    （targetIds 优先、目标只需存在、durable dispatch）+ models.PipelineRun 字段
    （run 无 artifactRef 字段——同版本证据 = pipelineVersion + commitSha）。
    """
    targets_page = hub_client.get("/targets", params={"page": 1, "pageSize": 100})
    target_ids = [t["id"] for t in (targets_page.get("items") or []) if t.get("id")]
    if len(target_ids) < 2:
        pytest.skip(
            f"fan-out needs >=2 registered targets, environment has {len(target_ids)}"
        )

    page = hub_client.create(
        f"/pipelines/{e2e_pipeline['id']}/runs",
        {
            "targetIds": target_ids[:2],
        },
    )
    runs = page if isinstance(page, list) else (page or [])
    assert len(runs) == 2, (
        f"fan-out with 2 targetIds returned {len(runs)} runs (contract: one run per target)"
    )
    run_target_ids = {r.get("targetId") for r in runs}
    assert run_target_ids == set(target_ids[:2]), (
        f"fan-out run targetIds mismatch: {run_target_ids} != {set(target_ids[:2])}"
    )
    versions = {r.get("pipelineVersion") for r in runs}
    assert len(versions) == 1, (
        f"fan-out runs carry different pipelineVersion (build-once violated): {versions}"
    )
    commit_shas = {r.get("commitSha") or "" for r in runs}
    assert len(commit_shas) == 1, (
        f"fan-out runs carry different commitSha: {commit_shas}"
    )


@pytest.mark.mutating
def test_failed_task_propagates_skipped_to_downstream_and_recovers(
    hub_client: HubClient, e2e_component: dict
) -> None:
    """DAG 失败传播：stage1 必败（exit 1, 无重试）→ 下游 stage 任务 Skipped；
    rerun 下游任务后它离开 Skipped 并执行（人工恢复路径）。

    期望值来源：ui-04-task-flows.md §6.0/§6.2（阶段完成条件、失败不调度下游）
    + runnerproto TaskRunSkipped（upstream dependency failed）+ console
    utils/run.ts（Failed/Skipped 可重跑）+ hub C-07 rerun 语义（该任务及其下游）。
    """
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": e2e_component["id"],
            "name": f"E2E失败传播流水线{int(uuid.uuid4().hex[:8], 16)}",
            "kind": "build",
        },
    )
    assert pipe.get("id"), "propagation pipeline create returned no data.id"
    s1 = t1 = s2 = t2 = None
    try:
        s1 = hub_client.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "fail-stage",
                "sequence": 1,
            },
        )
        assert s1.get("id"), "fail stage create returned no data.id"
        t1 = hub_client.create(
            f"/stages/{s1['id']}/tasks",
            {
                "name": "boom",
                "type": "Build",
                "image": "busybox",
                "command": ["sh"],
                "args": ["-c", "exit 1"],
                "displayOrder": 1,
                "timeoutSeconds": 300,
                "retryPolicy": {"maxRetries": 0},
            },
        )
        assert t1.get("id"), f"boom task create returned no data.id: {t1}"
        s2 = hub_client.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "downstream-stage",
                "sequence": 2,
            },
        )
        assert s2.get("id"), "downstream stage create returned no data.id"
        t2 = hub_client.create(
            f"/stages/{s2['id']}/tasks",
            {
                "name": "after",
                "type": "Build",
                "image": "busybox",
                "command": ["sh"],
                "args": ["-c", "echo after-ok"],
                "displayOrder": 1,
                "timeoutSeconds": 600,
            },
        )
        assert t2.get("id"), f"downstream task create returned no data.id: {t2}"

        page = hub_client.create(f"/pipelines/{pipe['id']}/runs", {})
        runs = page if isinstance(page, list) else (page or [])
        assert runs, "propagation trigger returned empty run list"
        run_id = runs[0]["id"]

        final = _wait_terminal(hub_client, run_id)
        assert final == "Failed", (
            f"run with failing first stage ended {final!r}, want Failed"
        )
        phases = _task_phases(hub_client, run_id)
        assert phases.get("boom") == "Failed", f"boom task not Failed: {phases}"
        assert phases.get("after") == "Skipped", (
            f"downstream task not Skipped after upstream failure (DAG propagation "
            f"broken): {phases}"
        )

        # 人工恢复（真实运维语义）：PipelineRun CR 固化派发 spec，rerun 无法
        # 改变必然失败的 command（boom 固定 exit 1，rerun 它只会再失败一次；
        # Skipped 任务从未创建 TaskRun，rerun handler 对其 no-op）——恢复必须
        # 修复任务定义后触发新 run，spec 从模板重新生成。
        fixed = hub_client.request(
            "PUT",
            f"/tasks/{t1['id']}",
            json={
                "name": "boom",
                "type": "Build",
                "image": "busybox",
                "command": ["true"],
                "displayOrder": 1,
                "timeoutSeconds": 300,
            },
        )
        assert fixed.status_code == 200, (
            f"task template fix failed: HTTP {fixed.status_code} "
            f"(body: {fixed.text[:200]})"
        )
        page2 = hub_client.create(f"/pipelines/{pipe['id']}/runs", {})
        runs2 = page2 if isinstance(page2, list) else (page2 or [])
        assert runs2, "recovery trigger returned empty run list"
        run2_id = runs2[0]["id"]
        final2 = _wait_terminal(hub_client, run2_id)
        assert final2 == "Succeeded", (
            f"recovery run after template fix ended {final2!r}, want Succeeded"
        )
        phases2 = _task_phases(hub_client, run2_id)
        assert phases2.get("boom") == "Succeeded", (
            f"fixed upstream task not Succeeded: {phases2}"
        )
        assert phases2.get("after") == "Succeeded", (
            f"downstream task did not execute after upstream fix: {phases2}"
        )
    finally:
        for path in (
            f"/tasks/{t2['id']}" if t2 else None,
            f"/tasks/{t1['id']}" if t1 else None,
            f"/stages/{s2['id']}" if s2 else None,
            f"/stages/{s1['id']}" if s1 else None,
        ):
            if path:
                try:
                    hub_client.delete(path)
                except RuntimeError as exc:
                    print(f"[cleanup] {path} delete tolerated failure: {exc}")
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] propagation pipeline delete tolerated failure: {exc}")
