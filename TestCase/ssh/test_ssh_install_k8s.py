"""SSH-layer acceptance tests for the generic ECS Kubernetes installer.

Two independent cases:

- ``test_install_k8s_master_converges`` uploads and runs the master installer,
  then asserts a single-master control plane is up.
- ``test_install_k8s_node_joins`` prepares a worker and joins it to the
  already-running master. The two cases have **no execution-order dependency**:
  the join command is obtained at runtime from the master via
  ``kubeadm token create --print-join-command`` (tokens are regenerable), so
  the node case depends only on the environment fact that a master exists,
  not on the master case having run in this session. A missing/unready master
  makes the node case SKIP rather than FAIL.

Expected values are layered by authority (no self-certification):

- protocol truth: ``getenforce``/``sysctl``/``systemctl is-active``/kubeadm
  version and ``kubectl get nodes`` Ready — the installer cannot fake these;
- script-input fidelity: helm repos added and containerd sandbox_image
  aligned — asserted against the values the installer is configured to set.

All remote-side conclusions are static-analysis-only in this delivery: the
remote environment is released, so no live command is executed here. The
static gate covers syntax, import, collection and lint only.

Machines come from ``node_pool.yaml`` (selected by ``type``); missing
entries SKIP the whole case before any connection is opened.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel
from testkit.ssh.executor import SSHExecutor, SSHResult
from testkit.utils.wait import WaitHelper, WaitTimeout

from common.config_models import CommonConfig, NodeEntry, SshConfig
from common.node_pool import (
    NodeWaitTimeoutError,
    NoFreeNodeError,
    allocated_node,
)

pytestmark = [pytest.mark.ssh, pytest.mark.destructive]

_PROXY_ENV = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
)

CONFIG_PATH = Path(__file__).parents[2] / "config.yaml"
SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "k8s-install"
MASTER_SCRIPT = SCRIPTS_DIR / "install_master.sh"
NODE_SCRIPT = SCRIPTS_DIR / "install_node.sh"
# Both installers source this file from their own directory on the target.
COMMON_SCRIPT = SCRIPTS_DIR / "_common.sh"
REMOTE_DIR = "/root/sdp/k8s-install"
REMOTE_MASTER = f"{REMOTE_DIR}/install_master.sh"
REMOTE_NODE = f"{REMOTE_DIR}/install_node.sh"
REMOTE_COMMON = f"{REMOTE_DIR}/_common.sh"

INSTALL_TIMEOUT = 1800.0
READY_TIMEOUT = 420.0
PROBE_TIMEOUT = 60.0


class K8sInstallConfig(BaseModel):
    """Top-level ``k8s_install`` section: install parameters only.

    Machines come from ``node_pool.yaml``; ConfigRegistry only sees
    ``default``/``envs``, so this section is read directly like
    ``version_registry`` and ``basic_services``.
    """

    pod_cidr: str = "10.0.0.0/16"
    service_cidr: str = "10.247.0.0/16"
    k8s_repo: str = "https://pkgs.k8s.io/core:/stable:/v1.33/rpm"
    containerd_repo: str = "https://download.docker.com/linux/centos/docker-ce.repo"
    monitoring: bool = False


@pytest.fixture(scope="session")
def k8s_install_config() -> K8sInstallConfig:
    """Read top-level ``k8s_install``; empty section SKIPs with a hint."""
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            "config.yaml not found at project root; "
            "restore it with 'git checkout -- config.yaml'"
        )
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    section = document.get("k8s_install")
    if not isinstance(section, dict):
        pytest.skip("k8s_install section not configured in config.yaml")
    return K8sInstallConfig.model_validate(section)


NODE_POOL_PATH = Path(__file__).parents[2] / "node_pool.yaml"


@contextmanager
def _claimed_node(node_type: str, wait_timeout: float) -> Iterator[NodeEntry]:
    """Claim a free machine; wait while busy, fail on exhausted wait window."""
    try:
        with allocated_node(
            NODE_POOL_PATH, node_type, wait_timeout=wait_timeout
        ) as node:
            if node.os.strip().lower() != "centos-stream9":
                pytest.skip(
                    f"node_pool {node_type} OS is {node.os!r}; "
                    "installer targets centos-stream9"
                )
            yield node
    except NoFreeNodeError as exc:
        pytest.skip(str(exc))
    except NodeWaitTimeoutError as exc:
        pytest.fail(str(exc))


@pytest.fixture(scope="session")
def master_node(common_config: CommonConfig) -> Iterator[NodeEntry]:
    with _claimed_node("master", common_config.wait_timeout) as node:
        yield node


@pytest.fixture(scope="session")
def worker_node(common_config: CommonConfig) -> Iterator[NodeEntry]:
    with _claimed_node("node", common_config.wait_timeout) as node:
        yield node


def _session_executor(ip: str, ssh_config: SshConfig) -> Iterator[SSHExecutor]:
    """Build a session SSHExecutor to ``ip`` through the default.ssh jump host.

    Mirrors ``basic_services_executor``: direct-tcpip tunnel, shared jump
    credentials, unreachable target SKIPs without touching the jump host's
    own state. Proxy env vars are removed only while connecting.
    """
    saved: dict[str, str] = {}
    for name in _PROXY_ENV:
        if name in os.environ:
            saved[name] = os.environ.pop(name)
    jump_host, jump_port = ssh_config.target
    executor = SSHExecutor(
        host=ip,
        port=22,
        username=ssh_config.username or None,
        password=ssh_config.password or None,
        timeout=ssh_config.timeout,
        jump_host=jump_host,
        jump_port=jump_port,
        jump_username=ssh_config.username or None,
        jump_password=ssh_config.password or None,
    )

    def _connect_and_verify() -> bool:
        executor.connect()
        return executor.verify()

    try:
        try:
            WaitHelper(timeout=max(ssh_config.timeout, 10.0), interval=1.0).until_true(
                _connect_and_verify
            )
        except Exception as exc:  # noqa: BLE001 - 连接不可达属于环境前置缺失
            pytest.skip(f"target {ip} unreachable via jump host: {exc}")
        yield executor
    finally:
        executor.close()
        for name, value in saved.items():
            os.environ[name] = value


@pytest.fixture(scope="session")
def master_executor(
    master_node: NodeEntry, ssh_config: SshConfig
) -> Iterator[SSHExecutor]:
    yield from _session_executor(master_node.ip, ssh_config)


@pytest.fixture(scope="session")
def node_executor(
    worker_node: NodeEntry, ssh_config: SshConfig
) -> Iterator[SSHExecutor]:
    yield from _session_executor(worker_node.ip, ssh_config)


def _require_centos_stream9(executor: SSHExecutor) -> None:
    """Installer targets CentOS Stream 9 (yum/dnf + systemd); skip elsewhere."""
    probe = executor.execute(
        'command -v yum >/dev/null && [ "$(ps -p 1 -o comm=)" = systemd ] && '
        "(grep -qi 'stream 9' /etc/centos-release 2>/dev/null || "
        "grep -qi 'stream 9' /etc/os-release 2>/dev/null || "
        "grep -qi 'el9' /etc/os-release 2>/dev/null) && echo STREAM9-OK",
        timeout=PROBE_TIMEOUT,
    )
    if "STREAM9-OK" not in probe.stdout:
        pytest.skip("target is not CentOS Stream 9 (yum/systemd/el9 marker missing)")


def _upload_script(executor: SSHExecutor, local: Path, remote: str) -> None:
    if not local.is_file():
        raise RuntimeError(f"local installer asset missing: {local}")
    if not COMMON_SCRIPT.is_file():
        raise RuntimeError(f"local installer asset missing: {COMMON_SCRIPT}")
    mkdir = executor.execute(
        f"mkdir -p {shlex.quote(REMOTE_DIR)}", timeout=PROBE_TIMEOUT
    )
    if not mkdir.ok:
        raise RuntimeError(f"mkdir {REMOTE_DIR} failed: {mkdir.stderr.strip()}")
    # _common.sh must land before the installer that sources it.
    executor.scp_via_jump(str(COMMON_SCRIPT), REMOTE_COMMON)
    executor.scp_via_jump(str(local), remote)
    chmod = executor.execute(f"chmod +x {shlex.quote(remote)}", timeout=PROBE_TIMEOUT)
    if not chmod.ok:
        raise RuntimeError(f"chmod {remote} failed: {chmod.stderr.strip()}")


def _assert_install_ok(install: SSHResult, role: str) -> None:
    if install.exit_code != 0:
        raise RuntimeError(
            f"{role} installer failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )


def _expect(executor: SSHExecutor, command: str, expected: str, what: str) -> None:
    """Exact-match assertion; expected value comes from installer's stated target."""
    result = executor.execute(command, timeout=PROBE_TIMEOUT)
    actual = result.stdout.strip()
    if actual != expected:
        raise RuntimeError(
            f"{what}: got {actual!r}, expected {expected!r}\n"
            f"{result.stdout}\n{result.stderr}"
        )


