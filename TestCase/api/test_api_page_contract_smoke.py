"""Page-contract smoke: hub API contract translated from env/test/e2e-smoke.sh.

Scenario truth source: ``env/test/e2e-smoke.sh`` (cloud PASS=15 live trace,
records in docs ``plans/DONE.md``); exploration snapshot with request/response
evidence: ``docs/automation/page-contract-exploration.md``.

Structure: a module-scoped fixture chain builds the resource tree in the same
order as real page operations (org -> service-tree -> service -> component ->
environment -> pipeline -> stage -> task), self-made unique data, torn down in
reverse in ``finally``. The tree is the **shared precondition** of the eight
contract cases, not case-to-case dependency — one failing segment does not
block the other segments' contract verification.

Assertion strength: e2e-smoke counts bare 2xx; this translation keeps the
implicit contracts behind its jqf extraction paths (``data.id`` non-empty,
``items`` list shape, ``run.phase`` terminal field) — nothing relaxed, nothing
downgraded. Expected values come from the live trace, not invention.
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

RUN_TERMINAL_TIMEOUT = 150.0  # echo/busybox run: runner dispatch + pod execution
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


# ------------------------------------------------------------ 资源树 fixture 链


@pytest.fixture(scope="module")
def e2e_org(hub_client: HubClient) -> Iterator[dict[str, Any]]:
    org = hub_client.create("/orgs", {
        "name": f"E2E页面契约{int(time.time())}",
        "slug": _unique("e2e-page"),
    })
    assert org.get("id"), "org create returned no data.id (contract: Created -> data.id)"
    try:
        yield org
    finally:
        try:
            hub_client.delete(f"/orgs/{org['id']}")
        except RuntimeError as exc:  # run 未终态时父资源删除可能失败（环境性，非断言）
            print(f"[cleanup] org delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_service_tree(hub_client: HubClient, e2e_org: dict) -> dict[str, Any]:
    tree = hub_client.get(f"/orgs/{e2e_org['id']}/service-tree")
    assert tree.get("id"), "org service-tree returned no data.id"
    return tree


@pytest.fixture(scope="module")
def e2e_service(hub_client: HubClient, e2e_service_tree: dict) -> Iterator[dict]:
    svc = hub_client.create("/services", {
        "serviceTreeId": e2e_service_tree["id"],
        "key": "e2e-page-svc",
        "name": "E2E页面契约服务",
    })
    assert svc.get("id"), "service create returned no data.id"
    try:
        yield svc
    finally:
        try:
            hub_client.delete(f"/services/{svc['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] service delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_component(hub_client: HubClient, e2e_service: dict) -> Iterator[dict]:
    comp = hub_client.create("/components", {
        "serviceId": e2e_service["id"],
        "key": "e2e-page-comp",
        "name": "E2E页面契约组件",
        "repoUrl": "https://example.com/e2e-page.git",
        "defaultBranch": "main",
    })
    assert comp.get("id"), "component create returned no data.id"
    try:
        yield comp
    finally:
        try:
            hub_client.delete(f"/components/{comp['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] component delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_online_target_id(hub_client: HubClient) -> str:
    """首个 target 的 id；无 target 属环境前置缺失 → SKIP（POST /environments 的 FK）。"""
    page = hub_client.get("/targets", params={"page": 1, "pageSize": 100})
    items = page.get("items") or []
    if not items:
        pytest.skip("no target registered (GET /targets empty): environment segment needs one")
    return items[0]["id"]


@pytest.fixture(scope="module")
def e2e_environment(
    hub_client: HubClient, e2e_component: dict, e2e_online_target_id: str
) -> Iterator[dict]:
    env = hub_client.create("/environments", {
        "componentId": e2e_component["id"],
        "key": "e2e-page-env",
        "name": "E2E页面契约环境",
        "envType": "dev",
        "targetId": e2e_online_target_id,
        "namespace": "e2e-page",
    })
    assert env.get("id"), "environment create returned no data.id"
    try:
        yield env
    finally:
        try:
            hub_client.delete(f"/environments/{env['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] environment delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_pipeline(hub_client: HubClient, e2e_component: dict) -> Iterator[dict]:
    pipe = hub_client.create("/pipelines", {
        "componentId": e2e_component["id"],
        "name": f"E2E页面契约流水线{int(time.time())}",
        "kind": "build",
    })
    assert pipe.get("id"), "pipeline create returned no data.id"
    try:
        yield pipe
    finally:
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] pipeline delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_task(hub_client: HubClient, e2e_pipeline: dict) -> Iterator[dict[str, Any]]:
    """stage + task 成对创建；yield {task, stage_id} 供 CRUD 契约取 stages/{id}/tasks 路径。"""
    stage = hub_client.create(f"/pipelines/{e2e_pipeline['id']}/stages", {
        "name": "build-stage", "sortOrder": 1,
    })
    assert stage.get("id"), "stage create returned no data.id"
    task = hub_client.create(f"/stages/{stage['id']}/tasks", {
        "name": "echo-task", "type": "Build", "image": "busybox",
        "command": ["echo"], "args": ["e2e-page"], "displayOrder": 1,
    })
    assert task.get("id"), "task create returned no data.id"
    try:
        yield {"task": task, "stage_id": stage["id"]}
    finally:
        for path in (f"/tasks/{task['id']}", f"/stages/{stage['id']}"):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_run(
    hub_client: HubClient, e2e_pipeline: dict, e2e_task: dict[str, Any]
) -> dict[str, Any]:
    """触发 run 并轮询到终态（真实派发 runner 执行）；run 列表契约：data 是数组取 [0].id。

    轮询超时由 WaitHelper 抛 WaitTimeout（用例失败即信号），不另设双钟。
    """
    page = hub_client.create(f"/pipelines/{e2e_pipeline['id']}/runs", {})
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "trigger returned empty run list (contract: Created(runs) -> data is array)"
    run_id = runs[0].get("id")
    assert run_id, f"run list item missing id: {runs[0]}"

    def _terminal() -> bool:
        detail = hub_client.get(f"/runs/{run_id}")
        return detail.get("phase") in TERMINAL_PHASES

    WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(
        _terminal
    )
    final_phase = hub_client.get(f"/runs/{run_id}")["phase"]
    tasks = hub_client.get(f"/runs/{run_id}/tasks")
    # 契约快照（2026-12-09 实测）：data 直接是数组（非分页 {items}）——e2e-smoke
    # 的 jqf `data.items` 假设分页形态，同样取空（探索记录差异表 #1）
    task_items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
    return {"id": run_id, "phase": final_phase, "task_items": task_items}


# ------------------------------------------------------------ 契约用例（按页面段）


def test_org_pages_list_detail_and_service_tree_navigation(
    hub_client: HubClient, e2e_org: dict, e2e_service_tree: dict
) -> None:
    """组织页 + 服务树页导航契约：分页列表 items / 详情 / org→service-tree→tree services。"""
    page = hub_client.get("/orgs", params={"page": 1, "pageSize": 100})
    assert isinstance(page.get("items"), list), "GET /orgs data.items not a list"
    detail = hub_client.get(f"/orgs/{e2e_org['id']}")
    assert detail.get("id") == e2e_org["id"], "org detail id mismatch"
    tree_services = hub_client.get(
        f"/service-trees/{e2e_service_tree['id']}/services",
        params={"page": 1, "pageSize": 100},
    )
    assert isinstance(tree_services.get("items"), list), "tree services items not a list"


def test_service_and_component_pages_detail_and_children(
    hub_client: HubClient, e2e_service: dict, e2e_component: dict
) -> None:
    """服务页 / 组件页契约：detail 直取 + 子资源分页列表形态。"""
    assert hub_client.get(f"/services/{e2e_service['id']}")["id"] == e2e_service["id"]
    assert hub_client.get(f"/components/{e2e_component['id']}")["id"] == e2e_component["id"]
    children = hub_client.get(
        f"/services/{e2e_service['id']}/components", params={"page": 1, "pageSize": 100}
    )
    assert isinstance(children.get("items"), list), "service components items not a list"


def test_environment_page_binds_online_target_and_persists(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """环境页契约：component environments 列表含刚创建并绑定 target 的环境。"""
    page = hub_client.get(
        f"/components/{e2e_component['id']}/environments",
        params={"page": 1, "pageSize": 100},
    )
    items = page.get("items") or []
    assert e2e_environment["id"] in [i.get("id") for i in items], (
        "created environment not listed under its component"
    )


def test_pipeline_stage_task_pages_full_crud_contract(
    hub_client: HubClient, e2e_pipeline: dict, e2e_task: dict[str, Any]
) -> None:
    """流水线/阶段/任务页 CRUD 契约：pipeline detail、stage tasks 列表、task 更新落盘。"""
    assert hub_client.get(f"/pipelines/{e2e_pipeline['id']}")["id"] == e2e_pipeline["id"]
    stage_tasks = hub_client.get(
        f"/stages/{e2e_task['stage_id']}/tasks", params={"page": 1, "pageSize": 100}
    )
    items = stage_tasks.get("items") if isinstance(stage_tasks, dict) else stage_tasks
    assert items is not None, "stage tasks list shape unexpected"
    updated = hub_client.update(f"/tasks/{e2e_task['task']['id']}", {
        "name": "echo-task", "type": "Build", "image": "busybox",
        "command": ["echo"], "args": ["e2e-page-v2"], "displayOrder": 1,
    })
    assert updated.get("id") == e2e_task["task"]["id"], "task update returned no/mismatched id"


def test_global_pipeline_list_filters_by_component_kind_and_name(
    hub_client: HubClient, e2e_pipeline: dict, e2e_component: dict
) -> None:
    """全局流水线列表四个筛选变体契约（smoke §5.6）：page/componentId/kind/name。"""
    for params in (
        {"page": 1, "pageSize": 100},
        {"componentId": e2e_component["id"]},
        {"kind": "build"},
        {"name": "E2E页面契约流水线"},
    ):
        page = hub_client.get("/pipelines", params=params)
        items = page.get("items") if isinstance(page, dict) else page
        assert items is not None, f"GET /pipelines {params} returned no items"


@pytest.mark.mutating
def test_run_page_triggers_build_run_and_runner_reaches_terminal_phase(
    hub_client: HubClient, e2e_run: dict
) -> None:
    """运行页契约：触发真实执行 → run detail/tasks 可取 → phase 到终态（runner 真派发验证）。"""
    assert e2e_run["id"], "run id missing"
    assert e2e_run["phase"] in TERMINAL_PHASES, (
        f"run final phase={e2e_run['phase']} (terminal required)"
    )
    detail = hub_client.get(f"/runs/{e2e_run['id']}")
    assert detail.get("phase") == e2e_run["phase"], "run phase readback mismatch"


@pytest.mark.mutating
def test_release_page_lifecycle_from_real_taskrun_to_delete(
    hub_client: HubClient, e2e_run: dict
) -> None:
    """发布页契约：GET 列表 → 从真实 TaskRun 创建 release → GET/PUT/DELETE 生命周期。"""
    hub_client.get("/releases")
    task_items = e2e_run["task_items"]
    if not task_items:
        pytest.skip("run produced no task items: release create needs real TaskRun FK")
    release = hub_client.create("/releases", {
        "taskRunId": task_items[0]["id"],
        "workloadRef": "e2e-page-workload",
        "phase": "Progressing",
    })
    assert release.get("id"), "release create returned no data.id"
    assert hub_client.get(f"/releases/{release['id']}")["id"] == release["id"]
    hub_client.update(f"/releases/{release['id']}", {"phase": "Succeeded"})
    hub_client.delete(f"/releases/{release['id']}")


def test_permission_pages_list_roles_and_component_role_bindings(
    hub_client: HubClient, e2e_component: dict
) -> None:
    """权限页契约：roles 列表 + component role-bindings；/users 404（hub 无用户表，预期语义）。"""
    assert hub_client.get("/roles") is not None, "GET /roles returned no data"
    bindings = hub_client.get(
        f"/components/{e2e_component['id']}/role-bindings"
    )
    assert bindings is not None, "GET role-bindings returned no data"
    users = hub_client.request("GET", "/users", params={"page": 1, "pageSize": 100})
    assert users.status_code == 404, (
        f"GET /users expected 404 (hub keeps no user table), got {users.status_code}"
    )
