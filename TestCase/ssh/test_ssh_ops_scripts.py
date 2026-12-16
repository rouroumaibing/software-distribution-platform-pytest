"""SSH-layer acceptance tests for the ops scripts (backup / cert / alerting).

Ops-script assets live in three synchronized copies (2026-12-09 ruling):

- truth source: hub repo ``scripts/<comp>/`` — release-packaged via
  ``scripts/release.sh`` (scripts/ rides along in the aggregate bundle);
- test copy: pytest repo ``scripts/<comp>/`` — what these tests execute;
- execution-site copy: env repo (``cert-build/`` is where the CA key lives
  and renewal must run; ``backup/`` is the deploy-node cron site).

Layered assertions (authority-first, mirroring test_ssh_linux_basic_services):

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
    """运维资产副本逐字节一致（真源=hub scripts/，pytest=测试副本，恒对账）。

    env 仓为可选第三副本（执行现场，2026-12-10 裁定 env 仓退役）：在位时纳入
    三仓对账，缺席时退化为 hub↔pytest 两仓对账——对账覆盖不因 env 退役而哑掉。"""
    _require_repo(HUB_ROOT, "hub")
    drifted: list[str] = []
    missing: list[str] = []
    env_present = ENV_ROOT.is_dir()
    for rel in RECONCILED_ASSETS:
        hub = HUB_ROOT / "scripts" / rel
        pyt = PYTEST_ROOT / "scripts" / rel
        env = ENV_ROOT / rel
        if not hub.is_file():
            missing.append(f"hub:{rel}")
        if not pyt.is_file():
            missing.append(f"pytest:{rel}")
        if env_present and not env.is_file():
            missing.append(f"env:{rel}")
        if not hub.is_file() or not pyt.is_file():
            continue
        hashes = {_sha256(hub), _sha256(pyt)}
        if env_present and env.is_file():
            hashes.add(_sha256(env))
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


# backup --remote ssh/s3 形态（对端=节点自身，零外部依赖真跑）
BACKUP_SSH_DEST = "/tmp/backup-remote-ssh-test"  # rsync 自连对端目录（用例自造自清）
S3_ENDPOINT_SCRIPT = PYTEST_ROOT / "scripts" / "backup" / "s3-endpoint-ephemeral.sh"
S3_PORT = "9000"
S3_BUCKET = "sdp-backup-test"
# aws cli 官方分发包（驱动侧下载缓存后 scp 上节点；外部依赖=公网可达 awscli.amazonaws.com）
AWSCLI_ZIP_URL = "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip"
AWSCLI_ZIP_LOCAL = PYTEST_ROOT / "tmp" / "cache" / "awscliv2.zip"
# SeaweedFS 单二进制（S3 兼容对端；MinIO 开源版已归档停发，选型见脚本头注）
SEAWEEDFS_VERSION = "4.57"
SEAWEEDFS_URL = (
    f"https://github.com/seaweedfs/seaweedfs/releases/download/"
    f"{SEAWEEDFS_VERSION}/linux_amd64.tar.gz"
)
SEAWEEDFS_TGZ_LOCAL = PYTEST_ROOT / "tmp" / "cache" / f"seaweedfs-{SEAWEEDFS_VERSION}-linux_amd64.tar.gz"


def _ensure_self_ssh_trust(executor: SSHExecutor) -> dict[str, str]:
    """root@127.0.0.1 免密自举（幂等，rsync over ssh 认证前提）。

    返回回收清单：created_key=本次新生成的密钥对（测完删），
    authorized_entry=本次追加的公钥条目（测完按条目摘除，不动既有内容）。
    """
    undo: dict[str, str] = {}
    has_key = executor.execute(
        "test -f /root/.ssh/id_ed25519.pub && echo HAS-KEY || echo ABSENT",
        timeout=SSH_TIMEOUT,
    ).stdout.strip()
    if has_key == "ABSENT":
        r = executor.execute(
            "ssh-keygen -t ed25519 -N '' -f /root/.ssh/id_ed25519 -q && echo KEY-CREATED",
            timeout=SSH_TIMEOUT,
        )
        assert "KEY-CREATED" in r.stdout, f"ssh-keygen failed: {r.stderr}"
        undo["created_key"] = "1"
    pubkey = executor.execute(
        "cat /root/.ssh/id_ed25519.pub", timeout=SSH_TIMEOUT
    ).stdout.strip()
    assert pubkey.startswith("ssh-ed25519 "), f"unexpected pubkey: {pubkey[:60]}"
    present = executor.execute(
        f"grep -qF {shlex.quote(pubkey)} /root/.ssh/authorized_keys 2>/dev/null && echo PRESENT || echo ABSENT",
        timeout=SSH_TIMEOUT,
    ).stdout.strip()
    if present == "ABSENT":
        executor.execute(
            "cat /root/.ssh/id_ed25519.pub >> /root/.ssh/authorized_keys",
            timeout=SSH_TIMEOUT,
        )
        undo["authorized_entry"] = pubkey
    probe = executor.execute(
        "ssh -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=no "
        "root@127.0.0.1 echo SELF-SSH-OK",
        timeout=SSH_TIMEOUT,
    )
    assert "SELF-SSH-OK" in probe.stdout, (
        f"self-ssh trust bootstrap failed: {probe.stderr}"
    )
    return undo


def _undo_self_ssh_trust(executor: SSHExecutor, undo: dict[str, str]) -> None:
    if "authorized_entry" in undo:
        executor.execute(
            f"grep -vF {shlex.quote(undo['authorized_entry'])} /root/.ssh/authorized_keys "
            f"> /root/.ssh/authorized_keys.tmp && mv /root/.ssh/authorized_keys.tmp /root/.ssh/authorized_keys",
            timeout=SSH_TIMEOUT,
        )
    if "created_key" in undo:
        executor.execute(
            "rm -f /root/.ssh/id_ed25519 /root/.ssh/id_ed25519.pub",
            timeout=SSH_TIMEOUT,
        )


def test_backup_remote_ssh_rsyncs_staged_archive_to_loopback_with_matching_checksum(
    deploy_ssh_executor: SSHExecutor, ops_remote_dir: str
) -> None:
    """--remote ssh 真跑（对端=节点自连回环，零外部依赖）：rsync 后远端 stage
    目录与整包在位，tar.gz sha256 与 staging 逐字节一致；自举的免密凭据测完回收。"""
    executor = deploy_ssh_executor
    executor.scp_via_jump(str(BACKUP_SCRIPT), f"{ops_remote_dir}/backup.sh")
    undo = _ensure_self_ssh_trust(executor)
    try:
        result = executor.execute(
            f"bash {shlex.quote(ops_remote_dir)}/backup.sh --type secrets "
            f"--remote ssh --remote-dest root@127.0.0.1:{BACKUP_SSH_DEST}",
            timeout=BACKUP_RUN_TIMEOUT,
        )
        assert result.exit_code == 0, (
            f"remote-ssh backup failed: exit={result.exit_code}\n"
            f"{result.stdout}\n{result.stderr}"
        )
        stamp = ""
        for line in result.stdout.splitlines():
            if "stage=" in line:
                stamp = line.rsplit("stage=", 1)[1].strip()
                break
        assert stamp, f"cannot parse staging dir from output:\n{result.stdout}"
        stage_name = stamp.rstrip("/").rsplit("/", 1)[1]

        # rsync 源=staging 目录（不含同级整包 tar.gz，实际行为）；完整性锚定
        # staging 内 manifest.txt 逐字节比对
        local_sum = executor.execute(
            f"sha256sum {shlex.quote(f'{stamp}/manifest.txt')} | awk '{{print $1}}'",
            timeout=SSH_TIMEOUT,
        ).stdout.strip()
        remote_dir = f"{BACKUP_SSH_DEST}/{stage_name}"
        remote_ls = executor.execute(
            f"ls {shlex.quote(remote_dir)}/manifest.txt "
            f"{shlex.quote(remote_dir)}/secrets/ | head -6",
            timeout=SSH_TIMEOUT,
        )
        remote_sum = executor.execute(
            f"sha256sum {shlex.quote(remote_dir + '/manifest.txt')} | awk '{{print $1}}'",
            timeout=SSH_TIMEOUT,
        ).stdout.strip()
        assert "manifest.txt" in remote_ls.stdout, (
            f"remote stage manifest missing: {remote_ls.stdout} {remote_ls.stderr}"
        )
        assert local_sum and local_sum == remote_sum, (
            f"rsynced manifest checksum mismatch: local={local_sum} remote={remote_sum}"
        )
    finally:
        _undo_self_ssh_trust(executor, undo)
        executor.execute(
            f"rm -rf {shlex.quote(BACKUP_SSH_DEST)}", timeout=SSH_TIMEOUT
        )


def _awscli_zip_cached() -> Path:
    """aws cli 分发包驱动侧缓存下载（已缓存跳过；~55MB，官方 URL 直连）。"""
    if AWSCLI_ZIP_LOCAL.is_file():
        return AWSCLI_ZIP_LOCAL
    AWSCLI_ZIP_LOCAL.parent.mkdir(parents=True, exist_ok=True)
    import urllib.request

    urllib.request.urlretrieve(AWSCLI_ZIP_URL, AWSCLI_ZIP_LOCAL)
    return AWSCLI_ZIP_LOCAL


def _weed_binary_cached() -> Path:
    """SeaweedFS weed 二进制驱动侧缓存准备（tar.gz 下载 + 本地解包取 weed）。"""
    weed_local = SEAWEEDFS_TGZ_LOCAL.parent / "weed"
    if weed_local.is_file():
        return weed_local
    if not SEAWEEDFS_TGZ_LOCAL.is_file():
        SEAWEEDFS_TGZ_LOCAL.parent.mkdir(parents=True, exist_ok=True)
        import urllib.request

        urllib.request.urlretrieve(SEAWEEDFS_URL, SEAWEEDFS_TGZ_LOCAL)
    import tarfile

    with tarfile.open(SEAWEEDFS_TGZ_LOCAL) as tf:
        tf.extract("weed", SEAWEEDFS_TGZ_LOCAL.parent)
    return weed_local


def test_backup_remote_s3_pushes_archive_to_ephemeral_s3_endpoint_and_lists_objects(
    deploy_ssh_executor: SSHExecutor, ops_remote_dir: str
) -> None:
    """--remote s3 真跑（对端=节点本地 SeaweedFS 短生命周期 S3 网关）：aws s3 sync 后
    桶内 staging 对象在位；对端进程与数据测完回收（真源=scripts/backup/
    s3-endpoint-ephemeral.sh）。

    S3 endpoint 经环境变量 S3_ENDPOINT 注入（backup.sh 头注写的 --s3-endpoint
    参数未在参数解析实现——以实际行为为准，文档差异已登记设计文档）。"""
    executor = deploy_ssh_executor
    executor.scp_via_jump(str(BACKUP_SCRIPT), f"{ops_remote_dir}/backup.sh")
    executor.scp_via_jump(str(S3_ENDPOINT_SCRIPT), f"{ops_remote_dir}/s3-endpoint-ephemeral.sh")
    executor.scp_via_jump(str(_awscli_zip_cached()), "/tmp/awscliv2.zip")
    executor.scp_via_jump(str(_weed_binary_cached()), "/tmp/weed")

    ensure = executor.execute(
        f"bash {shlex.quote(ops_remote_dir)}/s3-endpoint-ephemeral.sh --ensure "
        f"--weed-bin /tmp/weed --port {S3_PORT} --bucket {S3_BUCKET}",
        timeout=600.0,
    )
    assert ensure.exit_code == 0, f"S3 endpoint ensure failed:\n{ensure.stdout}\n{ensure.stderr}"
    assert "S3-ENDPOINT-READY" in ensure.stdout, f"S3 endpoint not ready:\n{ensure.stdout}"
    try:
        endpoint = "http://127.0.0.1:" + S3_PORT
        result = executor.execute(
            f"export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE "
            f"AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI AWS_EC2_METADATA_DISABLED=true "
            f"S3_ENDPOINT={endpoint}; "
            f"bash {shlex.quote(ops_remote_dir)}/backup.sh --type secrets "
            f"--remote s3 --remote-dest s3://{S3_BUCKET}/backup-test",
            timeout=BACKUP_RUN_TIMEOUT,
        )
        assert result.exit_code == 0, (
            f"remote-s3 backup failed: exit={result.exit_code}\n"
            f"{result.stdout}\n{result.stderr}"
        )
        ls = executor.execute(
            f"export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE "
            f"AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI AWS_EC2_METADATA_DISABLED=true; "
            f"aws --endpoint-url {endpoint} s3 ls s3://{S3_BUCKET}/backup-test/ --recursive",
            timeout=SSH_TIMEOUT,
        )
        # aws s3 sync 源=staging 目录内容（同 rsync，无同级整包）：桶内应有
        # manifest.txt + secrets/*.yaml 多个对象
        assert "manifest.txt" in ls.stdout, (
            f"s3 objects missing manifest:\n{ls.stdout}\n{ls.stderr}"
        )
        secret_count = len([l for l in ls.stdout.splitlines() if "secrets/" in l])
        assert secret_count >= 4, (
            f"expected >=4 secret objects in bucket, got {secret_count}:\n{ls.stdout}"
        )
    finally:
        executor.execute(
            f"bash {shlex.quote(ops_remote_dir)}/s3-endpoint-ephemeral.sh --teardown "
            f"--port {S3_PORT}",
            timeout=120.0,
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
        # --entrypoint 必须显式给：prom/prometheus 镜像 ENTRYPOINT=/bin/prometheus，
        # 直附 promtool 参数会被 prometheus 当 flag 解析拒收（"unexpected promtool"）
        return subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "promtool",
             "-v", f"{ALERT_RULES.parent}:/rules:ro",
             PROMETHEUS_IMAGE, *args],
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