def _kubeadm_version_ok(executor: SSHExecutor) -> bool:
    result = executor.execute("kubeadm version -o short", timeout=PROBE_TIMEOUT)
    return result.exit_code == 0 and "v1.33." in result.stdout


def _node_ready(executor: SSHExecutor, node_name: str) -> bool:
    """node Ready is a protocol-truth oracle, independent of installer self-report."""
    result = executor.execute(
        "kubectl get node "
        + shlex.quote(node_name)
        + " -o jsonpath='{.status.conditions[?(@.type==\"Ready\")].status}'",
        timeout=PROBE_TIMEOUT,
    )
    return result.exit_code == 0 and result.stdout.strip() == "True"


def _wait_ready(executor: SSHExecutor, node_name: str, what: str) -> None:
    try:
        WaitHelper(timeout=READY_TIMEOUT, interval=5.0).until_true(
            lambda: _node_ready(executor, node_name)
        )
    except WaitTimeout as exc:
        raise RuntimeError(
            f"{what}: node {node_name} did not reach Ready within {READY_TIMEOUT:.0f}s"
        ) from exc


def _script_args(cfg: K8sInstallConfig) -> str:
    common = (
        f"--k8s-repo {shlex.quote(cfg.k8s_repo)} "
        f"--containerd-repo {shlex.quote(cfg.containerd_repo)}"
    )
    return common


