"""Business S5: artifact bytes actually persisted in the hub filesystem store.

Design truth: ``docs/design/ssh/test_ssh_business_artifact_state.md``.

Contract truth (verified 2026-12-09):
- Artifact store default driver is ``filesystem`` (hub config.go:374; the
  platform ships no object store), root = ``ARTIFACT_STORE_LOCAL_ROOT``
  (hub chart values.yaml ``localRoot: /data/artifacts``, mounted on a PVC).
  Objects land at ``<localRoot>/<storageKey>`` (storage/local.go Put via
  filepath.Join(l.root, key)).
- Upload path: ``PUT /runs/:id/artifacts/:name`` (two-phase, same endpoint the
  runner is supposed to call — see S1 design doc / gap N9: the runner does not
  collect ``produces`` yet, so this case drives the upload endpoint directly).
- Runner reflux runs on the deploy node; hub API is reached through the jump
  host tunnel on a dedicated port (8445 — api suite owns 8443, rollout suite
  8444, full regression runs both in one process).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import requests
from testkit.ssh.executor import SSHExecutor
from testkit.utils.wait import WaitHelper, WaitTimeout

from common.build_package import build_package_args
from common.clients import HubClient
from common.config_models import ApiConfig, SshConfig

pytestmark = [pytest.mark.ssh, pytest.mark.requires_cloud]

SDP_NS = "sdp-workflow"  # 与 test_ssh_alert_rules.py 同真源
HUB_TUNNEL_LISTEN_PORT = 8445
ARTIFACT_LOCAL_ROOT = "/data/artifacts"  # hub chart values.yaml localRoot（真源）
RUN_POLL_INTERVAL = 5.0
RUN_TERMINAL_TIMEOUT = 150.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")

UPLOAD_BODY = b"s5-artifact-disk-payload-" + uuid.uuid4().hex.encode()
UPLOAD_NAME = "s5-probe.bin"


@pytest.fixture(scope="module")
def artifact_hub_client(
    api_config: ApiConfig, ssh_config: SshConfig
) -> Iterator[HubClient]:
    """跳板机隧道上的 HubClient（独立端口 8445；与 api/rollout 套件不冲突）。"""
    from urllib.parse import urlparse

    from common.api_tunnel import ApiTunnel

    parsed = urlparse(api_config.api_base_url)
    assert parsed.hostname, f"api_base_url has no hostname: {api_config.api_base_url}"
    tunnel = ApiTunnel(
        ssh_config,
        remote_host=parsed.hostname,
        listen_port=HUB_TUNNEL_LISTEN_PORT,
        remote_port=443,
    )
    tunnel.start()
    original = api_config.api_base_url
    api_config.api_base_url = (
        f"{parsed.scheme}://{parsed.hostname}:{HUB_TUNNEL_LISTEN_PORT}"
        f"{parsed.path.rstrip('/')}"
    )
    # 隧道后必须显式 login（api_base_url 已换 8445，与 rollout 套件同型；
    # 不 login 则 HubClient 无 token，任何请求 401）。
    client = HubClient(api_config)
    client.login()
    try:
        yield client
    finally:
        api_config.api_base_url = original
        tunnel.stop()


@pytest.fixture(scope="module")
def artifact_run(
    artifact_hub_client: HubClient,
) -> Iterator[dict[str, Any]]:
    """上传锚点 run：pipeline(kind=build)+task+trigger（不必终态，run 存在即可上传）。"""

    hub = artifact_hub_client
    # GET /components 全局列表不存在（真源：console 也走 /services/:id/components）；
    # GET /orgs 是 L1 管理端点（普通身份 401）。组件锚点全链自建（与 rollout
    # 套件 _build_release_tree 同型）：org → service-group → service → component。
    org = hub.create(
        "/orgs",
        {
            "name": f"E2E制品落盘{uuid.uuid4().hex[:8]}",
            "slug": f"e2e-s5-{uuid.uuid4().hex[:8]}",
        },
    )
    assert org.get("id"), f"S5 org create returned no data.id: {org}"
    grp = hub.create(
        "/service-groups",
        {"name": "E2E制品落盘服务群", "orgId": org["id"]},
    )
    assert grp.get("id"), f"S5 service-group create returned no data.id: {grp}"
    svc = hub.create(
        "/services",
        {
            "serviceGroupId": grp["id"],
            "key": f"e2e-s5-svc-{uuid.uuid4().hex[:8]}",
            "name": "E2E制品落盘服务",
        },
    )
    assert svc.get("id"), f"S5 service create returned no data.id: {svc}"
    comp = hub.create(
        "/components",
        {
            "serviceId": svc["id"],
            "key": f"e2e-s5-comp-{uuid.uuid4().hex[:8]}",
            "name": "E2E制品落盘组件",
            "repoUrl": "https://example.com/e2e-s5.git",
            "defaultBranch": "main",
        },
    )
    assert comp.get("id"), f"S5 component create returned no data.id: {comp}"
    comp_id = comp["id"]
    # 触发 run 须指定环境；凭据复用部署脚本注册的 kind-local-kubeconfig。
    creds = hub.get("/credentials", params={"page": 1, "pageSize": 100})
    kube_cred = next(
        (c for c in creds.get("items") or [] if c.get("type") == "kubeconfig"), None
    )
    if kube_cred is None:
        pytest.skip("S5 needs >=1 kubeconfig credential to trigger a run")
    env = hub.create(
        "/environments",
        {
            "componentId": comp_id,
            "key": f"e2e-s5-env-{uuid.uuid4().hex[:8]}",
            "name": "E2E制品落盘环境",
            "type": "test",
            "access": "kubeconfig",
            "accessConfig": {"kubeSource": "ref", "kubeCredRef": kube_cred["id"]},
            "namespace": "e2e-s5",
        },
    )
    assert env.get("id"), f"S5 environment create returned no data.id: {env}"

    pipe = hub.create(
        "/pipelines",
        {
            "componentId": comp_id,
            "name": f"E2E制品落盘流水线{uuid.uuid4().hex[:8]}",
            "kind": "build",
        },
    )
    assert pipe.get("id"), "S5 pipeline create returned no data.id"
    stage = task = None
    try:
        stage = hub.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "artifact-stage",
                "sequence": 1,
            },
        )
        assert stage.get("id"), "S5 stage create returned no data.id"
        task = hub.create(
            f"/stages/{stage['id']}/tasks",
            {
                "name": "noop",
                "type": "Build",
                "image": "busybox",
                "command": ["sh"],
                "args": build_package_args("s5-noop"),
                "displayOrder": 1,
                "timeoutSeconds": 300,
            },
        )
        assert task.get("id"), f"S5 task create returned no data.id: {task}"
        page = hub.create(
            f"/pipelines/{pipe['id']}/runs", {"environmentId": env["id"]}
        )
        runs = page if isinstance(page, list) else (page or [])
        assert runs, "S5 trigger returned empty run list"
        run_id = runs[0]["id"]

        def _dispatched() -> bool:
            phase = hub.get(f"/runs/{run_id}").get("phase")
            return phase not in ("Pending",) or phase in TERMINAL_PHASES

        try:
            WaitHelper(
                timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL
            ).until_true(_dispatched)
        except WaitTimeout:
            # WaitHelper swallows transient errors while polling, so a timeout
            # alone cannot tell "runner offline" from "hub broken". Re-probe once
            # and classify on what the hub says now (#17):
            #   - network unreachable        -> environment, SKIP
            #   - hub 5xx / non-200          -> defect, FAIL
            #   - reachable, still Pending   -> runner offline, SKIP
            #   - reachable, moved on        -> predicate is wrong, FAIL
            try:
                phase = hub.get(f"/runs/{run_id}").get("phase")
            except requests.RequestException as exc:
                pytest.skip(f"S5 hub unreachable: {exc}")
            if phase == "Pending":
                pytest.skip("S5 run stayed Pending: runner offline")
            raise AssertionError(
                f"S5 run phase is {phase!r} but _dispatched never returned true"
            )
        yield {"id": run_id, "pipeline_id": pipe["id"]}
    finally:
        for path in (
            f"/tasks/{task['id']}" if task else None,
            f"/stages/{stage['id']}" if stage else None,
        ):
            if path:
                try:
                    hub.delete(path)
                except RuntimeError as exc:
                    print(f"[cleanup] {path} delete tolerated failure: {exc}")
        try:
            hub.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 pipeline delete tolerated failure: {exc}")
        try:
            hub.delete(f"/environments/{env['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 environment delete tolerated failure: {exc}")
        try:
            hub.delete(f"/components/{comp_id}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 component delete tolerated failure: {exc}")
        try:
            hub.delete(f"/services/{svc['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 service delete tolerated failure: {exc}")
        try:
            hub.delete(f"/service-groups/{grp['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 service-group delete tolerated failure: {exc}")
        try:
            hub.delete(f"/orgs/{org['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] S5 org delete tolerated failure: {exc}")


def _hub_pod_name(ex: SSHExecutor) -> str:
    out = ex.execute(
        f"kubectl get pods -n {SDP_NS} --no-headers "
        f"-o custom-columns=':metadata.name,:status.phase'",
        timeout=30,
    )
    for line in (out.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("hub") and parts[1] == "Running":
            return parts[0]
    raise AssertionError(
        f"no Running hub pod in ns {SDP_NS} (got: {out.stdout!r} stderr: {out.stderr!r})"
    )


@pytest.mark.mutating
def test_uploaded_artifact_bytes_persist_in_hub_filesystem_store(
    deploy_ssh_executor: SSHExecutor,
    artifact_hub_client: HubClient,
    artifact_run: dict[str, Any],
) -> None:
    """制品落盘：上传字节 → hub 行登记 → PVC 上 <localRoot>/<storageKey> 存在且
    字节数与登记行一致（S1 验 API 闭环，本用例验磁盘真身——闭环的最后一格）。
    """
    hub = artifact_hub_client
    run_id = artifact_run["id"]

    uploaded = hub.request(
        "PUT",
        f"/runs/{run_id}/artifacts/{UPLOAD_NAME}",
        data=UPLOAD_BODY,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, (
        f"S5 artifact upload failed: HTTP {uploaded.status_code} "
        f"(body: {uploaded.text[:200]})"
    )
    row = uploaded.json().get("data") or {}
    artifact_id = row.get("id")
    storage_key = row.get("storageKey")
    size_bytes = row.get("sizeBytes")
    try:
        assert artifact_id and storage_key, f"upload row missing id/storageKey: {row}"
        assert size_bytes == len(UPLOAD_BODY), (
            f"registered sizeBytes={size_bytes!r} != uploaded {len(UPLOAD_BODY)}"
        )

        pod = _hub_pod_name(deploy_ssh_executor)
        # 磁盘真身断言只在共享卷形态下成立：pvcEnabled=false 时 filesystem
        # store 写容器本地 fs，hub 多副本下字节散落在单个副本（2026-12-09
        # 拍板：制品持久化验收待 driver=s3 接 OBS）。PVC 不在位 → SKIP。
        pvc_probe = deploy_ssh_executor.execute(
            f"kubectl get pvc hub-artifacts -n {SDP_NS} -o name",
            timeout=30,
        )
        if pvc_probe.exit_code != 0:
            pytest.skip(
                "no hub artifacts PVC (artifact.pvcEnabled=false): filesystem "
                "store is per-replica local disk; disk-persistence assertion "
                "needs a shared volume or the s3 driver"
            )
        stat = deploy_ssh_executor.execute(
            f"kubectl exec -n {SDP_NS} {pod} -- wc -c "
            f"'{ARTIFACT_LOCAL_ROOT}/{storage_key}'",
            timeout=30,
        )
        assert stat.exit_code == 0, (
            f"artifact file missing on hub PVC: "
            f"{ARTIFACT_LOCAL_ROOT}/{storage_key} (stderr: {stat.stderr[:200]})"
        )
        disk_bytes = int((stat.stdout or "0 0").split()[0])
        assert disk_bytes == len(UPLOAD_BODY), (
            f"disk bytes {disk_bytes} != uploaded {len(UPLOAD_BODY)} "
            f"(storageKey={storage_key})"
        )

        hub.delete(f"/artifacts/{artifact_id}")
        artifact_id = None  # 已删，finally 不重复
        gone = deploy_ssh_executor.execute(
            f"kubectl exec -n {SDP_NS} {pod} -- ls "
            f"'{ARTIFACT_LOCAL_ROOT}/{storage_key}'",
            timeout=30,
        )
        assert gone.exit_code != 0, (
            f"artifact file survived delete on PVC: {storage_key}"
        )
    finally:
        if artifact_id:
            try:
                hub.delete(f"/artifacts/{artifact_id}")
            except RuntimeError as exc:
                print(
                    f"[cleanup] artifact {artifact_id} delete tolerated failure: {exc}"
                )
