"""Business cascade: cross-level parent-id consistency over the resource tree.

Design truth: ``docs/design/api/test_api_business_tree_cascade.md``; scenario
truth: ``docs/automation/business-scenario-plan.md`` §3.1 / §2 S0.

The eight page-contract cases prove each tree segment is readable on its own;
this module proves the cross-level proposition: every child resource echoes the
parent id it was created with. "分段通过、级联错误" is the failure mode this
guards — each segment alone stays green even when parent links are wrong.

Fixture reuse: the smoke module's scoped chain is imported as-is (not
redefined), so chain semantics and cleanup stay single-sourced.
"""

from __future__ import annotations

from typing import Any

import pytest

from common.clients import HubClient

# 共享 fixture 链（e2e_org…e2e_run）由 TestCase/api/conftest.py 提供，按参数名解析。

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]


def _list_items(payload: Any) -> list[dict[str, Any]]:
    """兼容两种列表契约形态：裸数组与分页 {items: [...]}（契约快照差异表 #1）。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        return payload.get("items") or []
    return []


def _assert_parent(detail: dict[str, Any], field: str, expected: str, ctx: str) -> None:
    """断言 detail[field] == expected；失败报出实际键集，便于首跑定位字段名偏差。

    父级字段回显名按 create payload 的回显约定（如 service 以 serviceTreeId
    提交则 detail 回显同名键）；字段名首跑需对照契约快照核对【未运行验证】。
    """
    actual = detail.get(field)
    assert actual == expected, (
        f"{ctx}: detail.{field}={actual!r} != created parent id {expected!r} "
        f"(detail keys: {sorted(detail.keys())})"
    )


@pytest.mark.mutating
def test_tree_children_keep_parent_ids(
    hub_client: HubClient,
    e2e_org: dict,
    e2e_service_tree: dict,
    e2e_service: dict,
    e2e_component: dict,
    e2e_environment: dict,
    e2e_pipeline: dict,
    e2e_task: dict[str, Any],
    e2e_run: dict[str, Any],
) -> None:
    """逐级核对资源树相邻两级的归属一致性（org→tree→service→component→env→pipeline→stage→task→run）。"""
    # 链条顶端锚点：org 详情 + service-tree（经 org 子路径取——hub 无
    # GET /service-trees/:id 明细端点，真源=catalog/handler/service.go 路由表）
    assert hub_client.get(f"/orgs/{e2e_org['id']}")["id"] == e2e_org["id"], (
        "org detail id mismatch"
    )
    tree_detail = hub_client.get(f"/orgs/{e2e_org['id']}/service-tree")
    assert tree_detail.get("id") == e2e_service_tree["id"], (
        "service-tree detail id mismatch"
    )

    # service -> service-tree
    svc = hub_client.get(f"/services/{e2e_service['id']}")
    _assert_parent(svc, "serviceTreeId", e2e_service_tree["id"], "service->service-tree")

    # component -> service
    comp = hub_client.get(f"/components/{e2e_component['id']}")
    _assert_parent(comp, "serviceId", e2e_service["id"], "component->service")

    # environment -> component
    env = hub_client.get(f"/environments/{e2e_environment['id']}")
    _assert_parent(env, "componentId", e2e_component["id"], "environment->component")

    # pipeline -> component
    pipe = hub_client.get(f"/pipelines/{e2e_pipeline['id']}")
    _assert_parent(pipe, "componentId", e2e_component["id"], "pipeline->component")

    # stage -> pipeline（stage 归属以父级列表包含关系证明）
    stages = _list_items(hub_client.get(f"/pipelines/{e2e_pipeline['id']}/stages"))
    stage_ids = [s.get("id") for s in stages]
    assert e2e_task["stage_id"] in stage_ids, (
        f"stage {e2e_task['stage_id']} not listed under pipeline "
        f"{e2e_pipeline['id']} (got {stage_ids})"
    )

    # task -> stage
    tasks = _list_items(hub_client.get(f"/stages/{e2e_task['stage_id']}/tasks"))
    task_ids = [t.get("id") for t in tasks]
    assert e2e_task["task"]["id"] in task_ids, (
        f"task {e2e_task['task']['id']} not listed under stage "
        f"{e2e_task['stage_id']} (got {task_ids})"
    )

    # run -> pipeline（最末级：run 归属到当次创建的流水线）
    runs = _list_items(hub_client.get(f"/pipelines/{e2e_pipeline['id']}/runs"))
    run_ids = [r.get("id") for r in runs]
    assert e2e_run["id"] in run_ids, (
        f"run {e2e_run['id']} not listed under pipeline "
        f"{e2e_pipeline['id']} (got {run_ids})"
    )