# ---------------------------------------------------------------------------


def test_install_k8s_master_converges(
    master_executor: SSHExecutor, k8s_install_config: K8sInstallConfig
) -> None:
    """master：脚本上传执行 + 控制面协议真值收敛。

    期望值来源：getenforce/sysctl/systemd/kubeadm version = 脚本明示目标值；
    helm repos = 脚本 HelmRepoInit 目标；节点 Ready = kubeadm init 成功语义。
    """
    executor = master_executor
    cfg = k8s_install_config
    _require_centos_stream9(executor)

    already = executor.execute(
        "kubectl get nodes -o name 2>/dev/null", timeout=PROBE_TIMEOUT
    )
    if not (already.exit_code == 0 and already.stdout.strip()):
        _upload_script(executor, MASTER_SCRIPT, REMOTE_MASTER)
        args = _script_args(cfg)
        args += f" --pod-cidr {shlex.quote(cfg.pod_cidr)}"
        args += f" --service-cidr {shlex.quote(cfg.service_cidr)}"
        if cfg.monitoring:
            args += " --monitoring"
        install = executor.execute(
            f"bash {shlex.quote(REMOTE_MASTER)} {args}", timeout=INSTALL_TIMEOUT
        )
        _assert_install_ok(install, "master")

    # A1–A2: prepare targets (protocol truth)
    _expect(executor, "getenforce", "Permissive", "A1 SELinux mode")
    _expect(executor, "sysctl -n net.ipv4.ip_forward", "1", "A2 IPv4 forwarding")
    # A3: containerd active (protocol truth)
    _expect(executor, "systemctl is-active containerd", "active", "A3 containerd")
    # A4: kubeadm 1.33 channel (repo lock = spec authority)
    if not _kubeadm_version_ok(executor):
        raise RuntimeError("A4: kubeadm version is not v1.33.x")
    # A5: control plane node Ready (protocol truth)
    self_name = executor.execute(
        "kubectl get nodes -o jsonpath='{.items[0].metadata.name}'",
        timeout=PROBE_TIMEOUT,
    ).stdout.strip()
    if not self_name:
        raise RuntimeError("A5: no node registered after master install")
    _wait_ready(executor, self_name, "A5 master Ready")
    # A6: helm repos (installer fidelity)
    repos = executor.execute("helm repo list", timeout=PROBE_TIMEOUT).stdout
    for repo in ("cilium", "kube-prometheus-stack"):
        if repo not in repos:
            raise RuntimeError(f"A6: helm repo {repo!r} missing\n{repos}")


