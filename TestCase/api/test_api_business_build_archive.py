"""Business S1: build pipeline terminal + run log + hub artifact closure + version diff/rollback.

Design truth: ``docs/design/api/test_api_business_build_archive.md``.

Endpoint truth (console api + hub handlers, verified 2026-12-09):
- task create: ``POST /stages/:id/tasks`` accepts ``command``/``args`` (Build type);
  update via ``PUT /tasks/:id`` (full-payload echo convention).
- run log: ``GET /runs/:id/tasks/:name/log`` -> paged ``{items:[{chunk, taskName, stream}]}``
  (console ``run.ts`` logs() uses listPaged<TaskRunLog>).
- artifact closure: hub exposes the two-phase runner upload endpoint
  ``PUT /runs/:id/artifacts/:name`` (handler.UploadStream — body streamed, DB row
  created and flipped to ready); the S1 case drives this endpoint directly as the
  runner would. **Known gap N9 (2026-12-09 audit): the runner does NOT collect
  ``produces`` paths nor call any upload endpoint — the collect-and-upload leg of
  the archive loop is a product gap, asserted nowhere here.**
- versions: ``GET /pipelines/:id/versions`` (summary rows, no snapshot body) /
  ``GET /pipelines/:id/versions/:v/diff?against=`` (VersionDiffSummary.tasksModified) /
  ``POST /pipelines/:id/versions/:v/rollback`` -> {restoredVersion, newVersion}.

Run-phase/log/artifact expectations follow the e2e smoke contract snapshot
(``TestCase/api/test_api_page_contract_smoke.py``); runner dispatch latency is
environment-dependent — bounded by RUN_TERMINAL_TIMEOUT from the shared conftest.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from common.build_package import build_package_args
from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

# run 终态契约与轮询节奏：与 TestCase/api/conftest.py 共享链同值（真源在彼处；
# 跨文件不 import conftest——conftest 是 pytest 特殊模块名，ssh 用例同样文件内定义）
RUN_TERMINAL_TIMEOUT = 150.0
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")

# 上传制品内容（用例内自造，写死值 = 期望值来源是本用例构造，非探索期环境值）
UPLOAD_BODY = b"e2e-archive-payload-" + uuid.uuid4().hex.encode()
UPLOAD_NAME = "report.txt"


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


# ------------------------------------------------------------ 资源夹具


@pytest.fixture(scope="module")
def build_pipeline(hub_client: HubClient, e2e_component: dict) -> Iterator[dict]:
    """S1 专用构建流水线（kind=build；与共享链 e2e_pipeline 互不干扰）。"""
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": e2e_component["id"],
            "name": f"E2E构建归档流水线{int(time.time())}",
            "kind": "build",
        },
    )
    assert pipe.get("id"), "build pipeline create returned no data.id"
    try:
        yield pipe
    finally:
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] build pipeline delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def build_task(hub_client: HubClient, build_pipeline: dict) -> Iterator[dict[str, Any]]:
    """stage(build-stage) + task(sh -c echo build-ok)：日志断言锚定唯一文本 build-ok。"""
    stage = hub_client.create(
        f"/pipelines/{build_pipeline['id']}/stages",
        {
            "name": "build-stage",
            "sequence": 1,
        },
    )
    assert stage.get("id"), "build stage create returned no data.id"
    task = hub_client.create(
        f"/stages/{stage['id']}/tasks",
        {
            "name": "build",
            "type": "Build",
            "image": "busybox",
            "command": ["sh"],
            "args": build_package_args("build-ok"),
            "displayOrder": 1,
            "timeoutSeconds": 600,
        },
    )
    assert task.get("id"), "build task create returned no data.id"
    try:
        yield {"task": task, "stage": stage}
    finally:
        for path in (f"/tasks/{task['id']}", f"/stages/{stage['id']}"):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def build_run(
    hub_client: HubClient,
    build_pipeline: dict,
    build_task: dict[str, Any],
    e2e_environment: dict,
) -> dict[str, Any]:
    """触发 run 并轮询到终态；终态契约与轮询参数取值同共享 conftest。"""
    from testkit.utils.wait import WaitHelper

    page = hub_client.create(
        f"/pipelines/{build_pipeline['id']}/runs",
        {"environmentId": e2e_environment["id"]},
    )
    runs = page if isinstance(page, list) else (page or [])
    assert runs, "build trigger returned empty run list"
    run_id = runs[0].get("id")
    assert run_id, f"run list item missing id: {runs[0]}"

    WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(
        lambda: hub_client.get(f"/runs/{run_id}").get("phase") in TERMINAL_PHASES
    )
    detail = hub_client.get(f"/runs/{run_id}")
    tasks = hub_client.get(f"/runs/{run_id}/tasks")
    task_items = tasks if isinstance(tasks, list) else (tasks.get("items") or [])
    return {"id": run_id, "phase": detail.get("phase"), "task_items": task_items}


def _artifact_keys(hub_client: HubClient, comp_id: str) -> list[dict[str, Any]]:
    rows = hub_client.get(
        "/artifacts", params={"componentId": comp_id, "page": 1, "pageSize": 100}
    )
    return rows.get("items") or []


# ------------------------------------------------------------ 用例


@pytest.mark.mutating
def test_build_pipeline_command_task_reaches_terminal_and_emits_log(
    hub_client: HubClient, build_run: dict[str, Any]
) -> None:
    """构建链：command task 真实执行到终态，run 级日志端点回吐任务输出。

    期望值来源：用户「子任务运行 shell 命令」+ 任务 args 里唯一文本 build-ok；
    run.phase 终态取值与 e2e-smoke live trace 一致（conftest TERMINAL_PHASES）。
    """
    assert build_run["phase"] == "Succeeded", (
        f"build run ended {build_run['phase']!r}, want Succeeded "
        f"(tasks: {[(t.get('name'), t.get('phase')) for t in build_run['task_items']]})"
    )
    matched = [t for t in build_run["task_items"] if t.get("taskName") == "build"]
    assert matched, (
        f"TaskRun for task 'build' missing from run tasks "
        f"(got {[t.get('taskName') for t in build_run['task_items']]})"
    )
    assert matched[0].get("phase") == "Succeeded", "build task run not Succeeded"

    log_page = hub_client.get(
        f"/runs/{build_run['id']}/tasks/build/log",
        params={
            "page": 1,
            "pageSize": 500,
        },
    )
    chunks = [c.get("chunk", "") for c in (log_page.get("items") or [])]
    assert "build-ok" in "".join(chunks), (
        f"task log does not contain expected output 'build-ok' (chunks: {chunks[:5]!r})"
    )


@pytest.mark.mutating
def test_artifact_upload_stream_registers_into_component_artifacts(
    hub_client: HubClient,
    e2e_component: dict,
    build_run: dict[str, Any],
) -> None:
    """hub 制品闭环：PUT /runs/:id/artifacts/:name 两阶段登记 -> 列表可见 -> 删除。

    用例直接驱动 runner 本应调用的上传端点（hub handler.UploadStream）验证
    hub 侧闭环：登记行带 run 关联与版本、sizeBytes 与上传字节一致。
    runner 收集 produces 的那半条腿是产品缺口 N9，本用例不为其背书。
    """
    run_id = build_run["id"]
    uploaded = hub_client.request(
        "PUT",
        f"/runs/{run_id}/artifacts/{UPLOAD_NAME}",
        data=UPLOAD_BODY,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, (
        f"run-scoped artifact upload failed: HTTP {uploaded.status_code} "
        f"(body: {uploaded.text[:200]})"
    )
    row = uploaded.json().get("data") or {}
    artifact_id = row.get("id")
    try:
        assert artifact_id, f"upload response missing artifact id: {row}"
        assert row.get("pipelineRunId") == run_id, (
            f"registered artifact not linked to run: pipelineRunId={row.get('pipelineRunId')!r}"
        )
        assert row.get("version"), "registered artifact has empty version"
        assert row.get("sizeBytes") == len(UPLOAD_BODY), (
            f"sizeBytes={row.get('sizeBytes')!r} != uploaded {len(UPLOAD_BODY)} bytes"
        )

        listed = _artifact_keys(hub_client, e2e_component["id"])
        hit = next((a for a in listed if a.get("id") == artifact_id), None)
        assert hit is not None, (
            f"uploaded artifact {artifact_id} not listed under component "
            f"(got {len(listed)} rows)"
        )

        hub_client.delete(f"/artifacts/{artifact_id}")
        after = _artifact_keys(hub_client, e2e_component["id"])
        assert artifact_id not in [a.get("id") for a in after], (
            "artifact survived delete (list still contains id)"
        )
        artifact_id = None  # 已删除，finally 不再重复清理
    finally:
        if artifact_id:
            try:
                hub_client.delete(f"/artifacts/{artifact_id}")
            except RuntimeError as exc:
                print(
                    f"[cleanup] artifact {artifact_id} delete tolerated failure: {exc}"
                )


@pytest.mark.mutating
def test_pipeline_version_diff_and_rollback_restores_stage_definition(
    hub_client: HubClient,
    build_pipeline: dict,
    build_task: dict[str, Any],
    build_run: dict[str, Any],
) -> None:
    """版本历史：改 task -> versions 自增 -> diff tasksModified >=1 -> 回滚恢复结构。

    期望值来源：console api/pipeline.ts（C-09 契约：VersionDiffSummary、
    VersionRollbackResult{restoredVersion,newVersion}）+ hub internal/pipeline
    （版本在 pipeline create / stage / task 每次结构变更后 Publish，快照体
    RawMessage 全保真含 command/args；Rollback clearStructure 后按快照重建，
    stage/task 行 id 会变 —— 断言按 name 定位）。参数引用 build_run 钉住
    执行顺序：回滚清结构必须发生在构建 run 终态之后。
    """
    pipe_id = build_pipeline["id"]
    task = build_task["task"]

    def _versions() -> list[int]:
        rows = hub_client.get(f"/pipelines/{pipe_id}/versions")
        items = rows.get("items") if isinstance(rows, dict) else rows
        return sorted(v.get("version") for v in (items or []) if v.get("version"))

    before = _versions()
    assert before, (
        f"pipeline has no definition versions (create should publish v1): {before}"
    )
    base = before[-1]  # 编辑前最新版

    # 改 task command（触发 Publish 新版）：PUT /tasks/:id 全量 echo payload
    hub_client.update(
        f"/tasks/{task['id']}",
        {
            "stageId": task.get("stageId") or build_task["stage"]["id"],
            "name": task["name"],
            "type": "Build",
            "image": "busybox",
            "command": ["sh"],
            "args": build_package_args("build-ok-v2"),
            "displayOrder": task.get("displayOrder") or 1,
            "timeoutSeconds": task.get("timeoutSeconds") or 600,
        },
    )

    after = _versions()
    assert len(after) >= len(before) + 1, (
        f"task edit did not publish a new definition version: before={before} after={after}"
    )
    edited = after[-1]

    # diff：:version=to（目标）against=from（基准）（hub handler.Compare 语义）
    diff = hub_client.get(
        f"/pipelines/{pipe_id}/versions/{edited}/diff", params={"against": base}
    )
    summary = diff.get("summary") or {}
    assert summary.get("tasksModified", 0) >= 1, (
        f"diff summary shows no modified task after command change: {summary}"
    )
    assert diff.get("identical") is False, "diff claims identical after real task edit"
    changed = [t for t in (diff.get("tasks") or []) if t.get("name") == "build"]
    assert changed and any(
        f.get("field") == "args" for f in (changed[0].get("fields") or [])
    ), f"diff does not report the args change on task 'build': {diff.get('tasks')}"

    # 回滚到编辑前版本：restoredVersion=base，newVersion=edited+1（回滚也是一版）
    rb = hub_client.request("POST", f"/pipelines/{pipe_id}/versions/{base}/rollback")
    assert rb.status_code == 200, (
        f"rollback failed: HTTP {rb.status_code} (body: {rb.text[:200]})"
    )
    result = rb.json().get("data") or {}
    assert result.get("restoredVersion") == base, (
        f"rollback restoredVersion mismatch: {result}"
    )
    assert result.get("newVersion") == edited + 1, (
        f"rollback newVersion mismatch: {result} (expected {edited + 1})"
    )

    # 结构恢复：回滚重建后 task id 已变，按 name 定位断言 args 回到 build-ok
    reread = hub_client.get(f"/pipelines/{pipe_id}/stages")
    stages = reread.get("items") if isinstance(reread, dict) else reread
    stage = next(
        (s for s in (stages or []) if s.get("name") == build_task["stage"]["name"]),
        None,
    )
    assert stage is not None, (
        f"rolled-back stage missing: {[s.get('name') for s in (stages or [])]}"
    )
    tasks = hub_client.get(f"/stages/{stage['id']}/tasks")
    task_items = tasks.get("items") if isinstance(tasks, dict) else tasks
    current = next((t for t in (task_items or []) if t.get("name") == "build"), None)
    assert current is not None, "rolled-back task 'build' missing from stage definition"
    assert current.get("args") == build_package_args("build-ok"), (
        f"rollback did not restore task args: {current.get('args')!r}"
    )
