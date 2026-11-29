"""Idempotent fixture seeding for states that cannot be reached through pure UI actions.

Semantics are ported from console/scripts/seed-fixtures.mjs: API first, PostgreSQL
direct writes only for broker-only run states, idempotency keys preserved, approval
fixture reset on every run, and the fixture file merged rather than overwritten.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from .clients import HubClient, PgClient


def _uuid() -> str:
    return str(uuid.uuid4())


def _load_fixture(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def seed_fixtures(hub: HubClient, pg: PgClient, fixture_path: Path) -> dict[str, Any]:
    """Create or reset the shared E2E fixtures and return the merged fixture map."""
    # Temporary pipelines created by previous CRUD runs slow down the dashboard and
    # make five-state cases flaky; soft-delete them with a fixed prefix.
    for pipeline_id in pg.query(
        "select id from pipelines where name like 'e2e-crud-%' and deleted_at is null"
    ):
        pg.execute(f"update pipelines set deleted_at=now() where id='{pipeline_id}'")
        pg.execute(f"delete from pipeline_stages where pipeline_id='{pipeline_id}'")

    fixture = _load_fixture(fixture_path)
    hub.login()

    org_id = fixture.get("org", {}).get("id") or pg.scalar("select id from orgs limit 1")
    tree_id = fixture.get("serviceTree", {}).get("id") or pg.scalar(
        "select id from service_trees limit 1"
    )
    component_id = fixture.get("component", {}).get("id") or pg.scalar(
        "select id from components limit 1"
    )
    target_id = pg.scalar("select id from targets order by name limit 1")
    pipeline_id = fixture.get("pipeline", {}).get("id") or pg.scalar(
        "select id from pipelines limit 1"
    )
    stage_id = pg.scalar(
        f"select id from pipeline_stages where pipeline_id='{pipeline_id}' "
        "order by sequence limit 1"
    )
    missing = [
        name
        for name, value in (
            ("org", org_id),
            ("serviceTree", tree_id),
            ("component", component_id),
            ("target", target_id),
            ("pipeline", pipeline_id),
            ("stage", stage_id),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(f"seed prerequisites missing: {', '.join(missing)}")

    # 1. Paused release: create through the API when absent.
    release_id = pg.scalar(
        "select id from rollout_runs where workload_ref='deploy/gateway-e2e' limit 1"
    )
    if not release_id:
        hello_task = pg.scalar(
            "select id from task_runs where task_name='hello' order by created_at desc limit 1"
        )
        if not hello_task:
            raise RuntimeError("seed prerequisite missing: a task_run named 'hello'")
        response = hub.request(
            "POST",
            "/releases",
            json={
                "taskRunId": hello_task,
                "workloadRef": "deploy/gateway-e2e",
                "phase": "Paused",
                "currentStepIndex": 0,
                "currentWeight": 20,
            },
        )
        if response.status_code != 201:
            raise RuntimeError(f"release seed failed: HTTP {response.status_code}")
        release_id = str(hub.data(response)["id"])

    # 2. Release task run plus rollout snapshot: broker-only state, written directly.
    release_run = fixture.get("releaseRun", {})
    release_run_id = release_run.get("id") or _uuid()
    release_task_id = release_run.get("taskId") or _uuid()
    if not pg.scalar(f"select id from pipeline_runs where id='{release_run_id}'"):
        pg.execute(
            "insert into pipeline_runs "
            "(id, pipeline_id, target_id, org_id, cr_name, cr_namespace, params, phase, "
            " timeout_seconds, trigger_source, created_at, updated_at) "
            f"values ('{release_run_id}', '{pipeline_id}', '{target_id}', '{org_id}', "
            " 'pr-release-e2e', 'sdp-run', '[]'::jsonb, 'Running', 0, 'manual', now(), now())"
        )
    if not pg.scalar(f"select id from task_runs where id='{release_task_id}'"):
        pg.execute(
            "insert into task_runs "
            "(id, pipeline_run_id, cr_name, task_name, stage_name, type, phase, "
            " created_at, updated_at) "
            f"values ('{release_task_id}', '{release_run_id}', 'pr-release-e2e', "
            " 'canary-deploy', '发布', 'Release', 'Running', now(), now())"
        )
    if not pg.scalar("select id from rollout_runs where workload_ref='deploy/canary-e2e'"):
        pg.execute(
            "insert into rollout_runs "
            "(id, task_run_id, workload_ref, phase, current_step_index, current_weight) "
            f"values ('{_uuid()}', '{release_task_id}', 'deploy/canary-e2e', "
            " 'Paused', 0, 20)"
        )

    # 3. Approval run. requested_by must differ from the approver or hub rejects
    # self-approval and the decision dialog can never be submitted.
    approval_run = fixture.get("approvalRun", {})
    approval_run_id = approval_run.get("id") or _uuid()
    approval_task_id = _uuid()
    if not pg.scalar(f"select id from pipeline_runs where id='{approval_run_id}'"):
        pg.execute(
            "insert into pipeline_runs "
            "(id, pipeline_id, target_id, org_id, cr_name, cr_namespace, params, phase, "
            " timeout_seconds, trigger_source, created_at, updated_at) "
            f"values ('{approval_run_id}', '{pipeline_id}', '{target_id}', '{org_id}', "
            " 'pr-approval-e2e', 'sdp-run', '[]'::jsonb, 'WaitingApproval', 0, 'manual', "
            " now(), now())"
        )
        pg.execute(
            "insert into task_runs "
            "(id, pipeline_run_id, cr_name, task_name, stage_name, type, phase, "
            " created_at, updated_at) "
            f"values ('{approval_task_id}', '{approval_run_id}', 'pr-approval-e2e', "
            " 'gate-approval', '审批', 'Approval', 'WaitingApproval', now(), now())"
        )
        pg.execute(
            "insert into pipeline_approvals "
            "(id, org_id, run_id, task_run_id, component_id, pipeline_id, status, "
            " requested_by, assignee, created_at) "
            f"values ('{_uuid()}', '{org_id}', '{approval_run_id}', '{approval_task_id}', "
            f" '{component_id}', '{pipeline_id}', 'Pending', 'e2e-requester', 'admin', now())"
        )
        pg.execute(
            f"update task_runs set message='requested_by=e2e-requester' "
            f"where id='{approval_task_id}'"
        )
    pg.execute(
        "update pipeline_approvals set requested_by='e2e-requester', status='Pending', "
        f"decided_at=null, approver=null, decision_comment=null where run_id='{approval_run_id}'"
    )
    pg.execute(f"update task_runs set phase='WaitingApproval' where pipeline_run_id='{approval_run_id}'")
    pg.execute(f"update pipeline_runs set phase='WaitingApproval' where id='{approval_run_id}'")

    # 4. Failed run for dashboard failure card and exception flows.
    failed_run = fixture.get("failedRun", {})
    failed_run_id = failed_run.get("id") or _uuid()
    failed_task_id = failed_run.get("taskId") or _uuid()
    if not pg.scalar(f"select id from pipeline_runs where id='{failed_run_id}'"):
        pg.execute(
            "insert into pipeline_runs "
            "(id, pipeline_id, target_id, org_id, cr_name, cr_namespace, params, phase, "
            " timeout_seconds, trigger_source, message, created_at, updated_at) "
            f"values ('{failed_run_id}', '{pipeline_id}', '{target_id}', '{org_id}', "
            " 'pr-failed-e2e', 'sdp-run', '[]'::jsonb, 'Failed', 0, 'manual', "
            " 'e2e injected failure', now(), now())"
        )
        pg.execute(
            "insert into task_runs "
            "(id, pipeline_run_id, cr_name, task_name, stage_name, type, phase, exit_code, "
            " message, created_at, updated_at) "
            f"values ('{failed_task_id}', '{failed_run_id}', 'pr-failed-e2e', "
            " 'failing-build', '构建', 'Build', 'Failed', 1, 'e2e injected failure', "
            " now(), now())"
        )

    # 5. Extra services for multi-layer service-tree cases.
    for key, name in (("svc-e2e-b", "E2E 服务 B"), ("svc-e2e-c", "E2E 服务 C")):
        if not pg.scalar(f"select id from services where key='{key}'"):
            pg.execute(
                "insert into services "
                "(id, created_at, updated_at, service_tree_id, key, name, description, "
                " owner_team) "
                f"values ('{_uuid()}', now(), now(), '{tree_id}', '{key}', '{name}', "
                " 'e2e seed', 'e2e')"
            )

    from datetime import datetime, timezone

    fixture["seededAt"] = datetime.now(timezone.utc).isoformat()
    fixture["releaseRun"] = {
        "id": release_run_id,
        "taskId": release_task_id,
        "taskName": "canary-deploy",
        "releaseId": release_id,
    }
    fixture["approvalRun"] = {
        "id": approval_run_id,
        "taskId": approval_task_id,
        "taskName": "gate-approval",
    }
    fixture["failedRun"] = {"id": failed_run_id, "taskId": failed_task_id}
    fixture_path.parent.mkdir(parents=True, exist_ok=True)
    fixture_path.write_text(
        json.dumps(fixture, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return fixture
