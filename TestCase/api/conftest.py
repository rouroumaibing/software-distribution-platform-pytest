"""api-layer suite fixtures: jump-host tunnel + shared resource-tree chain.

用户环境裁定（2026-12-09）：本机无公网路径，hub API 只能经跳板机访问。本
conftest 为 api 层启用 SSH direct-tcpip 隧道（common/api_tunnel.py）：本地
127.0.0.1:8443 → 跳板机 → <api 域名>:443（跳板机侧 hosts 解析，零写死 IP），
api_base_url 覆盖为 :8443 形态——契约语义不变（Gateway API hostname 匹配
忽略端口），只修传输可达性。隧道断开/超时属于环境前提缺失 → SKIP 而非
假失败（与 conftest._ssh_session 的 SKIP 语义一致）。

启用开关：``SDP_E2E_API_TUNNEL=1``（未设置时维持 config.yaml 直连形态，不
影响 CI 或可达网络下的运行）。

共享资源树 fixture 链（e2e_org → e2e_service_group → e2e_service →
e2e_component → e2e_environment → e2e_pipeline → e2e_task → e2e_run）：
module 级、自造唯一数据、finally 逆序自清理。页面契约 smoke 与业务级联
用例共用同一份链语义（设计真源 docs/design/api/test_api_business_tree_cascade.md）。
"""

from __future__ import annotations

import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import pytest
from testkit.utils.wait import WaitHelper

from common.api_tunnel import ApiTunnel
from common.build_package import build_package_args
from common.clients import HubClient
from common.config_models import ApiConfig, SshConfig

TUNNEL_LISTEN_PORT = 8443
TUNNEL_REMOTE_PORT = 443

# 资源树链的 run 终态契约（随链上移共享；终态取值与 e2e-smoke live trace 一致）
RUN_TERMINAL_TIMEOUT = 150.0  # echo/busybox run: runner dispatch + pod execution
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="session")
def api_tunnel_enabled() -> bool:
    return os.environ.get("SDP_E2E_API_TUNNEL", "") == "1"


@pytest.fixture(scope="session", autouse=True)
def api_tunnel(
    api_tunnel_enabled: bool,
    ssh_config: SshConfig,
    api_config: ApiConfig,
) -> Iterator[ApiTunnel | None]:
    """隧道会话（SDP_E2E_API_TUNNEL=1 时启用）；未启用/不可达返回 None。

    autouse + session：先于根 conftest 的 hub_client 实例化，base_url 覆盖才
    能在其构建 HTTPClient 前生效。域名取自 config.yaml（api_config）——
    remote host 在跳板机侧经 hosts 解析，本模块与隧道都不写死任何环境地址。
    """
    if not api_tunnel_enabled:
        yield None
        return
    parsed = urlparse(api_config.api_base_url)
    if not parsed.hostname:
        pytest.skip(f"api_base_url has no hostname: {api_config.api_base_url}")
    try:
        tunnel = ApiTunnel(
            ssh_config,
            remote_host=parsed.hostname,
            listen_port=TUNNEL_LISTEN_PORT,
            remote_port=TUNNEL_REMOTE_PORT,
        )
        tunnel.start()
    except Exception as exc:  # noqa: BLE001 - 隧道不可达属环境前置缺失
        pytest.skip(f"api tunnel to jump host unavailable: {exc}")
    original = api_config.api_base_url
    api_config.api_base_url = (
        f"{parsed.scheme}://{parsed.hostname}:{TUNNEL_LISTEN_PORT}"
        f"{parsed.path.rstrip('/')}"
    )
    yield tunnel
    api_config.api_base_url = original
    tunnel.stop()


