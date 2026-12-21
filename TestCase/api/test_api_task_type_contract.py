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
  (``templateToTaskSpec``), not here.
"""

from __future__ import annotations

from typing import Any

import pytest

from common.clients import HubClient

# 共享 fixture 链（e2e_pipeline → e2e_task）由 TestCase/api/conftest.py 提供，按参数名解析。

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

INVALID_TYPE_ERROR_SUFFIX = "400011"


def _task_payload(stage_id: str, name: str, task_type: str, order: int) -> dict[str, Any]:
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
        assert stored is not None, f"created task {created['id']} not listed under stage {stage_id}"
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
        "POST", f"/stages/{stage_id}/tasks", json=_task_payload(stage_id, name, task_type, 3)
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
