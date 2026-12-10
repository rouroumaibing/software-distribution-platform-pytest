"""协调框架 HA 冒烟（SSH/集群层）：claim 三态 / 并发占坑互斥 / master 接管 /
report 角色协议 / sweep 超时标记。

场景真源：env 仓 ``test/e2e-coordination.sh`` 转译（五项断言语义一一对应；
env 仓退役后真源=本文件 + hub 仓 internal/gateway、internal/coordination 实现）。
前置（不满足 skip 而非 error）：hub >=2 副本、coordination 启用（coord_leases
cluster 锁在位）、网关可达。自造数据一律 ``coord-smoke-`` 前缀，finally 幂等回收。
"""

from __future__ import annotations

import json
import os
import shlex
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from testkit.ssh.executor import SSHExecutor

from common.config_models import ApiConfig

NS = "sdp-workflow"
HELM_RELEASE = "hub"
CLAIM_PATH = "/gateway/ws/claims"
DATA_PREFIX = "coord-smoke-"
DEFAULT_GATEWAY_TOKEN = "sdp-dev-token-2026"  # hub chart values gateway.token 默认（helm 未覆写时兜底）
PG_USER = "postgresql"
PG_DB = "CMDB"
KUBECTL_TIMEOUT = 60.0
READY_POLL_TIMEOUT = 180.0
READY_POLL_STEP = 5.0
TAKEOVER_TIMEOUT = 60.0
SWEEP_INTERVAL = "10"
SWEEP_TIMEOUT = 30.0

pytestmark = pytest.mark.mutating


# ---------------------------------------------------------------- helpers


