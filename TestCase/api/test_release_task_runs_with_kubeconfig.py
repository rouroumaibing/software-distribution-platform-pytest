"""Release 任务以 kubeconfig 身份执行——目标集群零预置授权。

契约（docs hub/features/exec-architecture.md E7）：exec 以 kubeconfig 身份在目标
ns 建 task Job，并把 kubeconfig 原样写入与 Job 同名的 Secret 挂进 helm / kubectl
容器；task Job 不设置 serviceAccountName，平台不在目标集群创建 SA / Role /
RoleBinding。因此一条 Release 任务在**没有任何预置授权**的目标 ns 必须能跑通。

验证方式：manifest 模式 apply 一个带唯一标签的 ConfigMap——kubectl 容器必须
用 kubeconfig 身份向目标 API 写入成功，run 终态 Succeeded。
"""

from __future__ import annotations

import json
import subprocess
import uuid
from typing import Any

import pytest
from testkit.utils.wait import WaitHelper

from common.clients import HubClient

TERMINAL_RUN_PHASES = {"Succeeded", "Failed", "Cancelled"}
RUN_TERMINAL_TIMEOUT = 240
RUN_POLL_INTERVAL = 3
# task Jobs land in the environment's namespace (the run namespace comes from
# the environment row). The cluster-side checks read the namespace off the
# environment fixture so they inspect the namespace the Job actually ran in.


def _trigger_and_wait(
    hub_client: HubClient, pipeline_id: str, environment_id: str
) -> tuple[str, str]:
    page = hub_client.create(
        f"/pipelines/{pipeline_id}/runs", {"environmentId": environment_id}
    )
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "trigger returned empty run list"
    run_id = runs[0]["id"]

    def _terminal() -> bool:
        return hub_client.get(f"/runs/{run_id}").get("phase") in TERMINAL_RUN_PHASES

    WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(_terminal)
    return run_id, hub_client.get(f"/runs/{run_id}")["phase"]


@pytest.fixture(scope="module")
def release_pipeline(hub_client: HubClient, e2e_component: dict) -> dict[str, Any]:
    """独立流水线 + 一个 Release（manifest）任务；不与共享 e2e_task 共用。"""
    pipeline = hub_client.create("/pipelines", {
        "name": f"e2e-release-kubeconfig-{uuid.uuid4().hex[:6]}",
        "componentId": e2e_component["id"],
    })
    assert pipeline.get("id"), "pipeline create returned no data.id"
    stage = hub_client.create(f"/pipelines/{pipeline['id']}/stages", {
        "name": "release-stage", "sequence": 1,
    })
    assert stage.get("id"), "stage create returned no data.id"
    task = hub_client.create(f"/stages/{stage['id']}/tasks", {
        "name": "apply-cm",
        "type": "Release",
        "displayOrder": 1,
        "releaseConfig": {
            "source": "Manifest",
            "manifest": {"content": (
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                f"  name: sdp-release-smoke-{uuid.uuid4().hex[:6]}\n"
                "  labels:\n"
                "    sdp-release-smoke: \"true\"\n"
                "data:\n"
                "  from: kubeconfig-identity\n"
            )},
        },
    })
    assert task.get("id"), "task create returned no data.id"
    yield {"pipeline": pipeline, "stage_id": stage["id"], "task_id": task["id"]}
    for path in (f"/tasks/{task['id']}", f"/stages/{stage['id']}", f"/pipelines/{pipeline['id']}"):
        try:
            hub_client.delete(path)
        except RuntimeError as exc:
            print(f"[cleanup] {path} delete tolerated failure: {exc}")


def _kubectl_json(*args: str) -> Any:
    """Run kubectl against the local kind cluster and return parsed JSON.

    Returns None when kubectl or the cluster is unreachable, so the caller can
    skip the cluster-side assertions instead of failing on a missing tool.
    """
    cmd = ["kubectl", "--context", "docker-desktop", *args, "-o", "json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return json.loads(proc.stdout)


def _names(kind: str, namespace: str) -> list[str] | None:
    """Names of objects of one kind in a namespace, or None if unreachable."""
    doc = _kubectl_json("-n", namespace, "get", kind)
    if doc is None:
        return None
    return [item["metadata"]["name"] for item in doc.get("items", [])]


@pytest.mark.mutating
def test_release_task_runs_without_any_preset_rbac(
    hub_client: HubClient,
    release_pipeline: dict[str, Any],
    e2e_environment: dict[str, Any],
) -> None:
    run_id, phase = _trigger_and_wait(
        hub_client, release_pipeline["pipeline"]["id"], e2e_environment["id"]
    )
    message = hub_client.get(f"/runs/{run_id}").get("message")
    assert phase == "Succeeded", (
        f"run {run_id} must reach Succeeded with the kubeconfig identity alone, "
        f"got {phase!r}; message={message!r}"
    )
    tasks = hub_client.get(f"/runs/{run_id}/tasks")
    items = tasks if isinstance(tasks, list) else (tasks or {}).get("items", tasks or [])
    for t in items:
        assert t.get("status") in {None, "Succeeded"}, (
            f"task {t.get('name')} status={t.get('status')!r} message={t.get('message')!r}"
        )

    # The run reached Succeeded; the two cluster-side checks below are what
    # make that result mean "no preset authorization was needed". Both need
    # the local kind cluster — on any other environment they are skipped,
    # and the test then only proves the run phase.
    ns = e2e_environment["namespace"]
    cms = _names("configmap", ns)
    if cms is None:
        pytest.skip("cluster-side verification needs the local kind cluster")
    applied = [n for n in cms if n.startswith("sdp-release-smoke-")]
    assert applied, (
        "the Release task must have applied the ConfigMap through the kubeconfig "
        f"identity; no sdp-release-smoke-* ConfigMap in {ns!r}"
    )

    for kind, allowed in (("serviceaccount", {"default"}), ("role", set()), ("rolebinding", set())):
        found = set(_names(kind, ns) or [])
        extra = found - allowed
        assert not extra, (
            f"the platform must not create {kind} objects in the target namespace; "
            f"found {sorted(extra)}"
        )
    # No task-owned object may outlive the task: the kubeconfig Secret holds a
    # credential and is garbage-collected with its Job.
    leftovers = [n for n in (_names("secret", ns) or []) if n.startswith("sdp-kubeconfig-")]
    assert not leftovers, f"kubeconfig Secrets left in the target namespace: {leftovers}"
