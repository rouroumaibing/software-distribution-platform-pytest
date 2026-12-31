#!/usr/bin/env python3
"""SDP 性能基线度量 — T-1 / T-5（hub issue #39 重新评估后的剩余项）。

与同目录 M-x 脚本的关系：M-1~M-5 是 PERFORMANCE-100X §5 的原始度量项；
本脚本覆盖 #39 对账后仍成立的 T-1 / T-5，口径按 #39 评论区的实测修正：

  T-1  触发 → executor 领取：``dispatch_jobs.claimed_at - created_at``。
       两列都由 postgres ``now()`` 写入，差值不离开数据库时钟。早期用
       ``updated_at`` 量出 P50 10.9s（含整个 Job 执行时间）、用 hub 日志
       时间戳配对量出负延迟（容器时钟偏差）——都作废。

  T-5  任务 Pod 冷启动：``PodScheduled → container startedAt``，都是 kubelet
       视角。对象是 ``<namespace>/sdp-exec-*``（hub exec Job），不是目标
       ns 里的 ``taskrun-*``。按 5s 窗口内 pod 数分组：低并发组是「单 pod
       冷启动」成本，高并发组的尾部是 kubelet 沙箱串行创建，不是镜像拉取。

用法（pytest 仓根目录，用项目 venv）：
    .venv/bin/python scripts/performance/t_metrics.py --pipeline-id <uuid> \
        --environment-id <uuid> [--runs 20] [--concurrency 5] \
        [--mode t1|t5|both] [--output tmp/evidence/performance]

认证复用 api 用例同一真源：``testkit.ConfigRegistry`` 读 ``config.yaml``（``${VAR}``
占位与 ``.env`` 自动替换），``SDP_API_BASE_URL`` 覆盖 base URL 指向本地 port-forward：
    kubectl port-forward -n sdp-workflow svc/hub 18443:8080
    SDP_API_BASE_URL=https://127.0.0.1:18443/api/v1

本地 kind 口令漂移：``.env`` 未入库，集群重新部署后 ``admin-password`` 会变。config
口令被拒（401）时本脚本自动改读集群 Secret ``sdp-platform-secrets`` 重试一次。

PG 读取：本脚本只实现本地路径（``kubectl exec`` 直查集群内 PG，凭据取容器
环境变量）。云上外部库须走 ``common.clients.PgClient``（SSH 跳板机），本脚本
未实现该分流——【未运行验证】。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

TERMINAL = {"Succeeded", "Failed", "Cancelled", "Canceled"}
EXEC_POD_PREFIX = "sdp-exec-"
LOW_BURST_MAX = 5  # pods per 5s window: at or below this = "single-pod" cost


# ---------------------------------------------------------------- 认证与触发


def _local_admin_password(namespace: str) -> str:
    """Admin password from the in-cluster secret (local kind fallback only).

    Mirrors the api-suite's hub_client fixture: when SDP_E2E_PASS / config
    carry no password, read ``sdp-platform-secrets/admin-password`` from the
    cluster. Returns "" when neither kubectl nor the secret is available so
    the caller surfaces the original 401 instead of a misleading error.
    """
    import base64

    try:
        out = subprocess.run(
            ["kubectl", "get", "secret", "-n", namespace, "sdp-platform-secrets",
             "-o", "jsonpath={.data.admin-password}"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""
    if not out:
        return ""
    return base64.b64decode(out).decode()


def login_hub() -> Any:
    """Build a logged-in HubClient from config.yaml, same truth source as the api suite.

    Goes through ``testkit.ConfigRegistry`` (what ``conftest._registry`` uses)
    so ``${VAR}`` placeholders are substituted and ``.env`` is loaded — a raw
    ``yaml.safe_load`` would leave ``${SDP_E2E_PASS:-}`` literally in the
    password field. ``SDP_API_BASE_URL`` (set before the registry reads env)
    overrides the base URL for a local port-forward.

    Local-kind drift: ``.env`` is untracked and the cluster's admin password
    is regenerated on redeploy, so the two can disagree. When the configured
    password is rejected (401) the cluster secret is tried once — mirroring
    the ``hub_client`` fixture, which reads the same secret when no password
    is configured.
    """
    from testkit import ConfigRegistry

    from common.clients import HubClient
    from common.config_models import ApiConfig

    cfg: ApiConfig = (
        ConfigRegistry(PROJECT_ROOT / "config.yaml")
        .register(["api"], ApiConfig, fixture_name="api_config")
        .get("api_config")  # type: ignore[assignment]
    )
    if not cfg.password:
        cfg.password = _local_admin_password(cfg.namespace)
    hub = HubClient(cfg)
    try:
        hub.login()
    except RuntimeError as exc:
        if "HTTP 401" not in str(exc):
            raise
        secret_pw = _local_admin_password(cfg.namespace)
        if not secret_pw or secret_pw == cfg.password:
            raise
        print("config password rejected (401); retrying with cluster secret", file=sys.stderr)
        cfg.password = secret_pw
        hub = HubClient(cfg)
        hub.login()
    return hub


def fire_runs(
    hub: Any,
    pipeline_id: str,
    n: int,
    concurrency: int,
    environment_id: str,
    sampler: Any | None = None,
) -> list[str]:
    """Trigger n runs in waves of `concurrency`; each wave waits for terminal.

    `sampler()`, when given, is invoked right after each wave is fired and
    again while the wave runs — exec pods are deleted as soon as their Job
    completes, so a T-5 sampler must observe them during the wave, not after.
    The run's namespace comes from the environment row (hub#117: a trigger
    must name an environment and cannot override the namespace).
    """
    run_ids: list[str] = []
    for start in range(0, n, concurrency):
        wave: list[str] = []
        for _ in range(min(concurrency, n - start)):
            created = hub.create(
                f"/pipelines/{pipeline_id}/runs", {"environmentId": environment_id}
            )
            created = created if isinstance(created, list) else [created]
            wave.append(str(created[0]["id"]))
        _wait_terminal(hub, wave, sampler=sampler)
        run_ids.extend(wave)
    return run_ids


def _wait_terminal(
    hub: Any, run_ids: list[str], timeout_s: float = 120.0, sampler: Any | None = None
) -> None:
    deadline = time.monotonic() + timeout_s
    pending = set(run_ids)
    while pending and time.monotonic() < deadline:
        if sampler is not None:
            sampler()
        for rid in list(pending):
            try:
                run = hub.get(f"/runs/{rid}")
            except RuntimeError:
                continue
            if (run or {}).get("phase") in TERMINAL:
                pending.discard(rid)
        if pending:
            time.sleep(0.3)
    if pending:
        raise RuntimeError(f"runs not terminal within {timeout_s}s: {sorted(pending)}")


# ---------------------------------------------------------------- PG（本地）


def _pg_pod(namespace: str) -> str:
    out = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-o", "json"],
        capture_output=True, text=True, check=True,
    ).stdout
    for item in json.loads(out)["items"]:
        name = item["metadata"]["name"]
        if "postgres" in name and item["status"].get("phase") == "Running":
            return name
    raise RuntimeError(f"no running postgres pod in namespace {namespace}")


def pg_rows(namespace: str, sql: str) -> list[str]:
    """Run psql inside the in-cluster PG pod; one stdout line per row.

    Credentials come from the container env (POSTGRES_USER / POSTGRES_DB),
    which is how the local chart wires postgres. Cloud deployments with an
    external DB must use common.clients.PgClient instead (not wired here).
    """
    pod = _pg_pod(namespace)
    out = subprocess.run(
        ["kubectl", "exec", "-n", namespace, pod, "--", "sh", "-c",
         'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "$1"', "sh", sql],
        capture_output=True, text=True, check=True,
    ).stdout
    return [line for line in out.splitlines() if line.strip()]


def _pctl(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round(q * (len(ordered) - 1)))
    return ordered[idx]


# ---------------------------------------------------------------- T-1


def measure_t1(namespace: str, run_ids: list[str], timeout_s: float = 60.0) -> dict[str, Any]:
    """claimed_at - created_at per run (ms), percentiles computed in SQL.

    Percentiles are taken in postgres (percentile_cont) so the figure quoted
    in evidence is reproducible from the DB alone; the sample list is kept
    for inspection.
    """
    deadline = time.monotonic() + timeout_s
    ids_sql = ",".join(f"'{r}'" for r in run_ids)
    while time.monotonic() < deadline:
        claimed = pg_rows(
            namespace,
            f"select count(*) from dispatch_jobs where pipeline_run_id in ({ids_sql}) "
            "and claimed_at is not null",
        )
        if claimed and int(claimed[0]) >= len(run_ids):
            break
        time.sleep(0.5)
    pct = pg_rows(
        namespace,
        "select round(extract(epoch from (percentile_cont(0.5) within group "
        "(order by claimed_at - created_at))) * 1000), "
        "round(extract(epoch from (percentile_cont(0.95) within group "
        "(order by claimed_at - created_at))) * 1000), "
        "round(extract(epoch from (percentile_cont(0.99) within group "
        "(order by claimed_at - created_at))) * 1000), "
        "round(extract(epoch from max(claimed_at - created_at)) * 1000) "
        f"from dispatch_jobs where pipeline_run_id in ({ids_sql}) and claimed_at is not null",
    )
    samples = [
        int(float(x)) for x in pg_rows(
            namespace,
            "select extract(epoch from (claimed_at - created_at)) * 1000 "
            f"from dispatch_jobs where pipeline_run_id in ({ids_sql}) "
            "and claimed_at is not null order by created_at",
        )
    ]
    unclaimed = int(pg_rows(
        namespace,
        f"select count(*) from dispatch_jobs where pipeline_run_id in ({ids_sql}) "
        "and claimed_at is null",
    )[0])
    p50, p95, p99, mx = (int(float(x)) for x in pct[0].split("|")) if pct else (0, 0, 0, 0)
    return {
        "n": len(samples),
        "unclaimed": unclaimed,
        "p50_ms": p50, "p95_ms": p95, "p99_ms": p99, "max_ms": mx,
        "samples_ms": samples,
    }


# ---------------------------------------------------------------- T-5


def _ts(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _exec_pods(namespace: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-o", "json"],
        capture_output=True, text=True, check=True,
    ).stdout
    items = json.loads(out)["items"]
    return [p for p in items if p["metadata"]["name"].startswith(EXEC_POD_PREFIX)]


def _started_at(pod: dict[str, Any]) -> str | None:
    for cs in pod["status"].get("containerStatuses", []):
        state = cs.get("state", {})
        started = (state.get("running") or state.get("terminated") or {}).get("startedAt")
        if started:
            return str(started)
    return None


def make_t5_sampler(namespace: str, since_epoch: float) -> tuple[Any, Any]:
    """Build a stateful T-5 sampler for ``fire_runs(sampler=...)``.

    Returns ``(sample, snapshot)``. ``sample()`` snapshots exec pods created
    after ``since_epoch`` and records first-seen ``(created, cold_start_s)``
    pairs; ``snapshot()`` returns what has been collected so far.

    Sampling must happen *during* a wave: the pod's own status is the only
    place the start timestamp lives, and the pod may be reclaimed once its
    Job completes. First-seen wins so a later poll cannot overwrite the
    observation with a changed timestamp.
    """
    seen: dict[str, tuple[float, float]] = {}

    def sample() -> None:
        for pod in _exec_pods(namespace):
            name = pod["metadata"]["name"]
            if name in seen:
                continue
            created = _ts(pod["metadata"]["creationTimestamp"])
            if created < since_epoch:
                continue
            scheduled = next(
                (c["lastTransitionTime"] for c in pod["status"].get("conditions", [])
                 if c["type"] == "PodScheduled"), None)
            started = _started_at(pod)
            if scheduled and started:
                seen[name] = (created, _ts(started) - _ts(scheduled))

    return sample, lambda: dict(seen)


def summarize_t5(seen: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """Group first-seen pods by 5s creation window; percentiles per group.

    Low-burst (``<= LOW_BURST_MAX`` pods in the window) isolates single-pod
    cold-start cost — the regression gate. High-burst tail is kubelet sandbox
    serialisation under a creation storm, a deployment-shape question that is
    reported but not gated. ``n`` may be smaller than the runs fired; it is
    reported as-is rather than back-filled.
    """
    rows = sorted(seen.values())
    burst = Counter(int(created // 5) for created, _ in rows)

    def _group(picked: list[float]) -> dict[str, Any]:
        return {
            "n": len(picked),
            "p50_ms": round(_pctl(picked, 0.5) * 1000),
            "p95_ms": round(_pctl(picked, 0.95) * 1000),
            "max_ms": round(max(picked) * 1000) if picked else 0,
        }

    return {
        "n": len(rows),
        "low_burst": _group([lat for c, lat in rows if burst[int(c // 5)] <= LOW_BURST_MAX]),
        "high_burst": _group([lat for c, lat in rows if burst[int(c // 5)] > LOW_BURST_MAX]),
    }


# ---------------------------------------------------------------- CLI


def main() -> int:
    parser = argparse.ArgumentParser(description="SDP performance metrics T-1 / T-5")
    parser.add_argument("--pipeline-id", required=True)
    parser.add_argument("--runs", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--environment-id", required=True,
                        help="environment the perf runs deploy to (namespace comes from it)")
    parser.add_argument("--mode", choices=["t1", "t5", "both"], default="both")
    parser.add_argument("--output", default="tmp/evidence/performance")
    args = parser.parse_args()

    hub = login_hub()
    namespace = hub.config.namespace

    result: dict[str, Any] = {}
    since = time.time() - 5
    sample: Any | None = None
    snapshot: Any | None = None
    if args.mode in ("t5", "both"):
        # T-5 must observe pods while the wave runs (see make_t5_sampler).
        sample, snapshot = make_t5_sampler(namespace, since)
    run_ids = fire_runs(
        hub, args.pipeline_id, args.runs, args.concurrency, args.environment_id,
        sampler=sample,
    )
    print(f"fired {len(run_ids)} triggers", flush=True)

    if args.mode in ("t1", "both"):
        result["T1"] = measure_t1(namespace, run_ids)
        print(json.dumps({k: v for k, v in result["T1"].items() if k != "samples_ms"}))
    if snapshot is not None:
        result["T5"] = summarize_t5(snapshot())
        print(json.dumps(result["T5"]))

    out_dir = PROJECT_ROOT / args.output
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = out_dir / f"t-metrics-{stamp}.json"
    out_file.write_text(json.dumps(
        {"measuredAt": stamp, "pipelineId": args.pipeline_id, "runs": args.runs, **result},
        indent=2, ensure_ascii=False) + "\n")
    print(f"evidence written: {out_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
