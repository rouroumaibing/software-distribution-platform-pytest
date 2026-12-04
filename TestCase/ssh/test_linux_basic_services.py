"""SSH-layer acceptance tests for the linux-basic-services installer.

Four services (yum/nfs/ntp/dns) are installed on a dedicated RedHat-family
test node via the sunk installer (``scripts/linux-basic-services/``, md5-copy
of the env-repo truth source); each test installs exactly one service
(``--service <name>``) and asserts both installer success and live service
behavior on the node. Installer reruns are idempotent (managed-mark cleanup
then reinstall), so tests stay order-independent.

Oracle independence (判定权独立): the installer's config is RENDERED at
runtime from ``envs.basic-services.basic_services`` — the single environment
authority — and never committed. Assertions are layered by authority:

- protocol truth (independent): systemd active / HTTP 200 / ntpdate answer /
  showmount export listing;
- spec authority: ``dns_domain`` must be a suffix of the platform entry host
  derived from ``web_base_url`` (detects config drift the installer can never
  see);
- measured reality: ``dns_map_ip`` must be a live platform entry address
  measured from the cluster's sdp-gateway status on the deploy node, and the
  yum repo advertise address must be a live IPv4 on the node (a fabricated
  placeholder FAILS here);
- installer fidelity: dnsmasq answers the managed domain with the rendered
  map_ip (wildcard covers the full entry host too).

Unconfigured fields (empty values) SKIP with hints — no invented defaults.

The target machine is reached through the default.ssh jump host with a
single configured address (``basic_services.node_ip``, SSHExecutor
direct-tcpip tunnel) — no separate SSH credentials. An empty ``node_ip``
skips the whole suite before any connection is opened (the deployment node
is never touched).

Evidence strategy: each remote command's full stdout/stderr is embedded in
the failure message (pytest captures it), sufficient for single-phase cases
without multi-stage resume journals.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse

import pytest
from testkit.ssh.executor import SSHExecutor, SSHResult
from testkit.utils.wait import WaitHelper, WaitTimeout

from common.config_models import BasicServicesConfig, CommonConfig, SshConfig

pytestmark = [pytest.mark.ssh, pytest.mark.mutating]

_PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy",
              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")

SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "linux-basic-services"
INSTALLER_NAME = "install_services.py"
REMOTE_DIR = "/root/sdp/basic-services"  # 独立测试节点自持路径（不经 node.remote_work）
REMOTE_CONFIG = f"{REMOTE_DIR}/config.yaml"  # 用例运行时渲染上传（非仓内文件）
VALIDATE_TIMEOUT = 60.0
INSTALL_TIMEOUT = 1800.0  # yum-server 含 ISO 拷贝 + createrepo，大 ISO 可达十分钟级
NTP_READY_TIMEOUT = 420.0  # undisciplined local clock 需 3~4 个 64s 轮询间隔才选出（实测 5~6 分钟），90s 不够
DNS_READY_TIMEOUT = 30.0  # 安装器重启 dnsmasq 后配置加载/监听就绪的短窗口


def _render_installer_config(cfg: BasicServicesConfig) -> str:
    """Render the installer's YAML config from its original-field section.

    ``default.basic_services`` carries the installer config.yaml's original
    fields verbatim (plus ``node_ip`` for the connection); the rendered file
    is a deployment input generated at runtime — never a committed artifact.
    """
    return (
        "yum:\n"
        f"  enable: {str(cfg.yum.enable).lower()}\n"
        f"  iso_path: {cfg.yum.iso_path}\n"
        f"  repo_dir: {cfg.yum.repo_dir}\n"
        "nfs:\n"
        f"  enable: {str(cfg.nfs.enable).lower()}\n"
        f"  data_path: {cfg.nfs.data_path}\n"
        f"  allow_net: {cfg.nfs.allow_net}\n"
        "ntp:\n"
        f"  enable: {str(cfg.ntp.enable).lower()}\n"
        "dns:\n"
        f"  enable: {str(cfg.dns.enable).lower()}\n"
        f"  domain: {cfg.dns.domain}\n"
        f"  map_ip: {cfg.dns.map_ip}\n"
    )


def _precheck_effective_config(
    cfg: BasicServicesConfig,
    common_config: CommonConfig | None = None,
    ssh_executor: SSHExecutor | None = None,
    timeout: float = 30.0,
) -> BasicServicesConfig:
    """安装前置检查：dns 的 domain/map_ip 允许不配置，从平台权威派生可行子集
    （config.yaml 原样不动；安装器 check_dns 对启用服务必填两参数）。

    派生权威——domain = web_base_url host（规格权威）；map_ip = 集群实测
    sdp-gateway 入口地址（实测现实；测量在部署节点 kubectl 侧，与配置输入
    路径分离）。common_config/ssh_executor 缺省（非 dns 用例的上传路径）时
    不派生；测量不可得（平台未部署/集群不可达）→ 渲染关闭 dns，dns 用例
    据此 SKIP。
    """
    needs = cfg.dns.enable and (
        not cfg.dns.domain.strip() or not cfg.dns.map_ip.strip()
    )
    if not needs or common_config is None or ssh_executor is None:
        return cfg
    entry_host = (urlparse(common_config.web_base_url).hostname or "").strip()
    entry_ips = _platform_entry_ips(ssh_executor, timeout)
    cfg = cfg.model_copy(deep=True)
    if not entry_host or not entry_ips:
        cfg.dns.enable = False  # 测量不可得 → 可行子集为空，dns 用例据此 SKIP
        return cfg
    if not cfg.dns.domain.strip():
        cfg.dns.domain = entry_host
    if not cfg.dns.map_ip.strip():
        cfg.dns.map_ip = min(entry_ips)
    return cfg


@pytest.fixture(scope="session")
def basic_services_executor(
    basic_services_config: BasicServicesConfig, ssh_config: SshConfig
) -> Iterator[SSHExecutor]:
    """目标测试机连接：经 default.ssh 跳板机隧道直达 node_ip（direct-tcpip）。

    连接信息只需一个 node_ip——认证凭据与跳板机共用同一套。node_ip 为空 =
    未登记测试机，SKIP（连跳板都不建立，部署节点零接触）。代理环境变量在
    建连期间摘除（跳板链路不走代理）。
    """
    node_ip = basic_services_config.node_ip.strip()
    if not node_ip:
        pytest.skip("basic_services.node_ip not configured in config.yaml")

    saved: dict[str, str] = {}
    for name in _PROXY_ENV:
        if name in os.environ:
            saved[name] = os.environ.pop(name)
    jump_host, jump_port = ssh_config.target
    executor = SSHExecutor(
        host=node_ip,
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
            pytest.skip(f"target node {node_ip} unreachable via jump host: {exc}")
        yield executor
    finally:
        executor.close()
        for name, value in saved.items():
            os.environ[name] = value


def _upload_installer(
    executor: SSHExecutor,
    cfg: BasicServicesConfig,
    timeout: float,
    common_config: CommonConfig | None = None,
    ssh_executor: SSHExecutor | None = None,
) -> BasicServicesConfig:
    """Upload installer + rendered config to the node; missing asset is a hard failure.

    渲染前经 ``_precheck_effective_config`` 做安装前置检查（yum 可行子集 +
    dns 权威派生）；dns 用例传入 common_config/ssh_executor 以启用集群测量，
    其余用例缺省（dns 未配置时渲染关闭，不被安装器 check_dns 连坐）。
    """
    installer = SCRIPTS_DIR / INSTALLER_NAME
    if not installer.is_file():
        raise RuntimeError(f"local installer asset missing: {installer}")
    mkdir = executor.execute(f"mkdir -p {shlex.quote(REMOTE_DIR)}", timeout=timeout)
    if not mkdir.ok:
        raise RuntimeError(f"mkdir {REMOTE_DIR} failed: {mkdir.stderr.strip()}")
    executor.scp_via_jump(str(installer), f"{REMOTE_DIR}/{INSTALLER_NAME}")
    effective = _precheck_effective_config(cfg, common_config, ssh_executor, timeout)
    write = executor.execute(
        f"cat > {REMOTE_CONFIG} <<'CFGEOF'\n{_render_installer_config(effective)}CFGEOF",
        timeout=timeout,
    )
    if not write.ok:
        raise RuntimeError(f"write rendered config failed: {write.stderr.strip()}")
    return effective


def _require_redhat_node(executor: SSHExecutor, timeout: float) -> None:
    """Installer targets RedHat family (systemd + yum); skip on anything else."""
    probe = executor.execute(
        "command -v yum >/dev/null && command -v systemctl >/dev/null && "
        "[ \"$(ps -p 1 -o comm=)\" = systemd ] && echo REDHAT-OK",
        timeout=timeout,
    )
    if "REDHAT-OK" not in probe.stdout:
        pytest.skip(
            "target node is not a RedHat-family host "
            "(yum/systemd missing or PID 1 is not systemd)"
        )


def _run_installer(
    executor: SSHExecutor, service: str, timeout: float
) -> SSHResult:
    """Validate config then install one service; raise with full output on failure."""
    validate = executor.execute(
        f"python3 {REMOTE_DIR}/{INSTALLER_NAME} "
        f"--config {REMOTE_CONFIG} --validate --service {shlex.quote(service)}",
        timeout=VALIDATE_TIMEOUT,
    )
    if validate.exit_code != 0:
        raise RuntimeError(
            f"installer config validation failed for {service}: "
            f"exit={validate.exit_code}\n{validate.stdout}\n{validate.stderr}"
        )
    return executor.execute(
        f"python3 {REMOTE_DIR}/{INSTALLER_NAME} "
        f"--config {REMOTE_CONFIG} --service {shlex.quote(service)}",
        timeout=timeout,
    )


def _assert_install_ok(install: SSHResult, service: str) -> None:
    if install.exit_code != 0:
        raise RuntimeError(
            f"{service} install failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )


def _node_ipv4s(executor: SSHExecutor, timeout: float) -> set[str]:
    """All live IPv4 addresses of the node (measured reality oracle)."""
    probe = executor.execute("hostname -I 2>/dev/null || ip -4 -o addr", timeout=timeout)
    ips: set[str] = set()
    for token in probe.stdout.replace("/", " ").replace(":", " ").split():
        parts = token.split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            ips.add(token)
    return ips


def _node_ip(executor: SSHExecutor, timeout: float) -> str:
    """Primary external IPv4 (default-route source); falls back to 127.0.0.1.

    显式取 ``src`` 的后继字段而非 ``$NF``：HCE 等内核的 route get 输出尾部
    带附加 token（如 ``uid 0``），按位置取末列会拿到非 IP 值。
    """
    probe = executor.execute(
        "ip route get 1.1.1.1 2>/dev/null "
        "| awk 'f==0 {for (i = 1; i < NF; i++) "
        "if ($i == \"src\") {print $(i + 1); f = 1}}' "
        "| grep -E '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$' | head -1",
        timeout=timeout,
    )
    ip = probe.stdout.strip().splitlines()[0] if probe.stdout.strip() else ""
    return ip or "127.0.0.1"


def _platform_entry_ips(executor: SSHExecutor, timeout: float) -> set[str]:
    """Live platform entry addresses measured from the cluster (reality oracle).

    Reads the sdp-gateway status on the deploy node (``kubectl`` with the
    cluster kubeconfig) and keeps IPAddress-typed entries. Measured on a
    separate path from the dns config input, so a drifted ``map_ip`` cannot
    self-certify. No gateway / unreachable cluster -> empty set (caller
    decides SKIP vs FAIL).
    """
    probe = executor.execute(
        "kubectl get gateway -n sdp-workflow -o jsonpath="
        "'{range .items[*]}{range .status.addresses[*]}{.type}={.value}"
        "{\"\\n\"}{end}{end}' 2>/dev/null || true",
        timeout=timeout,
    )
    ips: set[str] = set()
    for line in probe.stdout.splitlines():
        kind, _, value = line.strip().partition("=")
        if kind == "IPAddress" and value:
            ips.add(value)
    return ips


def _assert_service_active(
    executor: SSHExecutor, unit: str, timeout: float
) -> None:
    """Expected value source: deploy_* runs ``systemctl enable --now <unit>``."""
    probe = executor.execute(f"systemctl is-active {shlex.quote(unit)}", timeout=timeout)
    state = probe.stdout.strip()
    if state != "active":
        raise RuntimeError(
            f"systemd unit {unit} is {state!r}, expected active\n"
            f"{probe.stdout}\n{probe.stderr}"
        )


# ---------------------------------------------------------------------------


def test_yum_server_converges(
    basic_services_executor: SSHExecutor,
    basic_services_config: BasicServicesConfig,
) -> None:
    """yum-server：HTTP 仓库服务端对外可用（安装真源=scripts/linux-basic-services）。

    期望值来源分层——协议真值：httpd active、repomd.xml HTTP 200；实测现实：
    Base.repo 的对外地址必须是节点存活 IPv4（其他机器要能访问它，虚构地址
    在此 FAIL）。ISO 未登记（iso_path 空）SKIP 不假绿。安装器每次运行先关
    防火墙并迁移 /etc/yum.repos.d/*.repo 到 .bk（不恢复，由 Base.repo 接管）。
    """
    executor = basic_services_executor
    cfg = basic_services_config
    if not cfg.yum.enable:
        pytest.skip("basic_services.yum.enable is false in config.yaml")
    if not cfg.yum.iso_path:
        pytest.skip("basic_services.yum.iso_path not configured in config.yaml")
    timeout = 60.0
    _require_redhat_node(executor, timeout)
    iso_probe = executor.execute(
        f"[ -s {shlex.quote(cfg.yum.iso_path)} ] && echo ISO-OK", timeout
    )
    if "ISO-OK" not in iso_probe.stdout:
        pytest.skip(f"installer ISO not present on node: {cfg.yum.iso_path}")

    _upload_installer(executor, cfg, timeout)
    _assert_install_ok(_run_installer(executor, "yum", INSTALL_TIMEOUT), "yum")

    _assert_service_active(executor, "httpd", timeout)
    # Base.repo 产物解析对外地址（安装器写入的 advertise 持久化真源）
    repo_q = executor.execute(
        "grep -E '^baseurl=' /etc/yum.repos.d/Base.repo", timeout=timeout
    )
    line = repo_q.stdout.strip().splitlines()[0] if repo_q.stdout.strip() else ""
    if "/repo/" not in line:
        raise RuntimeError(f"Base.repo missing managed baseurl: {repo_q.stdout!r}")
    baseurl = line.removeprefix("baseurl=").strip().rstrip("/")
    host = urlparse(baseurl).hostname or ""
    live_ips = _node_ipv4s(executor, timeout)
    if host not in live_ips:
        raise RuntimeError(
            f"yum repo advertise address {host!r} is not a live node IPv4 "
            f"(measured: {sorted(live_ips)}); other machines could never reach it"
        )
    repomd = executor.execute(
        f"curl -fsS -o /dev/null -w '%{{http_code}}' {shlex.quote(baseurl)}"
        f"/repodata/repomd.xml",
        timeout=timeout,
    )
    if repomd.stdout.strip() != "200":
        raise RuntimeError(
            f"yum repo repomd.xml not reachable at {baseurl}: "
            f"http_code={repomd.stdout.strip()!r}\n{repomd.stderr}"
        )


def test_nfs_server_converges(
    basic_services_executor: SSHExecutor,
    basic_services_config: BasicServicesConfig,
) -> None:
    """nfs-server：导出目录可查询、服务双单元 active（安装真源同上）。

    期望值来源分层——实测现实：data_path 是节点上真实存在的目录；协议真值：
    rpcbind/nfs active、exportfs -v 含导出项、showmount -e localhost 列出。
    """
    executor = basic_services_executor
    cfg = basic_services_config
    timeout = 60.0
    if not cfg.nfs.enable:
        pytest.skip("basic_services.nfs.enable is false in config.yaml")
    data_path = cfg.nfs.data_path.strip()
    _require_redhat_node(executor, timeout)
    _upload_installer(executor, cfg, timeout)

    _assert_install_ok(_run_installer(executor, "nfs", INSTALL_TIMEOUT), "nfs")

    for unit in ("rpcbind", "nfs"):
        _assert_service_active(executor, unit, timeout)
    dir_probe = executor.execute(
        f"[ -d {shlex.quote(data_path)} ] && echo DIR-OK", timeout
    )
    if "DIR-OK" not in dir_probe.stdout:
        raise RuntimeError(f"exported data_path is not a directory on node: {data_path}")
    exportfs = executor.execute("exportfs -v", timeout=timeout)
    if data_path not in exportfs.stdout:
        raise RuntimeError(
            f"exportfs -v missing managed export {data_path}\n{exportfs.stdout}"
        )
    showmount = executor.execute("showmount -e localhost", timeout=timeout)
    if showmount.exit_code != 0 or data_path not in showmount.stdout:
        raise RuntimeError(
            f"showmount -e localhost failed or missing {data_path}: "
            f"exit={showmount.exit_code}\n{showmount.stdout}\n{showmount.stderr}"
        )


def test_ntp_server_converges(
    basic_services_executor: SSHExecutor,
    basic_services_config: BasicServicesConfig,
) -> None:
    """ntp-server：ntpd active 且服务端可应答（安装真源同上）。

    期望值来源：纯协议真值（ntpdate -q 可应答），无配置参与——天然的独立
    oracle。安装器自检失败仅告警，本用例以 90s 轮询窗口强化为硬断言
    （stratum 10 本地时钟启动初期可能短时不可用，窗口耗尽仍无应答即 FAIL）。
    """
    executor = basic_services_executor
    timeout = 60.0
    if not basic_services_config.ntp.enable:
        pytest.skip("basic_services.ntp.enable is false in config.yaml")
    _require_redhat_node(executor, timeout)
    _upload_installer(executor, basic_services_config, timeout)

    _assert_install_ok(_run_installer(executor, "ntp", INSTALL_TIMEOUT), "ntp")

    _assert_service_active(executor, "ntpd", timeout)
    node_ip = _node_ip(executor, timeout)

    def _ntp_responds() -> bool:
        probe = executor.execute(
            f"ntpdate -q {shlex.quote(node_ip)} 2>/dev/null", timeout=timeout
        )
        return probe.exit_code == 0

    try:
        WaitHelper(timeout=NTP_READY_TIMEOUT, interval=5.0).until_true(_ntp_responds)
    except WaitTimeout as exc:
        raise RuntimeError(
            f"ntp server {node_ip} did not answer ntpdate -q within "
            f"{NTP_READY_TIMEOUT}s (local clock stratum 10 never stabilized)"
        ) from exc


def test_dns_server_converges(
    basic_services_executor: SSHExecutor,
    basic_services_config: BasicServicesConfig,
    common_config: CommonConfig,
    ssh_executor: SSHExecutor,
) -> None:
    """dns-server：dnsmasq active 且托管域名端到端应答（安装真源同上）。

    domain/map_ip 允许不配置：预检查从平台权威派生（domain = web_base_url
    host 规格权威；map_ip = 集群实测 sdp-gateway 入口地址），配置零参数即可
    安装并测试；集群入口测量不可得 → SKIP（渲染可行子集为空）。期望值来源
    分层——显式登记的值承担全部断言（规格权威：domain ⊂ 入口 host 后缀；
    实测现实：map_ip ∈ 集群实测入口地址集，测量路径与输入路径分离，虚构/
    漂移占位值在此 FAIL）；fidelity：domain 与完整入口 host 都应答 map_ip
    （dnsmasq 通配子域语义）；协议真值：rcode=0。不依赖节点有无 dig——
    python3 原生 UDP 查询。
    """
    executor = basic_services_executor
    cfg = basic_services_config
    timeout = 60.0
    if not cfg.dns.enable:
        pytest.skip("basic_services.dns.enable is false in config.yaml")
    # 显式登记的值才承担规格权威/实测现实断言（派生值本就来自同一权威，
    # 断言退化恒真）；domain/map_ip 允许不配置——由预检查从平台权威派生
    explicit_domain = bool(cfg.dns.domain.strip())
    explicit_map_ip = bool(cfg.dns.map_ip.strip())
    # 规格权威断言（仅显式 domain）：平台入口 host 必须落在托管域内
    entry_host = (urlparse(common_config.web_base_url).hostname or "").strip()
    if explicit_domain:
        domain = cfg.dns.domain.strip()
        if not entry_host or (
            entry_host != domain and not entry_host.endswith(f".{domain}")
        ):
            raise RuntimeError(
                f"dns_domain {domain!r} is not a suffix of the platform entry host "
                f"{entry_host!r} (web_base_url); the DNS server would not resolve "
                "the platform entry — config drift"
            )
    _require_redhat_node(executor, timeout)
    rendered = _upload_installer(executor, cfg, timeout, common_config, ssh_executor)
    if not rendered.dns.enable:
        pytest.skip(
            "sdp-gateway status has no IPAddress (platform not deployed or "
            "cluster unreachable from the deploy node); dns feasible subset "
            "is empty"
        )
    domain = rendered.dns.domain.strip()
    map_ip = rendered.dns.map_ip.strip()

    _assert_install_ok(_run_installer(executor, "dns", INSTALL_TIMEOUT), "dns")

    _assert_service_active(executor, "dnsmasq", timeout)
    node_ip = _node_ip(executor, timeout)
    # 实测现实断言（仅显式 map_ip）：必须是集群侧平台入口真实地址（独立测自
    # sdp-gateway status，与 config 输入路径分离；虚构/漂移占位值在此暴露）
    if explicit_map_ip:
        entry_ips = _platform_entry_ips(ssh_executor, timeout)
        if not entry_ips:
            pytest.skip(
                "sdp-gateway status has no IPAddress (platform not deployed or "
                "cluster unreachable from the deploy node)"
            )
        if map_ip not in entry_ips:
            raise RuntimeError(
                f"dns.map_ip {map_ip!r} is not a live platform entry address "
                f"(measured from sdp-gateway status: {sorted(entry_ips)}); "
                "domain would resolve away from the platform"
            )
    # fidelity 断言：托管域与完整入口 host 都应答 map_ip（通配子域语义）；
    # 带就绪窗口——安装器重启 dnsmasq 后配置加载/监听就绪有短暂竞态
    probe_py = (
        "import socket,struct\n"
        f"server={node_ip!r}\n"
        f"expect={map_ip!r}\n"
        f"names={[domain, entry_host]!r}\n"
        "def query(name):\n"
        "    labels=b''.join(bytes([len(p)])+p.encode() for p in name.split('.'))+b'\\x00'\n"
        "    pkt=struct.pack('>HHHHHH',0x1234,0x0100,1,0,0,0)+labels+struct.pack('>HH',1,1)\n"
        "    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(5)\n"
        "    s.sendto(pkt,(server,53));r,_=s.recvfrom(512)\n"
        "    flags=struct.unpack('>H',r[2:4])[0]\n"
        "    assert flags&0x0F==0, 'DNS rcode %d' % (flags&0x0F)\n"
        "    ancount=struct.unpack('>H',r[6:8])[0]\n"
        "    i=12\n"
        "    while r[i]:\n"
        "        if r[i]&0xC0: i+=2; break\n"
        "        i+=r[i]+1\n"
        "    else:\n"
        "        i+=1\n"
        "    i+=4\n"
        "    answers=[]\n"
        "    for _ in range(ancount):\n"
        "        if r[i]&0xC0: i+=2\n"
        "        else:\n"
        "            while r[i]: i+=r[i]+1\n"
        "            i+=1\n"
        "        rtype,=struct.unpack('>H',r[i:i+2])\n"
        "        rdl,=struct.unpack('>H',r[i+8:i+10])\n"
        "        if rtype==1 and rdl==4:\n"
        "            answers.append('.'.join(str(b) for b in r[i+10:i+14]))\n"
        "        i+=10+rdl\n"
        "    return answers\n"
        "for name in names:\n"
        "    got=query(name)\n"
        "    assert expect in got, '%s -> %r, expected %r' % (name, got, expect)\n"
        "print('DNS-OK', names, '->', expect)\n"
    )
    dns_q = executor.execute(
        f"python3 - <<'DNSEOF'\n{probe_py}DNSEOF",
        timeout=timeout,
    )

    def _dns_answers() -> bool:
        nonlocal dns_q
        dns_q = executor.execute(
            f"python3 - <<'DNSEOF'\n{probe_py}DNSEOF",
            timeout=timeout,
        )
        return "DNS-OK" in dns_q.stdout

    try:
        WaitHelper(timeout=DNS_READY_TIMEOUT, interval=5.0).until_true(_dns_answers)
    except WaitTimeout as exc:
        raise RuntimeError(
            f"dnsmasq on {node_ip} did not answer {domain} and {entry_host} "
            f"with {map_ip} within {DNS_READY_TIMEOUT:.0f}s\n{dns_q.stdout}\n{dns_q.stderr}"
        ) from exc
