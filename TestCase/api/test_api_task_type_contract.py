"""Task type contract at the HTTP boundary: the declared enum is accepted and
anything else is rejected before a row is written.

Design truth: ``docs/design/api/test_api_task_type_contract.md``.

Endpoint truth (hub pipeline/service/task_template.go, verified against the
service unit tests):
- ``validateTaskType`` is a whitelist over the four declared task types
  (Build / Release / Approval / Test). An unknown value fails with 400 and an
  errorCode whose suffix is ``400011`` (``ERR.<module><http><seq>``; only the
  suffix is asserted so the case is not coupled to the module number).
- The gate runs before the store is touched, so a rejected request leaves no
  row behind and does not consume a displayOrder slot.
- ``Test`` is a first-class task type: it is stored as given and echoed back
  with the same ``type``. How a Test task executes is covered by hub unit tests
  (``templateToTaskSpec``); the end-to-end case below additionally drives one
  Test task through the real exec channel to ``Succeeded``.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from testkit.utils.wait import WaitHelper

from common.clients import HubClient

# 共享 fixture 链（e2e_pipeline → e2e_task）由 TestCase/api/conftest.py 提供，按参数名解析。

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

INVALID_TYPE_ERROR_SUFFIX = "400011"


def _task_payload(
    stage_id: str, name: str, task_type: str, order: int
) -> dict[str, Any]:
    return {
        "name": name,
        "type": task_type,
        "image": "busybox",
        "command": ["echo"],
        "args": [name],
        "displayOrder": order,
        "stageId": stage_id,
    }


@pytest.mark.mutating
def test_test_type_is_accepted_and_echoed(
    hub_client: HubClient,
    e2e_task: dict[str, Any],
) -> None:
    """``type=Test`` 入库并原样回显；``Test`` 不是被降级成 ``Build`` 存储的。"""
    stage_id = e2e_task["stage_id"]
    created = hub_client.create(
        f"/stages/{stage_id}/tasks",
        _task_payload(stage_id, "unit-tests", "Test", 2),
    )
    try:
        assert created.get("type") == "Test", (
            f"created task must echo type=Test, got {created.get('type')!r}"
        )

        # /tasks/:id only registers PUT and DELETE; a single task is read back
        # through its stage's task list.
        tasks = hub_client.get(f"/stages/{stage_id}/tasks")
        items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
        stored = next((t for t in items if t.get("id") == created["id"]), None)
        assert stored is not None, (
            f"created task {created['id']} not listed under stage {stage_id}"
        )
        assert stored.get("type") == "Test", (
            f"stage task list must return the stored type Test, got {stored.get('type')!r}"
        )
    finally:
        # Cleanup failure must not mask the assertion above.
        try:
            hub_client.delete(f"/tasks/{created['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] /tasks/{created['id']} delete tolerated failure: {exc}")


@pytest.mark.parametrize(
    ("label", "task_type"),
    [
        ("unknown", "Deploy"),
        ("empty", ""),
        ("lowercase", "test"),
        ("padded", " Test"),
    ],
    ids=["unknown", "empty", "lowercase", "padded"],
)
@pytest.mark.mutating
def test_undeclared_type_is_rejected_before_persisting(
    hub_client: HubClient,
    e2e_task: dict[str, Any],
    label: str,
    task_type: str,
) -> None:
    """白名单外的 type 一律 400 + errorCode 后缀 400011，且不落行。"""
    stage_id = e2e_task["stage_id"]
    name = f"invalid-{label}"
    response = hub_client.request(
        "POST",
        f"/stages/{stage_id}/tasks",
        json=_task_payload(stage_id, name, task_type, 3),
    )

    assert response.status_code == 400, (
        f"{label}: want 400, got {response.status_code}: {response.text}"
    )
    body = response.json()
    error_code = str(body.get("errorCode", ""))
    assert error_code.endswith(INVALID_TYPE_ERROR_SUFFIX), (
        f"{label}: errorCode must end with {INVALID_TYPE_ERROR_SUFFIX}, got {error_code!r}"
    )

    tasks = hub_client.get(f"/stages/{stage_id}/tasks")
    items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
    names = [t.get("name") for t in items]
    assert name not in names, (
        f"{label}: rejected task {name!r} must not be persisted (stage tasks: {names})"
    )


# ---------------------------------------------------------------------------
# End-to-end: a Test task runs to Succeeded on the real exec channel.
# ---------------------------------------------------------------------------

# echo/busybox on the local exec channel: dispatch + task Job scheduling + run.
TEST_TASK_RUN_TIMEOUT = 150.0
TEST_TASK_RUN_POLL = 5.0
TERMINAL_RUN_PHASES = ("Succeeded", "Failed", "Cancelled")


def _trigger_and_wait(
    hub_client: HubClient, pipeline_id: str, environment_id: str
) -> tuple[str, str]:
    """触发 run 并轮询到终态；返回 ``(run_id, phase)``。

    轮询超时由 WaitHelper 抛 WaitTimeout（用例失败即信号）。
    """
    page = hub_client.create(
        f"/pipelines/{pipeline_id}/runs", {"environmentId": environment_id}
    )
    runs = page if isinstance(page, list) else (page or [])
    assert runs, (
        "trigger returned empty run list (contract: Created(runs) -> data is array)"
    )
    run_id = runs[0].get("id")
    assert run_id, f"run list item missing id: {runs[0]}"

    def _terminal() -> bool:
        return hub_client.get(f"/runs/{run_id}").get("phase") in TERMINAL_RUN_PHASES

    WaitHelper(timeout=TEST_TASK_RUN_TIMEOUT, interval=TEST_TASK_RUN_POLL).until_true(
        _terminal
    )
    return run_id, hub_client.get(f"/runs/{run_id}")["phase"]


@pytest.mark.mutating
def test_test_task_runs_to_succeeded(
    hub_client: HubClient,
    e2e_component: dict[str, Any],
    e2e_environment: dict[str, Any],
) -> None:
    """``type=Test`` 任务经真实 exec 通道执行并到 ``Succeeded``。

    用独立流水线（不复用共享的 ``e2e_pipeline``）：共享流水线里还有
    ``e2e_task`` 建的 Build echo 任务，Build 带产物 postflight（要求
    ``/workspace`` 下恰好一个 ``*.tar.gz``），echo 过不了那道校验，会把整个
    run 拖成 Failed，与 Test 类型契约无关。这里只放一个 Test echo 任务。
    """
    pipeline = hub_client.create(
        "/pipelines",
        {
            "componentId": e2e_component["id"],
            "name": f"E2E-Test任务冒烟{int(time.time())}",
            "kind": "build",
        },
    )
    assert pipeline.get("id"), "pipeline create returned no data.id"
    pipeline_id = pipeline["id"]
    stage = hub_client.create(
        f"/pipelines/{pipeline_id}/stages",
        {
            "name": "test-type-stage",
            "sequence": 1,
        },
    )
    assert stage.get("id"), "stage create returned no data.id"
    created_tasks: list[str] = []
    try:
        task = hub_client.create(
            f"/stages/{stage['id']}/tasks",
            {
                "name": "test-echo",
                "type": "Test",
                "image": "busybox",
                "command": ["echo"],
                "args": ["test-echo"],
                "displayOrder": 1,
            },
        )
        assert task.get("id"), "Test task create returned no data.id"
        assert task.get("type") == "Test", (
            f"Test task must echo type=Test, got {task.get('type')!r}"
        )
        created_tasks.append(task["id"])

        run_id, phase = _trigger_and_wait(
            hub_client, pipeline_id, e2e_environment["id"]
        )
        assert phase == "Succeeded", (
            f"run {run_id} must reach Succeeded, got {phase!r}; message="
            f"{hub_client.get(f'/runs/{run_id}').get('message')!r}"
        )

        tasks = hub_client.get(f"/runs/{run_id}/tasks")
        task_items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
        by_type = {t.get("type"): t for t in task_items}
        assert "Test" in by_type, (
            f"run {run_id} must expose its Test task (task types: {sorted(by_type)})"
        )
        assert by_type["Test"].get("phase") == "Succeeded", (
            f"Test task must be Succeeded, got {by_type['Test'].get('phase')!r}: "
            f"{by_type['Test'].get('message')!r}"
        )
    finally:
        for path in [
            *(f"/tasks/{tid}" for tid in created_tasks),
            f"/stages/{stage['id']}",
            f"/pipelines/{pipeline_id}",
        ]:
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")
