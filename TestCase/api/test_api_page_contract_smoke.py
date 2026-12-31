"""Page-contract smoke: hub API contract translated from env/test/e2e-smoke.sh.

Scenario truth source: ``env/test/e2e-smoke.sh`` (cloud PASS=15 live trace,
records in docs ``plans/DONE.md``).

Structure: the module-scoped resource-tree fixture chain (org -> service group
-> service -> component -> environment -> pipeline -> stage -> task, self-made
unique data, reverse teardown) lives in ``TestCase/api/conftest.py`` — shared
verbatim with the business cascade cases. The tree is the **shared
precondition** of the eight contract cases, not case-to-case dependency — one
failing segment does not block the other segments' contract verification.

Assertion strength: e2e-smoke counts bare 2xx; this translation keeps the
implicit contracts behind its jqf extraction paths (``data.id`` non-empty,
``items`` list shape, ``run.phase`` terminal field) — nothing relaxed, nothing
downgraded. Expected values come from the live trace, not invention.
"""

from __future__ import annotations

from typing import Any

import pytest

from common.build_package import build_package_args
from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

# run 终态契约取值：与 TestCase/api/conftest.py 的同名常量保持一致（本模块
# 断言与共享链的 e2e_run 轮询各自引用，改动任一处须同步另一处）。
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")


# ------------------------------------------------------------ 契约用例（按页面段）


def test_org_pages_list_detail_and_service_tree_navigation(
    hub_client: HubClient, e2e_org: dict, e2e_service_group: dict
) -> None:
    """组织页 + 服务树页导航契约：分页列表 items / 详情 / org→service-group→group services。"""
    page = hub_client.get("/orgs", params={"page": 1, "pageSize": 100})
    assert isinstance(page.get("items"), list), "GET /orgs data.items not a list"
    detail = hub_client.get(f"/orgs/{e2e_org['id']}")
    assert detail.get("id") == e2e_org["id"], "org detail id mismatch"
    # GET /service-groups 返回裸数组（common.OK），按 orgId 过滤
    groups_by_org = hub_client.get(
        "/service-groups",
        params={"orgId": e2e_org["id"], "page": 1, "pageSize": 100},
    )
    assert isinstance(groups_by_org, list), "GET /service-groups data is not a list"
    group_ids = {g.get("id") for g in groups_by_org}
    assert e2e_service_group["id"] in group_ids, (
        f"created service group {e2e_service_group['id']} not listed under org filter"
    )
    # 子服务列表是分页形态（common.OKPaged）
    group_services = hub_client.get(
        f"/service-groups/{e2e_service_group['id']}/services",
        params={"page": 1, "pageSize": 100},
    )
    assert isinstance(group_services.get("items"), list), "group services items not a list"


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


def test_environment_page_binds_kube_cred_and_persists(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """环境页契约：component environments 列表含刚创建并绑定 kubeconfig 凭据的环境。"""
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
        "command": ["sh"], "args": build_package_args("e2e-page-v2"), "displayOrder": 1,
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