def _pg_pod(executor: SSHExecutor) -> str:
    out = executor.execute(
        f"kubectl get pods -n {NS} -o name | grep '^pod/postgres-' | head -1 | cut -d/ -f2",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    assert out, f"no postgres pod found in {NS}"
    return out


def _psql(executor: SSHExecutor, pg_pod: str, sql: str) -> str:
    """集群内 PG 单语句（psql -tAc；先例=deploy 用例 database-ready 探针）。"""
    r = executor.execute(
        f"kubectl exec -n {NS} {pg_pod} -- psql -U {PG_USER} -d {PG_DB} -tAc {shlex.quote(sql)}",
        timeout=KUBECTL_TIMEOUT,
    )
    assert r.exit_code == 0, f"psql failed: {r.stderr}"
    return r.stdout.strip()


def _claim(executor: SSHExecutor, claim_url: str, token: str, target: str = "") -> tuple[str, str]:
    """POST {claim_url}，返回 (http_code, body)。curl 走部署节点（域名经公网 DNS/ELB）。"""
    args = ["-sk", "--max-time", "10", "-X", "POST", "-w", "'\\n%{http_code}'"]
    if token:
        args += ["-H", f"'Authorization: Bearer {token}'"]
    if target:
        args += ["-H", f"'X-Target-Name: {target}'"]
    r = executor.execute(
        f"curl {' '.join(args)} {shlex.quote(claim_url)}",
        timeout=KUBECTL_TIMEOUT,
    )
    out = r.stdout.strip()
    if "\n" in out:
        body, code = out.rsplit("\n", 1)
        return code.strip(), body
    return "", out


def _hub_ready_ips(executor: SSHExecutor) -> list[str]:
    """当前活跃 RS 下 ready hub pod 的 IP 列表（排除旧 RS 残留，先例=e2e 脚本 hub_pod_ip）。"""
    active_rs = executor.execute(
        f"kubectl get rs -n {NS} -o custom-columns='NAME:.metadata.name,REPLICAS:.spec.replicas' "
        f"| awk -v p=\"{HELM_RELEASE}-\" '$1 ~ \"^\"p && $2 > 0 {{print $1}}' | head -1",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    if active_rs:
        out = executor.execute(
            f"kubectl get pods -n {NS} -o custom-columns="
            f"'NAME:.metadata.name,IP:.status.podIP,READY:.status.containerStatuses[0].ready,"
            f"OWNER:.metadata.ownerReferences[0].name' "
            f"| awk -v rs=\"{active_rs}\" '$3==\"true\" && $4==rs {{print $2}}'",
            timeout=KUBECTL_TIMEOUT,
        ).stdout.strip()
    else:
        out = executor.execute(
            f"kubectl get pods -n {NS} -o custom-columns="
            f"'NAME:.metadata.name,IP:.status.podIP,READY:.status.containerStatuses[0].ready' "
            f"| grep -E '^{HELM_RELEASE}-[0-9]' | awk '$3==\"true\" {{print $2}}'",
            timeout=KUBECTL_TIMEOUT,
        ).stdout.strip()
    return [line for line in out.splitlines() if line.strip()]


def _wait_hub_ready(executor: SSHExecutor, want: int, timeout: float = READY_POLL_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(_hub_ready_ips(executor)) >= want:
            return True
        time.sleep(READY_POLL_STEP)
    return False


def _cleanup_data(executor: SSHExecutor, pg_pod: str) -> None:
    """按 coord-smoke- 前缀回收自造数据 + 撤销临时 RUN_SWEEP_INTERVAL（幂等）。"""
    _psql(executor, pg_pod, f"delete from dispatch_jobs where payload::text like '%{DATA_PREFIX}%'")
    _psql(executor, pg_pod, f"delete from pipeline_runs where cr_name like '{DATA_PREFIX}%'")
    executor.execute(
        f"kubectl set env deploy/{HELM_RELEASE} -n {NS} RUN_SWEEP_INTERVAL-",
        timeout=KUBECTL_TIMEOUT,
    )


# ---------------------------------------------------------------- fixture


@pytest.fixture(scope="module")
def coord(
    deploy_ssh_executor: SSHExecutor,
    api_config: ApiConfig,
) -> Iterator[dict[str, Any]]:
    """协调冒烟环境探测（module 级单次）：claim URL / token / target / clusterId / pg pod。

    前置不满足（副本 <2 或协调未启用）→ skip；探针数据（token/target/clusterId）
    全部运行时探测，缺一 skip（不猜）。module 结束按 coord-smoke- 前缀回收自造数据。
    """
    executor = deploy_ssh_executor

    base = api_config.api_base_url.rstrip("/")
    # api_base_url=<scheme>://<host>/api/v1 → 网关同主机；claim 走 /gateway 路由前缀
    domain = base.split("//", 1)[1].split("/", 1)[0]
    claim_url = f"https://{domain}{CLAIM_PATH}"

    replicas = executor.execute(
        f"kubectl get deploy {HELM_RELEASE} -n {NS} -o jsonpath='{{.spec.replicas}}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    pg_pod = _pg_pod(executor)
    cluster_lock = _psql(
        executor, pg_pod, "select holder from coord_leases where key='cluster' limit 1;"
    )

    if int(replicas or 0) < 2:
        pytest.skip(f"coordination smoke needs hub replicas>=2, got {replicas}")
    if not cluster_lock:
        pytest.skip("coordination not enabled: coord_leases cluster lock absent")

    values = executor.execute(
        f"helm get values {HELM_RELEASE} -n {NS} -o json",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    try:
        gw_token = (json.loads(values).get("gateway") or {}).get("token", "")
    except json.JSONDecodeError:
        gw_token = ""
    token = gw_token or DEFAULT_GATEWAY_TOKEN

    target = _psql(executor, pg_pod, "select name from targets order by created_at limit 1;")
    cluster_id = cluster_lock  # cluster 锁 holder=ClusterID（key 是字面量 'cluster'，取 key 得 'cluster' 会让 report 全 409）
    if not target or not cluster_id:
        pytest.skip(f"no claimable target or clusterId: target={target!r} clusterId={cluster_id!r}")

    yield {
        "executor": executor,
        "pg_pod": pg_pod,
        "claim_url": claim_url,
        "token": token,
        "target": target,
        "cluster_id": cluster_id,
    }
    _cleanup_data(executor, pg_pod)


# ---------------------------------------------------------------- 用例


def test_gateway_claim_rejects_missing_or_bad_token_and_unknown_target_and_serves_known_target(
    coord: dict[str, Any],
) -> None:
    """claim 三态：无/bad token 拒绝（401）、未知 target 拒绝（404）、合法请求返回 jobs。

    期望值来源：实际行为（2026-12-10 云上探针——401 {"error":"invalid gateway token"}、
    200 {"jobs":[]}、404）；与 e2e 转译源一致。"""
    executor: SSHExecutor = coord["executor"]
    url, token, target = coord["claim_url"], coord["token"], coord["target"]

    code, body = _claim(executor, url, "")
    assert code == "401", f"claim without token: expected 401, got {code} {body[:120]}"
    code, body = _claim(executor, url, "coord-smoke-bad-token")
    assert code == "401", f"claim with bad token: expected 401, got {code} {body[:120]}"

    code, body = _claim(executor, url, token, f"{DATA_PREFIX}no-such-target")
    assert code == "404", f"claim unknown target: expected 404, got {code} {body[:120]}"

    code, body = _claim(executor, url, token, target)
    assert code == "200", f"claim known target: expected 200, got {code} {body[:120]}"
    assert '"jobs"' in body, f"claim response body lacks jobs field: {body[:160]}"


def test_concurrent_gateway_claims_dispatch_injected_job_exactly_once(
    coord: dict[str, Any],
) -> None:
    """并发 claim 占坑互斥：注入一个 pending job，两路并发 claim 恰好一路拿到，
    job 落库 state=dispatched 且 attempts>=1（occupancy 原子性经共享 PG 结算）。"""
    executor: SSHExecutor = coord["executor"]
    pg_pod, url, token, target = coord["pg_pod"], coord["claim_url"], coord["token"], coord["target"]

    tid = _psql(executor, pg_pod, f"select id from targets where name='{target}' limit 1;")
    assert tid, f"target id not found for {target}"
    payload = (
        '{"Name":"coord-smoke-pr-claim","Namespace":"sdp-run","Spec":{"pipelineRef":"p"}}'
    )
    _psql(
        executor,
        pg_pod,
        "insert into dispatch_jobs (pipeline_run_id,target_id,payload,state) values "
        f"(gen_random_uuid(),'{tid}','{payload}','pending');",
    )

    def pull() -> str:
        code, body = _claim(executor, url, token, target)
        return f"{code}|{body}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(pull) for _ in range(2)]
        results = [f.result() for f in futures]

    got = [r for r in results if "coord-smoke-pr-claim" in r]
    assert len(got) == 1, (
        f"concurrent claims must hand the job exactly once, got {len(got)}: "
        f"{[r[:80] for r in results]}"
    )

    state = _psql(
        executor, pg_pod,
        f"select state from dispatch_jobs where payload::text like '%{DATA_PREFIX}pr-claim%' limit 1;",
    )
    assert state == "dispatched", f"job state after claim: expected dispatched, got {state!r}"
    attempts = _psql(
        executor, pg_pod,
        f"select attempts from dispatch_jobs where payload::text like '%{DATA_PREFIX}pr-claim%' limit 1;",
    )
    assert attempts.isdigit() and int(attempts) >= 1, f"job attempts: {attempts!r}"


def test_master_lease_takeover_after_hub_pod_force_deletion(
    coord: dict[str, Any],
) -> None:
    """强杀 master（instance 租约持有者）pod 后租约被副本接管：holder 变更 + 2 副本重建就绪。

    破坏性最高（force delete pod + 副本重建）：默认 skip，显式 SDP_COORD_DISRUPTIVE=1 才跑
    （对齐 e2e 转译源 --with-disruptive 语义：云上默认只读）。"""
    if os.environ.get("SDP_COORD_DISRUPTIVE", "") != "1":
        pytest.skip("disruptive takeover gated off: set SDP_COORD_DISRUPTIVE=1 to enable")
    executor: SSHExecutor = coord["executor"]
    pg_pod = coord["pg_pod"]

    old_holder = _psql(executor, pg_pod, "select holder from coord_leases where key='instance';")
    if not old_holder:
        pytest.skip("instance lease has no holder (no master elected yet); takeover not observable")
    pod = executor.execute(
        f"kubectl get pods -n {NS} -o custom-columns='NAME:.metadata.name,IP:.status.podIP' "
        f"| awk -v ip='{old_holder}' '$2==ip {{print $1}}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    assert pod, f"master lease holder IP {old_holder} maps to no pod"

    r = executor.execute(
        f"kubectl delete pod {pod} -n {NS} --grace-period=0 --force",
        timeout=KUBECTL_TIMEOUT,
    )
    assert r.exit_code == 0, f"force delete master pod failed: {r.stderr}"

    deadline = time.monotonic() + TAKEOVER_TIMEOUT
    new_holder = old_holder
    while time.monotonic() < deadline:
        new_holder = _psql(executor, pg_pod, "select holder from coord_leases where key='instance';")
        if new_holder and new_holder != old_holder:
            break
        time.sleep(READY_POLL_STEP)
    assert new_holder and new_holder != old_holder, (
        f"instance lease not taken over within {TAKEOVER_TIMEOUT}s: holder={new_holder!r}"
    )
    assert _wait_hub_ready(executor, 2), "hub did not return to 2 ready replicas after takeover"


def test_coordination_report_returns_master_shards_and_standby_redirect(
    coord: dict[str, Any],
) -> None:
    """report 角色协议：master 实例 200（含 shards/mappingEpoch），standby 实例 409 带 master 指路。

    期望值来源：实际行为（2026-12-10 云上探针——master 200 响应体
    {"shards":[...],"mappingEpoch":1}，standby 409 响应体 {"master":"<podIP>"}）。
    多轮探测所有 ready 副本直到两种角色同时出现（强杀后角色缓存刷新有窗口）。"""
    executor: SSHExecutor = coord["executor"]
    cluster_id = coord["cluster_id"]

    assert _wait_hub_ready(executor, 2), "need 2 ready hub replicas (master+standby) for report probe"
    probe_pod = executor.execute(
        f"kubectl get pods -n {NS} -o name | grep -E '^pod/{HELM_RELEASE}-[0-9]' | head -1 | cut -d/ -f2",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    assert probe_pod, "no hub pod available for exec"

    master_ip = standby_ip = ""
    master_body = standby_body = ""
    for _ in range(6):
        master_ip = standby_ip = ""
        master_body = standby_body = ""
        for ip in _hub_ready_ips(executor):
            r = executor.execute(
                f"kubectl exec -n {NS} {probe_pod} -- sh -c "
                f"\"curl -sk -w '\\n%{{http_code}}' --max-time 5 -X POST "
                f"https://{ip}:8080/internal/coordination/report "
                f"-H 'Content-Type: application/json' "
                f"-d '{{\\\"podIP\\\":\\\"{ip}\\\",\\\"clusterID\\\":\\\"{cluster_id}\\\"}}'\"",
                timeout=KUBECTL_TIMEOUT,
            )
            out = r.stdout.strip()
            if not out or "\n" not in out:
                continue
            body, code = out.rsplit("\n", 1)
            if code == "200" and not master_ip:
                master_ip, master_body = ip, body
            elif code == "409" and not standby_ip:
                standby_ip, standby_body = ip, body
        if master_ip and standby_ip:
            break
        time.sleep(3.0)

    assert master_ip and standby_ip, (
        f"did not observe master(200) and standby(409) simultaneously: "
        f"master={master_ip!r} standby={standby_ip!r}"
    )
    assert "shards" in master_body and "mappingEpoch" in master_body, (
        f"master report body lacks shards/mappingEpoch: {master_body[:160]}"
    )
    assert '"master"' in standby_body, f"standby report body lacks master redirect: {standby_body[:160]}"


def test_stale_pending_pipeline_run_marked_failed_by_sweep(
    coord: dict[str, Any],
) -> None:
    """sweep 超时回收：注入过期（1 小时前创建、timeout=1s）的 Pending run，
    临时调小 RUN_SWEEP_INTERVAL 后在窗口内被标记 Failed；测完撤销临时 env。"""
    executor: SSHExecutor = coord["executor"]
    pg_pod, target = coord["pg_pod"], coord["target"]

    tid = _psql(executor, pg_pod, f"select id from targets where name='{target}' limit 1;")
    assert tid, f"target id not found for {target}"

    r = executor.execute(
        f"kubectl set env deploy/{HELM_RELEASE} -n {NS} RUN_SWEEP_INTERVAL={SWEEP_INTERVAL}",
        timeout=KUBECTL_TIMEOUT,
    )
    assert r.exit_code == 0, f"set RUN_SWEEP_INTERVAL failed: {r.stderr}"
    try:
        assert _wait_hub_ready(executor, 2), "hub not ready after RUN_SWEEP_INTERVAL rollout"
        _psql(
            executor, pg_pod,
            "insert into pipeline_runs (pipeline_id,target_id,cr_name,cr_namespace,phase,"
            "timeout_seconds,created_at) values (gen_random_uuid(),"
            f"'{tid}','{DATA_PREFIX}sweep','sdp-run','Pending',1,now()-interval '1 hour');",
        )
        deadline = time.monotonic() + SWEEP_TIMEOUT
        phase = ""
        while time.monotonic() < deadline:
            phase = _psql(
                executor, pg_pod,
                f"select phase||'/'||coalesce(message,'') from pipeline_runs where cr_name='{DATA_PREFIX}sweep';",
            )
            if "Failed" in phase:
                break
            time.sleep(READY_POLL_STEP)
        assert "Failed" in phase, (
            f"stale pending run not marked Failed within {SWEEP_TIMEOUT}s: last={phase!r}"
        )
    finally:
        _cleanup_data(executor, pg_pod)
