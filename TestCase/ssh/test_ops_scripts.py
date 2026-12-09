"""SSH-layer acceptance tests for the ops scripts (backup / cert / alerting).

Ops-script assets live in three synchronized copies (2026-12-09 ruling):

- truth source: hub repo ``scripts/<comp>/`` — release-packaged via
  ``scripts/release.sh`` (scripts/ rides along in the aggregate bundle);
- test copy: pytest repo ``scripts/<comp>/`` — what these tests execute;
- execution-site copy: env repo (``cert-build/`` is where the CA key lives
  and renewal must run; ``backup/`` is the deploy-node cron site).

Layered assertions (authority-first, mirroring test_linux_basic_services):

- copy fidelity (independent): sha256 equality across the three repos for
  every packaged asset — copy drift is THE failure mode of this layout;
- behavior truth (independent): ``backup.sh --dry-run`` prints the documented
  begin/dry-run/finish markers and exits 0 without touching disk;
  ``cert-renew.sh --check-only`` emits a per-secret verdict line for every
  target plus a CA-key presence line — exit code is *not* forced to 0 because
  a missing secret / CA key on the deploy node is the script working as
  designed (cron alerting semantics);
- promtool truth: alert rules are validated by the Prometheus project's own
  checker (``promtool check rules`` + ``promtool test rules``). The validated
  object is a *static rules file*, so validation runs locally — not on the
  deploy node: the three-repo sha256 reconciliation above already proves
  local copy == packaged copy, and until alerting is integrated the cluster
  has no live Prometheus object to inspect, which would make any node-side
  run a duplicate of the local check. Backend priority: local docker (pinned
  ``prom/prometheus`` image, exact same-source promtool) → local ``promtool``
  binary (install via ``scripts/alerting/install-promtool.sh``; version
  drift acceptable for a syntax gate). SKIP only when neither backend exists
  locally. Node-side multi-runtime adaptation (docker → nerdctl → ctr via
  ``detect_runtime``) is deferred until a live PrometheusRule exists in the
  cluster to validate.

The deploy node is reached through ``deploy_ssh_executor`` (default.ssh).
Local-only tests (copy reconciliation, syntax) run wherever the workspace
checkout exists and SKIP when sibling repos are absent (CI checkout).
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from testkit.ssh.executor import SSHExecutor

pytestmark = [pytest.mark.ssh]

PYTEST_ROOT = Path(__file__).parents[2]
HUB_ROOT = PYTEST_ROOT.parent / "software-distribution-platform-hub"
ENV_ROOT = PYTEST_ROOT.parent / "software-distribution-platform-env"

# 对账清单：三仓副本必须逐字节一致的资产（真源=hub 仓 scripts/<comp>/）
RECONCILED_ASSETS = (
    "backup/backup.sh",
    "cert-build/cert-create.sh",
    "cert-build/self-signed-ca-cert.sh",
    "cert-build/cert-renew.sh",
    "cert-build/cert-replace-ca.sh",
    "alerting/sdp-alerts.yaml",
    "alerting/sdp-alert-test.yaml",
)

BACKUP_SCRIPT = PYTEST_ROOT / "scripts" / "backup" / "backup.sh"
CERT_RENEW_SCRIPT = PYTEST_ROOT / "scripts" / "cert-build" / "cert-renew.sh"
CERT_REPLACE_SCRIPT = PYTEST_ROOT / "scripts" / "cert-build" / "cert-replace-ca.sh"
ALERT_RULES = PYTEST_ROOT / "scripts" / "alerting" / "sdp-alerts.yaml"
ALERT_TESTS = PYTEST_ROOT / "scripts" / "alerting" / "sdp-alert-test.yaml"

REMOTE_DIR = "/root/sdp/ops-scripts"  # 部署节点自持路径（不经 node.remote_work）
SSH_TIMEOUT = 60.0
BACKUP_RUN_TIMEOUT = 600.0  # --type secrets 轻量，但整包 tar.gz 含 manifest 计算留裕量
PROMTOOL_TIMEOUT = 300.0
PROMETHEUS_IMAGE = "prom/prometheus:v3.4.1"  # PLANS O-5 promtool 真验证同源镜像

CHECK_TARGETS = ("console-tls", "console-ingress-tls", "hub-tls", "hub-keycloak-tls")


def _sha256(path: Path) -> str:
    return subprocess.run(
        ["shasum", "-a", "256", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout.split()[0]


def _require_repo(path: Path, label: str) -> None:
    if not path.is_dir():
        pytest.skip(f"{label} repo not present beside pytest checkout: {path}")


# ---------------------------------------------------------------- 本地对账


def test_ops_packaged_assets_identical_across_hub_pytest_env_repos() -> None:
    """三仓副本逐字节一致（真源=hub scripts/；env=执行现场；pytest=测试副本）。"""
    _require_repo(HUB_ROOT, "hub")
    _require_repo(ENV_ROOT, "env")
    drifted: list[str] = []
    missing: list[str] = []
    for rel in RECONCILED_ASSETS:
        hub = HUB_ROOT / "scripts" / rel
        pyt = PYTEST_ROOT / "scripts" / rel
        env = ENV_ROOT / rel
        for label, p in (("hub", hub), ("env", env)):
            if not p.is_file():
                missing.append(f"{label}:{rel}")
                continue
        if not pyt.is_file():
            missing.append(f"pytest:{rel}")
            continue
        if not hub.is_file() or not env.is_file():
            continue
        hashes = {_sha256(hub), _sha256(pyt), _sha256(env)}
        if len(hashes) != 1:
            drifted.append(rel)
    assert not missing, f"asset missing from a copy site: {missing}"
    assert not drifted, (
        "copy drift against hub truth source (re-copy from scripts/): "
        f"{drifted}"
    )


@pytest.mark.parametrize(
    "script", [CERT_RENEW_SCRIPT, CERT_REPLACE_SCRIPT, BACKUP_SCRIPT]
)
def test_ops_scripts_pass_bash_syntax_check(script: Path) -> None:
    """bash -n 语法门：迁移/同步后的脚本在任何执行点都不该死于语法。"""
    if not script.is_file():
        raise RuntimeError(f"local asset missing: {script}")
    proc = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"bash -n failed: {script}\n{proc.stderr}"


# ---------------------------------------------------------------- backup


@pytest.fixture(scope="module")
def ops_remote_dir(deploy_ssh_executor: SSHExecutor) -> str:
    """部署节点 ops 脚本自持目录；不可达由 fixture 链 SKIP。"""
    mkdir = deploy_ssh_executor.execute(f"mkdir -p {REMOTE_DIR}", timeout=SSH_TIMEOUT)
    if not mkdir.ok:
        raise RuntimeError(f"mkdir {REMOTE_DIR} failed: {mkdir.stderr.strip()}")
    return REMOTE_DIR


def test_backup_dry_run_prints_all_phase_markers_without_disk_writes(
    deploy_ssh_executor: SSHExecutor, ops_remote_dir: str
) -> None:
    """--dry-run：不写盘走完全流程，begin/dry-run/finish 标记齐全（行为真源=脚本头注）。"""
    if not BACKUP_SCRIPT.is_file():
        raise RuntimeError(f"local asset missing: {BACKUP_SCRIPT}")
    deploy_ssh_executor.scp_via_jump(str(BACKUP_SCRIPT), f"{ops_remote_dir}/backup.sh")
    result = deploy_ssh_executor.execute(
        f"bash {shlex.quote(ops_remote_dir)}/backup.sh --dry-run",
        timeout=BACKUP_RUN_TIMEOUT,
    )
    assert result.exit_code == 0, (
        f"dry-run failed: exit={result.exit_code}\n{result.stdout}\n{result.stderr}"
    )
    # 期望值来源：backup.sh 头注定义的三段语义（前置检查→DRY-RUN 动作→备份完成）
    assert "备份开始" in result.stdout, f"missing begin marker:\n{result.stdout}"
    assert "DRY-RUN" in result.stdout, f"missing DRY-RUN action lines:\n{result.stdout}"
    assert "备份完成" in result.stdout, f"missing finish marker:\n{result.stdout}"


@pytest.mark.mutating
def test_backup_secrets_real_run_writes_staging_manifest_and_self_cleans(
    deploy_ssh_executor: SSHExecutor, ops_remote_dir: str
) -> None:
    """--type secrets 真跑：staging/manifest/secret 导出/整包四件齐全，跑后自清理。

    secrets 是三类备份对象中最轻的（5 个 secret manifest），不用 tar 流式拉
    制品 PVC；stamp 目录 + 整包在断言后删除（用例自清理，不占节点盘）。
    """
    result = deploy_ssh_executor.execute(
        f"bash {shlex.quote(ops_remote_dir)}/backup.sh --type secrets",
        timeout=BACKUP_RUN_TIMEOUT,
    )
    assert result.exit_code == 0, (
        f"secrets backup failed: exit={result.exit_code}\n{result.stdout}\n{result.stderr}"
    )
    # staging 路径从 stdout 提取：`备份开始: ... stage=<dir>`（期望值来源=脚本 log 格式）
    stamp = ""
    for line in result.stdout.splitlines():
        if "stage=" in line:
            stamp = line.rsplit("stage=", 1)[1].strip()
            break
    assert stamp, f"cannot parse staging dir from output:\n{result.stdout}"
    manifest = deploy_ssh_executor.execute(
        f"test -s {shlex.quote(f'{stamp}/manifest.txt')} && echo MANIFEST-OK",
        timeout=SSH_TIMEOUT,
    )
    secrets_ls = deploy_ssh_executor.execute(
        f"ls {shlex.quote(stamp)}/secrets/*.yaml | wc -l", timeout=SSH_TIMEOUT
    )
    bundle = deploy_ssh_executor.execute(
        f"test -s {shlex.quote(stamp)}.tar.gz && echo BUNDLE-OK", timeout=SSH_TIMEOUT
    )
    assert "MANIFEST-OK" in manifest.stdout, f"manifest missing: {stamp}/manifest.txt"
    assert "BUNDLE-OK" in bundle.stdout, f"bundle missing: {stamp}.tar.gz"
    count = int(secrets_ls.stdout.strip() or "0")
    assert count >= 4, (
        f"expected >=4 secret manifests, got {count}: {secrets_ls.stdout}"
    )
    # 自清理：仅删本次 stamp 目录与整包（不触碰历史备份）
    deploy_ssh_executor.execute(
        f"rm -rf {shlex.quote(stamp)} {shlex.quote(stamp)}.tar.gz",
        timeout=SSH_TIMEOUT,
    )


# ---------------------------------------------------------------- alerting


RULES_IN_CONTAINER = "/rules/sdp-alerts.yaml"
TESTS_IN_CONTAINER = "/rules/sdp-alert-test.yaml"


def _run_promtool(args: list[str]) -> subprocess.CompletedProcess[str]:
    """按可用后端执行 promtool；本地 docker（同源镜像）优先，本地二进制兜底。

    docker 后端把资产目录只读挂载进容器；二进制后端把容器内路径换算回宿主
    机绝对路径。两个后端都不存在时 SKIP（本地环境前置缺失，不是断言放宽）。
    """
    probe = subprocess.run(
        ["docker", "info"], capture_output=True, timeout=30, check=False
    )
    if probe.returncode == 0:
        return subprocess.run(
            ["docker", "run", "--rm",
             "-v", f"{ALERT_RULES.parent}:/rules:ro",
             PROMETHEUS_IMAGE, "promtool", *args],
            capture_output=True, text=True, timeout=PROMTOOL_TIMEOUT, check=False,
        )
    if shutil.which("promtool") is None:
        pytest.skip(
            "no local promtool backend: start the docker daemon, or install "
            "promtool via scripts/alerting/install-promtool.sh"
        )
    rules_dir = str(ALERT_RULES.parent)
    local_args = [arg.replace("/rules/", f"{rules_dir}/") for arg in args]
    return subprocess.run(
        ["promtool", *local_args],
        capture_output=True, text=True, timeout=PROMTOOL_TIMEOUT, check=False,
    )


def test_alerting_rules_yaml_syntax_valid_and_alerts_fire_as_expected() -> None:
    """promtool check rules + test rules（官方校验器；本地无校验器 SKIP）。

    规则文件是 PromQL——表达式错误只有评估引擎加载时才暴露；promtool 是
    唯一能在 CI/用例层拦住它的手段（指标名漂移防线）。被测对象是静态规则
    文件，校验结果由文件内容决定、与执行现场无关；三仓 sha256 对账用例
    保证本地副本=部署副本，故校验在本地执行。节点侧多运行时适配
    （docker→nerdctl→ctr，复用 detect_runtime 链）延后至集群存在实际
    生效的 PrometheusRule 可校验时再做。
    """
    if not ALERT_RULES.is_file() or not ALERT_TESTS.is_file():
        raise RuntimeError(f"local asset missing: {ALERT_RULES} / {ALERT_TESTS}")
    check = _run_promtool(["check", "rules", RULES_IN_CONTAINER])
    assert check.returncode == 0, (
        f"promtool check rules failed:\n{check.stdout}\n{check.stderr}"
    )
    test_run = _run_promtool(["test", "rules", TESTS_IN_CONTAINER])
    assert test_run.returncode == 0, (
        f"promtool test rules failed:\n{test_run.stdout}\n{test_run.stderr}"
    )


# ---------------------------------------------------------------- cert


def test_cert_renew_check_only_reports_every_secret_verdict_and_ca_key_presence(
    deploy_ssh_executor: SSHExecutor, ops_remote_dir: str
) -> None:
    """--check-only：逐 secret 判定行 + CA key 在位行齐全；退出码不强制 0。

    部署节点无 CA key（不进集群的裁定）→ ALERT 行是预期；secret 缺失/低于
    阈值同样使退出码为 1——这正是 cron+告警接线语义，判定的**产出完备性**
    才是用例断言对象（判定权独立：退出码是脚本对集群真实状态的裁决，
    用例只验证裁决过程完整、无脚本级失败）。
    """
    if not CERT_RENEW_SCRIPT.is_file():
        raise RuntimeError(f"local asset missing: {CERT_RENEW_SCRIPT}")
    deploy_ssh_executor.scp_via_jump(
        str(CERT_RENEW_SCRIPT), f"{ops_remote_dir}/cert-renew.sh"
    )
    result = deploy_ssh_executor.execute(
        f"bash {shlex.quote(ops_remote_dir)}/cert-renew.sh --check-only",
        timeout=SSH_TIMEOUT,
    )
    # 脚本级失败（缺 kubectl/openssl、语法错）在 stderr 前置检查，明确不可接受
    assert "ERROR: 缺少" not in result.stdout + result.stderr, (
        f"tool prerequisite failure:\n{result.stdout}\n{result.stderr}"
    )
    # 每个 secret 目标必须有判定行（OK 剩余 N 天 / WARN 缺失或不可读）
    missing_verdict = [
        s for s in CHECK_TARGETS
        if f"{s} (" not in result.stdout
    ]
    assert not missing_verdict, (
        f"missing verdict line for {missing_verdict}:\n{result.stdout}"
    )
    assert "CA key" in result.stdout, (
        f"missing CA key presence line:\n{result.stdout}"
    )