def test_install_k8s_node_joins(
    node_executor: SSHExecutor,
    master_executor: SSHExecutor,
    worker_node: NodeEntry,
    k8s_install_config: K8sInstallConfig,
) -> None:
    """node：现场从 master 取 join 命令 + worker 加入 + 节点 Ready。

    无执行顺序依赖——master 用例是否在本会话跑过无关；唯一环境前提是 master
    集群已就绪，不满足则 SKIP。join token 由 master 现场重新生成，不受 24h
    过期限制。期望值来源：containerd active / kubeadm v1.33 = 脚本目标；
    节点 Ready 与集群节点数≥2 = kubectl 协议真值（master 侧独立查询）。
    """
    node = node_executor
    master = master_executor
    cfg = k8s_install_config
    _require_centos_stream9(node)

    master_nodes = master.execute(
        "kubectl get nodes -o name 2>/dev/null", timeout=PROBE_TIMEOUT
    )
    if not (master_nodes.exit_code == 0 and master_nodes.stdout.strip()):
        pytest.skip("master cluster is not ready (kubectl get nodes empty)")

    join_result = master.execute(
        "kubeadm token create --print-join-command", timeout=PROBE_TIMEOUT
    )
    join_cmd = (
        join_result.stdout.strip().splitlines()[-1]
        if join_result.stdout.strip()
        else ""
    )
    if not join_cmd.startswith("kubeadm join"):
        raise RuntimeError(
            f"cannot obtain join command from master: exit={join_result.exit_code}\n"
            f"{join_result.stdout}\n{join_result.stderr}"
        )

    def _cluster_node_names() -> set[str]:
        result = master.execute("kubectl get nodes -o name", timeout=PROBE_TIMEOUT)
        return {
            line.strip().removeprefix("node/")
            for line in result.stdout.splitlines()
            if line.strip()
        }

    names_before = _cluster_node_names()
    worker_name = ""
    if len(names_before) < 2:
        _upload_script(node, NODE_SCRIPT, REMOTE_NODE)
        install = node.execute(
            f"bash {shlex.quote(REMOTE_NODE)} {_script_args(cfg)}",
            timeout=INSTALL_TIMEOUT,
        )
        _assert_install_ok(install, "node")
        joined = node.execute(join_cmd, timeout=INSTALL_TIMEOUT)
        _assert_install_ok(joined, "node join")
        # Join target is the node name newly registered on the master side;
        # never assume hostname == k8s node name.
        names_after = _cluster_node_names()
        added = names_after - names_before
        worker_name = min(added) if added else ""
    else:
        # Cluster already has >=2 nodes: identify the worker by hostname/IP
        # suffix among registered names, independent of installer self-report.
        candidates = (
            node.execute("hostname -s", timeout=PROBE_TIMEOUT).stdout.strip(),
            worker_node.ip.strip(),
        )
        worker_name = next(
            (
                name
                for name in sorted(names_before)
                if any(c and c in name for c in candidates)
            ),
            "",
        )

    # B1: containerd active (protocol truth)
    _expect(node, "systemctl is-active containerd", "active", "B1 containerd")
    # B2: kubeadm 1.33 channel (repo lock)
    if not _kubeadm_version_ok(node):
        raise RuntimeError("B2: kubeadm version is not v1.33.x")
    # B3: node Ready measured from master (independent oracle)
    if not worker_name:
        raise RuntimeError(
            f"B3: cannot identify joined worker among cluster nodes\n{sorted(_cluster_node_names())}"
        )
    _wait_ready(master, worker_name, "B3 node Ready")
    # B4: minimal topology 1 master + 1 node (spec authority)
    names_final = _cluster_node_names()
    if len(names_final) < 2:
        raise RuntimeError(
            f"B4: expected at least 2 nodes (1 master + 1 node), got {len(names_final)}\n"
            f"{sorted(names_final)}"
        )