# ------------------------------------------------------------ 资源树 fixture 链（共享）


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
def e2e_service_group(hub_client: HubClient, e2e_org: dict) -> Iterator[dict[str, Any]]:
    grp = hub_client.create("/service-groups", {
        "name": "E2E页面契约服务群",
        "orgId": e2e_org["id"],
    })
    assert grp.get("id"), "service-group create returned no data.id"
    try:
        yield grp
    finally:
        try:
            hub_client.delete(f"/service-groups/{grp['id']}")
        except RuntimeError as exc:  # 下仍有服务时 409（环境性，非断言）
            print(f"[cleanup] service-group delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_service(hub_client: HubClient, e2e_service_group: dict) -> Iterator[dict]:
    svc = hub_client.create("/services", {
        "serviceGroupId": e2e_service_group["id"],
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


_KUBECONFIG_REUSE_NAME = "kind-local-kubeconfig"


def _local_kubeconfig_value() -> str:
    """宿主机 kubeconfig 原始 YAML，server 改写为 control-plane 节点 IP:6443。

    exec 容器内 127.0.0.1 指向容器自身，宿主机端口映射也不通；control-plane IP
    在 API server 证书 SAN 内，容器内可直接路由。提交原始 YAML 而非 Base64
    （hub Decrypt 对无加密前缀的值原样返回，Base64 文本会让 exec 解析失败）。
    """
    raw = subprocess.run(
        ["kubectl", "config", "view", "--raw", "--minify", "--flatten"],
        capture_output=True, text=True, check=True,
    ).stdout
    cp_ip = subprocess.run(
        ["kubectl", "get", "nodes", "-l", "node-role.kubernetes.io/control-plane",
         "-o", "jsonpath={.items[0].status.addresses[?(@.type==\"InternalIP\")].address}"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    if not raw.startswith("apiVersion:") or not cp_ip:
        pytest.skip("kubeconfig not extractable or control-plane IP not found")
    return re.sub(r"(server:\s*)https?://\S+", rf"\1https://{cp_ip[0]}:6443", raw)


@pytest.fixture(scope="module")
def e2e_kube_cred_id(hub_client: HubClient) -> Iterator[str]:
    """kubeconfig 凭据 id（POST /environments 的 accessConfig.kubeCredRef）。

    优先复用本机部署脚本注册的 kind-local-kubeconfig；没有则自建一条并在
    teardown 删除。取不到 kubeconfig 属环境前置缺失 → SKIP。
    """
    page = hub_client.get("/credentials", params={"page": 1, "pageSize": 100})
    for item in page.get("items") or []:
        if item.get("name") == _KUBECONFIG_REUSE_NAME:
            yield item["id"]
            return
    value = _local_kubeconfig_value()
    cred = hub_client.create("/credentials", {
        "name": f"e2e-kubeconfig-{uuid.uuid4().hex[:8]}",
        "type": "kubeconfig",
        "value": value,
    })
    assert cred.get("id"), "credential create returned no data.id"
    try:
        yield cred["id"]
    finally:
        try:
            hub_client.delete(f"/credentials/{cred['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] credential delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def e2e_environment(
    hub_client: HubClient, e2e_component: dict, e2e_kube_cred_id: str
) -> Iterator[dict]:
    env = hub_client.create("/environments", {
        "componentId": e2e_component["id"],
        "key": "e2e-page-env",
        "name": "E2E页面契约环境",
        "type": "test",
        "access": "kubeconfig",
        "accessConfig": {"kubeSource": "ref", "kubeCredRef": e2e_kube_cred_id},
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
        "name": "build-stage", "sequence": 1,
    })
    assert stage.get("id"), "stage create returned no data.id"
    task = hub_client.create(f"/stages/{stage['id']}/tasks", {
        "name": "echo-task", "type": "Build", "image": "busybox",
        "command": ["sh"], "args": build_package_args("e2e-page"),
        "displayOrder": 1,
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
    hub_client: HubClient,
    e2e_pipeline: dict,
    e2e_task: dict[str, Any],
    e2e_environment: dict,
) -> dict[str, Any]:
    """触发 run 并轮询到终态（真实派发 runner 执行）；run 列表契约：data 是数组取 [0].id。

    触发须指定环境（TriggerRequest.environmentId，hub#117）；轮询超时由
    WaitHelper 抛 WaitTimeout（用例失败即信号），不另设双钟。
    """
    page = hub_client.create(
        f"/pipelines/{e2e_pipeline['id']}/runs",
        {"environmentId": e2e_environment["id"]},
    )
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
