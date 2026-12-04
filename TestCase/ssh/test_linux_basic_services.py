"""SSH-layer acceptance tests for the linux-basic-services installer.

Four services (yum/nfs/ntp/dns) are installed on a dedicated RedHat-family
test node via the sunk installer (``scripts/linux-basic-services/``, md5-copy
of the env-repo truth source); each test installs exactly one service
(``--service <name>``) and asserts both installer success and live service
behavior on the node. Installer reruns are idempotent (managed-mark cleanup
then reinstall), so tests stay order-independent.

Run with ``--testkit-env=basic-services`` to target the dedicated node
registered under ``envs.basic-services`` in config.yaml; without it the
suite lands on the SDP deploy node, which these tests must NOT touch.

Evidence strategy: each remote command's full stdout/stderr is embedded in
the failure message (pytest captures it), sufficient for single-phase cases
without multi-stage resume journals.
"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest
import yaml
from testkit.ssh.executor import SSHExecutor, SSHResult
from testkit.utils.wait import WaitHelper, WaitTimeout

pytestmark = [pytest.mark.ssh, pytest.mark.mutating]

SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "linux-basic-services"
INSTALLER_NAME = "install_services.py"
INSTALLER_CONFIG_NAME = "config.yaml"
REMOTE_DIR = "/root/sdp/basic-services"  # 独立测试节点自持路径（不经 node.remote_work）
VALIDATE_TIMEOUT = 60.0
INSTALL_TIMEOUT = 1800.0  # yum-server 含 ISO 拷贝 + createrepo，大 ISO 可达十分钟级
NTP_READY_TIMEOUT = 90.0  # 本地时钟（stratum 10）刚启动可能短时不可应答，给轮询窗口


def _load_installer_config() -> dict:
    """Load the installer's YAML config; its values are the assertion source."""
    path = SCRIPTS_DIR / INSTALLER_CONFIG_NAME
    if not path.is_file():
        pytest.skip(f"installer config missing locally: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data


def _upload_installer(executor: SSHExecutor, timeout: float) -> None:
    """Upload installer + config to the node; missing local asset is a hard failure."""
    for name in (INSTALLER_NAME, INSTALLER_CONFIG_NAME):
        local = SCRIPTS_DIR / name
        if not local.is_file():
            raise RuntimeError(f"local installer asset missing: {local}")
    mkdir = executor.execute(f"mkdir -p {shlex.quote(REMOTE_DIR)}", timeout=timeout)
    if not mkdir.ok:
        raise RuntimeError(f"mkdir {REMOTE_DIR} failed: {mkdir.stderr.strip()}")
    for name in (INSTALLER_NAME, INSTALLER_CONFIG_NAME):
        executor.scp_via_jump(str(SCRIPTS_DIR / name), f"{REMOTE_DIR}/{name}")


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
    remote_dir = shlex.quote(REMOTE_DIR)
    validate = executor.execute(
        f"cd {remote_dir} && python3 {INSTALLER_NAME} "
        f"--config {INSTALLER_CONFIG_NAME} --validate",
        timeout=VALIDATE_TIMEOUT,
    )
    if validate.exit_code != 0:
        raise RuntimeError(
            f"installer config validation failed for {service}: "
            f"exit={validate.exit_code}\n{validate.stdout}\n{validate.stderr}"
        )
    install = executor.execute(
        f"cd {remote_dir} && python3 {INSTALLER_NAME} "
        f"--config {INSTALLER_CONFIG_NAME} --service {shlex.quote(service)}",
        timeout=timeout,
    )
    return install


def _node_ip(executor: SSHExecutor, timeout: float) -> str:
    """External-interface IPv4 of the node (same intent as the installer's
    ``_detect_local_ip`` default-route branch); falls back to 127.0.0.1."""
    probe = executor.execute(
        "ip route get 1.1.1.1 2>/dev/null "
        "| awk 'found==0 && / src / {print $NF; found=1}' "
        "| grep -E '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$' | head -1",
        timeout=timeout,
    )
    ip = probe.stdout.strip().splitlines()[0] if probe.stdout.strip() else ""
    return ip or "127.0.0.1"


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


def test_yum_server_converges(ssh_executor: SSHExecutor) -> None:
    """yum-server：HTTP 仓库服务端对外可用（安装真源=scripts/linux-basic-services）。

    期望值来源：install_services.py deploy_yum——httpd enable --now（active）、
    Base.repo 指向本机 /repo/（baseurl 写入）、对外 repomd.xml HTTP 200
    （安装器 _verify_yum_repo 同路径）。ISO 缺失 SKIP 不假绿。
    安装器每次运行先关防火墙（firewalld/iptables stop+disable）并迁移
    /etc/yum.repos.d/*.repo 到 .bk（不恢复，由生成的 Base.repo 接管）。
    """
    executor = ssh_executor
    cfg = (_load_installer_config().get("yum") or {})
    if not cfg.get("enable", False):
        pytest.skip("yum disabled in installer config")
    timeout = 60.0
    iso = str(cfg.get("iso_path", ""))
    _require_redhat_node(executor, timeout)
    iso_probe = executor.execute(f"[ -s {shlex.quote(iso)} ] && echo ISO-OK", timeout)
    if "ISO-OK" not in iso_probe.stdout:
        pytest.skip(f"installer ISO not present on node: {iso}")

    _upload_installer(executor, timeout)
    install = _run_installer(executor, "yum", INSTALL_TIMEOUT)
    if install.exit_code != 0:
        raise RuntimeError(
            f"yum install failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )

    _assert_service_active(executor, "httpd", timeout)
    # Base.repo 产物解析对外地址（安装器写入，advertise 探测的持久化真源）
    repo_q = executor.execute(
        "grep -E '^baseurl=' /etc/yum.repos.d/Base.repo", timeout=timeout
    )
    line = repo_q.stdout.strip().splitlines()[0] if repo_q.stdout.strip() else ""
    if "/repo/" not in line:
        raise RuntimeError(f"Base.repo missing managed baseurl: {repo_q.stdout!r}")
    baseurl = line.removeprefix("baseurl=").strip().rstrip("/")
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


def test_nfs_server_converges(ssh_executor: SSHExecutor) -> None:
    """nfs-server：导出目录可查询、服务双单元 active（安装真源同上）。

    期望值来源：install_services.py deploy_nfs——rpcbind+nfs enable+restart
    （active）、/etc/exports 托管行含 data_path（exportfs -r 已生效）、
    showmount -e localhost 列出导出项。
    """
    executor = ssh_executor
    cfg = (_load_installer_config().get("nfs") or {})
    if not cfg.get("enable", False):
        pytest.skip("nfs disabled in installer config")
    timeout = 60.0
    data_path = str(cfg.get("data_path", "")).strip()
    if not data_path:
        raise RuntimeError("installer config nfs.data_path is empty")
    _require_redhat_node(executor, timeout)
    _upload_installer(executor, timeout)

    install = _run_installer(executor, "nfs", INSTALL_TIMEOUT)
    if install.exit_code != 0:
        raise RuntimeError(
            f"nfs install failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )

    for unit in ("rpcbind", "nfs"):
        _assert_service_active(executor, unit, timeout)
    exportfs = executor.execute("exportfs -v", timeout=timeout)
    if data_path not in exportfs.stdout:
        raise RuntimeError(
            f"exportfs -v missing managed export {data_path}\n{exportfs.stdout}"
        )
    showmount = executor.execute(
        "showmount -e localhost", timeout=timeout
    )
    if showmount.exit_code != 0 or data_path not in showmount.stdout:
        raise RuntimeError(
            f"showmount -e localhost failed or missing {data_path}: "
            f"exit={showmount.exit_code}\n{showmount.stdout}\n{showmount.stderr}"
        )


def test_ntp_server_converges(ssh_executor: SSHExecutor) -> None:
    """ntp-server：ntpd active 且服务端可应答（安装真源同上）。

    期望值来源：install_services.py deploy_ntp——ntpd enable --now（active）、
    本地时钟授时（127.127.1.0 stratum 10）、ntpdate -q 可应答（安装器自检
    失败仅告警；本用例以 90s 轮询窗口强化为硬断言——stratum 10 启动初期
    可能短时不可用，窗口耗尽仍无应答即 FAIL）。
    """
    executor = ssh_executor
    cfg = (_load_installer_config().get("ntp") or {})
    if not cfg.get("enable", False):
        pytest.skip("ntp disabled in installer config")
    timeout = 60.0
    _require_redhat_node(executor, timeout)
    _upload_installer(executor, timeout)

    install = _run_installer(executor, "ntp", INSTALL_TIMEOUT)
    if install.exit_code != 0:
        raise RuntimeError(
            f"ntp install failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )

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


def test_dns_server_converges(ssh_executor: SSHExecutor) -> None:
    """dns-server：dnsmasq active 且托管域名端到端应答 map_ip（安装真源同上）。

    期望值来源：install_services.py deploy_dns——dnsmasq enable --now（active）、
    53 监听（_verify_dns_server fail_fast）、address=/<domain>/<map_ip>；
    本用例的应答校验比安装器自检更强：A 记录值必须等于 config 的 map_ip
    （安装器只验"有应答"，不验值）。dig 不依赖——用 python3 原生 UDP 查询。
    """
    executor = ssh_executor
    cfg = (_load_installer_config().get("dns") or {})
    if not cfg.get("enable", False):
        pytest.skip("dns disabled in installer config")
    timeout = 60.0
    domain = str(cfg.get("domain", "")).strip()
    map_ip = str(cfg.get("map_ip", "")).strip()
    if not domain or not map_ip:
        raise RuntimeError("installer config dns.domain/map_ip is empty")
    _require_redhat_node(executor, timeout)
    _upload_installer(executor, timeout)

    install = _run_installer(executor, "dns", INSTALL_TIMEOUT)
    if install.exit_code != 0:
        raise RuntimeError(
            f"dns install failed: exit={install.exit_code}\n"
            f"{install.stdout[-3000:]}\n{install.stderr[-1000:]}"
        )

    _assert_service_active(executor, "dnsmasq", timeout)
    node_ip = _node_ip(executor, timeout)
    # python3 原生 DNS A 查询（零依赖；期望值=安装器托管 address 映射）
    probe_py = (
        "import socket,struct,sys\n"
        f"name={domain!r}\n"
        f"server={node_ip!r}\n"
        f"expect={map_ip!r}\n"
        "labels=b''.join(bytes([len(p)])+p.encode() for p in name.split('.'))+b'\\x00'\n"
        "pkt=struct.pack('>HHHHHH',0x1234,0x0100,1,0,0,0)+labels+struct.pack('>HH',1,1)\n"
        "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(5)\n"
        "s.sendto(pkt,(server,53));r,_=s.recvfrom(512)\n"
        "flags=struct.unpack('>H',r[2:4])[0]\n"
        "ancount=struct.unpack('>H',r[6:8])[0]\n"
        "i=12\n"
        "while r[i]:\n"
        "    if r[i]&0xC0: i+=2; break\n"
        "    i+=r[i]+1\n"
        "else:\n"
        "    i+=1\n"
        "i+=4\n"
        "answers=[]\n"
        "for _ in range(ancount):\n"
        "    if r[i]&0xC0: i+=2\n"
        "    else:\n"
        "        while r[i]: i+=r[i]+1\n"
        "        i+=1\n"
        "    rtype,rdl=struct.unpack('>HH',r[i:i+4]);i+=4+4+2\n"
        "    if rtype==1 and rdl==4:\n"
        "        answers.append('.'.join(str(b) for b in r[i:i+4]))\n"
        "    i+=rdl\n"
        "assert flags&0x0F==0, 'DNS rcode nonzero'\n"
        f"assert {map_ip!r} in answers, 'A records %r != expected' % answers\n"
        "print('DNS-OK', answers)\n"
    )
    dns_q = executor.execute(
        f"python3 - <<'DNSEOF'\n{probe_py}DNSEOF",
        timeout=timeout,
    )
    if "DNS-OK" not in dns_q.stdout:
        raise RuntimeError(
            f"dnsmasq on {node_ip} did not answer {domain} with {map_ip}\n"
            f"{dns_q.stdout}\n{dns_q.stderr}"
        )
