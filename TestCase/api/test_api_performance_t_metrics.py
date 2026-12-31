"""Performance gates T-1 / T-5 — the two #39 items that survived re-evaluation.

Truth source: hub issue #39 (comment thread); measurement module
``scripts/performance/t_metrics.py`` is the single implementation shared by
the CLI and this suite, so a failure here is reproducible with the CLI.

- T-1  trigger → executor claim: ``dispatch_jobs.claimed_at - created_at``,
       both written by postgres ``now()``. Gate: P95 < 200 ms.
       (Baseline before hub 00b1466: P95 441 ms / P99 1583 ms. After: ~97 ms
       at 100 runs, ~20 ms at 20 runs.)
- T-5  task-pod cold start: ``PodScheduled → container startedAt`` on
       ``sdp-workflow/sdp-exec-*``. Gate: low-burst group P95 < 5 s. The
       high-burst tail (kubelet sandbox serialisation under a creation
       storm) is reported, not gated — see #39.

Local-kind only: T-1 reads postgres via ``kubectl exec``; the cloud path
(``common.clients.PgClient`` over SSH) is not wired, so the suite skips
rather than reporting a false pass when kubectl/PG is unreachable.
"""

from __future__ import annotations

import importlib.util
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from common.build_package import build_package_args
from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
METRICS_PATH = PROJECT_ROOT / "scripts" / "performance" / "t_metrics.py"

# Gate values come from hub#39 (not tuned to make the test green):
#   T-1 target "P95 < 200ms"      -> observed 97ms @100 runs / 20ms @20 runs
#   T-5 target "<= 5s single pod" -> observed ~2-4s in the low-burst group
T1_P95_MAX_MS = 200
T5_LOW_BURST_P95_MAX_MS = 5000
T5_MIN_LOW_BURST_SAMPLES = 3
RUNS = 20
CONCURRENCY = 5
TARGET_NAMESPACE = "perf-smoke"
RUN_TERMINAL_TIMEOUT = 120.0


def _load_metrics() -> ModuleType:
    """Import scripts/performance/t_metrics.py (not a package) by path."""
    spec = importlib.util.spec_from_file_location("t_metrics", METRICS_PATH)
    assert spec and spec.loader, f"cannot load {METRICS_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def t_metrics() -> ModuleType:
    return _load_metrics()


@pytest.fixture(scope="module")
def perf_pipeline(hub_client: HubClient) -> Iterator[dict[str, Any]]:
    """Self-built echo pipeline (org → component → pipeline → stage → task).

    Independent of the shared e2e_* chain so this module's load does not
    land on a pipeline other suites are asserting against. Cleaned up in
    reverse order; failures to delete are tolerated (environmental).
    """
    suffix = uuid.uuid4().hex[:8]
    created: list[tuple[str, str]] = []  # (path, label) in creation order

    def _post(path: str, body: dict[str, Any], label: str) -> dict[str, Any]:
        data = hub_client.create(path, body)
        assert data.get("id"), f"{label} create returned no data.id"
        created.append((path.rstrip("/") + "/" + str(data["id"]), label))
        return data

    try:
        org = _post("/orgs", {"name": f"性能度量{suffix}", "slug": f"perf-{suffix}"}, "org")
        grp = _post(
            "/service-groups",
            {"name": f"性能度量服务群{suffix}", "orgId": org["id"]},
            "service-group",
        )
        svc = _post(
            "/services",
            {"serviceGroupId": grp["id"], "key": f"perf-svc-{suffix}", "name": "性能度量服务"},
            "service",
        )
        comp = _post(
            "/components",
            {
                "serviceId": svc["id"], "key": f"perf-comp-{suffix}", "name": "性能度量组件",
                "repoUrl": "https://example.com/perf.git", "defaultBranch": "main",
            },
            "component",
        )
        pipe = _post(
            "/pipelines",
            {"componentId": comp["id"], "name": f"性能度量流水线{suffix}", "kind": "build"},
            "pipeline",
        )
        stage = _post(f"/pipelines/{pipe['id']}/stages", {"name": "build-stage", "sequence": 1}, "stage")
        _post(
            f"/stages/{stage['id']}/tasks",
            {
                "name": "echo-task", "type": "Build", "image": "busybox",
                "command": ["sh"], "args": build_package_args("perf"), "displayOrder": 1,
            },
            "task",
        )
        # 触发须指定环境；run 的 namespace 来自环境行（请求不能覆盖）。
        creds = hub_client.get("/credentials", params={"page": 1, "pageSize": 100})
        kube_cred = next(
            (c for c in creds.get("items") or [] if c.get("type") == "kubeconfig"), None
        )
        if kube_cred is None:
            pytest.skip("perf smoke needs >=1 kubeconfig credential")
        env = _post(
            "/environments",
            {
                "componentId": comp["id"],
                "key": f"perf-env-{suffix}",
                "name": "性能度量环境",
                "type": "test",
                "access": "kubeconfig",
                "accessConfig": {"kubeSource": "ref", "kubeCredRef": kube_cred["id"]},
                "namespace": TARGET_NAMESPACE,
            },
            "environment",
        )
        yield {**pipe, "environmentId": env["id"]}
    finally:
        for path, label in reversed(created):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {label} delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def perf_local_ready(api_config: Any, t_metrics: ModuleType) -> None:
    """Skip unless the local-kind prerequisites hold.

    kubectl must reach the cluster and a running postgres pod must exist in
    ``api_config.namespace`` — otherwise T-1 cannot read ``dispatch_jobs``.
    """
    try:
        t_metrics._pg_pod(api_config.namespace)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"local kind only; cloud path unverified ({exc})")


@pytest.mark.mutating
def test_t1_claim_latency_p95_under_200ms(
    hub_client: HubClient, api_config: Any, t_metrics: ModuleType,
    perf_pipeline: dict[str, Any], perf_local_ready: None,
) -> None:
    run_ids = t_metrics.fire_runs(
        hub_client, perf_pipeline["id"], RUNS, CONCURRENCY, perf_pipeline["environmentId"]
    )
    assert len(run_ids) == RUNS

    t1 = t_metrics.measure_t1(api_config.namespace, run_ids)

    assert t1["unclaimed"] == 0, f"{t1['unclaimed']} dispatch job(s) never claimed"
    assert t1["p95_ms"] < T1_P95_MAX_MS, f"T-1 P95 {t1['p95_ms']}ms >= {T1_P95_MAX_MS}ms"


@pytest.mark.mutating
def test_t5_single_pod_cold_start_under_5s(
    hub_client: HubClient, api_config: Any, t_metrics: ModuleType,
    perf_pipeline: dict[str, Any], perf_local_ready: None,
) -> None:
    sample, snapshot = t_metrics.make_t5_sampler(api_config.namespace, time.time() - 5)
    run_ids = t_metrics.fire_runs(
        hub_client, perf_pipeline["id"], RUNS, CONCURRENCY, perf_pipeline["environmentId"],
        sampler=sample,
    )
    assert len(run_ids) == RUNS

    t5 = t_metrics.summarize_t5(snapshot())
    low = t5["low_burst"]
    if low["n"] < T5_MIN_LOW_BURST_SAMPLES:
        pytest.skip(
            f"only {low['n']} low-burst sample(s) out of {t5['n']}; "
            "run at higher concurrency or report T-5 via the CLI"
        )
    assert low["p95_ms"] < T5_LOW_BURST_P95_MAX_MS, (
        f"T-5 low-burst P95 {low['p95_ms']}ms >= {T5_LOW_BURST_P95_MAX_MS}ms"
    )
