"""SSH-layer deployment acceptance test for a versioned SDP release bundle.

The test executes the deployment commands itself over SSH; it never invokes the
env repository's ``run.sh``. Command execution and runtime convergence are two
separate phases so a failure can be attributed to a specific remote command.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

import pytest
from testkit.ssh.executor import SSHExecutor, SSHResult
from testkit.utils.wait import WaitHelper, WaitTimeout

from common.clients import detect_runtime
from common.config_models import DbConfig, VersionRegistry

pytestmark = [pytest.mark.ssh, pytest.mark.destructive]

COMPONENTS = ("hub", "console", "runner")

_PACKAGE_NAME = re.compile(
    r"^(?P<component>hub|console|runner)_(?P<version>\d{2}\.\d{2}\.\d+)_"
    r"(?P<arch>amd64|arm64)_(?P<stamp>\d{14})\.tar\.gz$"
)
_ARCH_MAP = {"x86_64": "amd", "aarch64": "arm"}


# ---------- 续跑日志（--resume 断点续跑的完成判据载体） ----------
# 语义（用例独立性裁定）：清理永远全做，A0 不因续跑跳过——部署用例之间必须
# 状态隔离；--resume 仅跳过「已 PASS 且包指纹未变」的组合，失败组合从干净
# 状态全量重跑。包指纹变化（新包上传）自动失效旧记录。


def _packages_stamp(packages: dict[str, Any]) -> str:
    """Stable fingerprint of the selected package set (component:build_stamp)."""
    return "|".join(
        f"{component}:{packages[component].build_stamp}"
        for component in sorted(packages)
    )


def _journal_path(evidence_writer: Any, combo: str) -> Path:
    # journal 挂 writer.root（跨调用稳定），不挂 dir（dir 带 run stamp，每次运行新建）
    return Path(evidence_writer.root) / f".journal-{combo}.json"


def _combo_passed_before(
    evidence_writer: Any, combo: str, packages: dict[str, Any]
) -> bool:
    path = _journal_path(evidence_writer, combo)
    if not path.exists():
        return False
    try:
        entry = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return bool(entry.get("passed")) and entry.get("stamp") == _packages_stamp(packages)


def _record_combo_passed(
    evidence_writer: Any, combo: str, packages: dict[str, Any]
) -> None:
    _journal_path(evidence_writer, combo).write_text(
        json.dumps(
            {"passed": True, "stamp": _packages_stamp(packages)},
            sort_keys=True,
        )
        + "\n"
    )

# ---------- 安装前清理（T2R+T2U 清理计划，本用例为部署链清理真源） ----------
CLEANUP_RELEASES = ("console", "runner", "hub")  # 卸载顺序先应用后数据；hub 最后（连带 keycloak 子 chart）
CLEANUP_SECRETS = (
    "console-ingress-tls",
    "console-tls",
    "hub-tls",
    "hub-keycloak-tls",
    "sdp-ca",
)
PROTECTED_PVC_NAMES = ("postgres-data",)  # 内嵌 PG manifest 的数据卷（周边服务不动）
PROTECTED_PVC_PREFIXES = ("data-postgres",)  # helm postgresql chart 的 StatefulSet VCT 数据卷（周边服务不动）

# ---------- 内嵌部署模板（真源=本用例内嵌常量；经 SSH 自包含执行，运行期无外部文件依赖） ----------
# manifest 模板内嵌于下方常量（占位符由 deploy_postgresql 渲染），本用例为部署 manifest 真源。
# PGDATA 指向挂载点子目录：CCE csi-disk 在挂载点根自动建 lost+found，
# 直接把 PGDATA 设为挂载根会让 initdb 因目录非空而拒绝启动。
PG_MANIFEST_TEMPLATE = """\
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: postgres-data
  namespace: __NAMESPACE__
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 5Gi
__PG_STORAGE_CLASS__
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: postgres
  namespace: __NAMESPACE__
  labels:
    app: postgres
spec:
  replicas: 1
  # RWO 单副本有状态应用的强制策略：RollingUpdate 会先起新 pod 再等旧 pod 退出，
  # RWO 卷被旧 pod 占着 → 新 pod Multi-Attach 失败、旧 pod 等新 pod Ready → 死锁。
  # Recreate 先杀旧 pod 再建新 pod，数据卷（clean 保护不删）由新 pod 重新挂载。
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: postgres
  template:
    metadata:
      labels:
        app: postgres
    spec:
      # Pod 创建时 K8s 会快照 SA 的 imagePullSecrets，之后改 SA 不影响存量 Pod；
      # 私有 registry 必须在这里显式声明拉取凭据，否则 anonymous 拉取 401。
      imagePullSecrets:
        - name: __PULL_SECRET__
      containers:
        - name: postgres
          image: __PG_IMAGE__
          env:
            - name: POSTGRES_USER
              value: postgresql
            - name: POSTGRES_PASSWORD
              value: postgresql@123
            - name: POSTGRES_DB
              value: CMDB
            - name: POSTGRES_HOST_AUTH_METHOD
              value: trust
            - name: PGDATA
              value: /var/lib/postgresql/data/pgdata
          ports:
            - containerPort: 5432
          volumeMounts:
            - name: data
              mountPath: /var/lib/postgresql/data
          readinessProbe:
            exec:
              command: ["pg_isready", "-U", "sdp", "-d", "sdp"]
            initialDelaySeconds: 5
            periodSeconds: 5
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: postgres-data
---
apiVersion: v1
kind: Service
metadata:
  name: postgres
  namespace: __NAMESPACE__
spec:
  type: ClusterIP
  selector:
    app: postgres
  ports:
    - port: 5432
      targetPort: 5432
"""

# 真源 = 本用例内嵌 values 模板（bitnamicharts/harbor 27.0.3）；云上差异点走占位符。
# 口令策略与真源一致：不写死 adminPassword，chart 随机生成存 Secret，部署后从
# harbor-core-envvars 取回（deploy_harbor 内完成，凭据不落配置）。
HARBOR_VALUES_TEMPLATE = """\
externalURL: https://__EXTERNAL_URL__
exposureType: proxy
service:
  type: ClusterIP
nginx:
  tls:
    enabled: false         # TLS 在 Envoy Gateway 终止，nginx 用 HTTP(80)
  behindReverseProxy: true # 位于反向代理之后，保留 X-Forwarded-Proto，保证 docker login 的 token 地址为 https
core:
  image:
    repository: bitnamilegacy/harbor-core
jobservice:
  image:
    repository: bitnamilegacy/harbor-jobservice
portal:
  image:
    repository: bitnamilegacy/harbor-portal
trivy:
  image:
    repository: bitnamilegacy/harbor-adapter-trivy
registry:
  server:
    image:
      repository: bitnamilegacy/harbor-registry
  controller:
    image:
      repository: bitnamilegacy/harbor-registryctl
persistence:
  enabled: true
  resourcePolicy: keep
  persistentVolumeClaim:
    registry:
      size: 50Gi
      storageClass: __STORAGE_CLASS__
    database:
      storageClass: __STORAGE_CLASS__
    redis:
      storageClass: __STORAGE_CLASS__
    jobservice:
      storageClass: __STORAGE_CLASS__
    trivy:
      storageClass: __STORAGE_CLASS__
global:
  # harbor 子图镜像统一走 bootstrap 仓库（docker.io 直连不通的环境必须预先备货）；
  # image.repository 只写 bitnamilegacy/<name>（不带仓库前缀），由 global.imageRegistry 统一拼。
  imageRegistry: __IMAGE_REGISTRY__
  security:
    allowInsecureImages: true
  # postgresql/redis 子 chart 的 PVC 不吃 harbor 本体 persistence.* 键，
  # 只认 bitnami global.defaultStorageClass；子 chart 私仓拉取凭据同理走
  # global.imagePullSecrets（bitnami common 全链路透传）。
  defaultStorageClass: __STORAGE_CLASS__
  imagePullSecrets:
    - name: __PULL_SECRET_NAME__
__BOOTSTRAP_PULL_SECRET_LINES__
"""

# 真源 = 本用例内嵌 HARBOR_GATEWAY_TEMPLATE（自包含：独立 GatewayClass/EnvoyProxy/Gateway/HTTPRoute，
# 不引用 sdp 网关基础设施）；云上差异点 = envoy 数据面镜像（本地 localhost:5000 bootstrap，
# 云上直接拉 quay——节点 quay 直连已实测可达）。
HARBOR_GATEWAY_TEMPLATE = """\
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata:
  name: harbor-eg
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
  parametersRef:
    group: gateway.envoyproxy.io
    kind: EnvoyProxy
    name: harbor-eg
    namespace: __NAMESPACE__
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyProxy
metadata:
  name: harbor-eg
  namespace: __NAMESPACE__
spec:
  provider:
    type: Kubernetes
    kubernetes:
      envoyDeployment:
        container:
          image: __ENVOY_IMAGE__
        # envoy 数据面镜像在私有 bootstrap 仓库：匿名拉取 401，挂节点 pull secret
        pod:
          imagePullSecrets:
            - name: __PULL_SECRET_NAME__
      envoyService:
        type: NodePort
---
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: harbor-gateway
  namespace: __NAMESPACE__
spec:
  gatewayClassName: harbor-eg
  listeners:
    - name: http
      protocol: HTTP
      port: 80
      hostname: __EXTERNAL_URL__
      allowedRoutes:
        namespaces:
          from: Same
    - name: https
      protocol: HTTPS
      port: 443
      hostname: __EXTERNAL_URL__
      tls:
        mode: Terminate
        certificateRefs:
          - name: harbor-tls      # deploy_harbor 从 cert 产物目录创建，与 Gateway 同 namespace
      allowedRoutes:
        namespaces:
          from: Same
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: harbor-http-redirect
  namespace: __NAMESPACE__
spec:
  parentRefs:
    - name: harbor-gateway
      sectionName: http
  hostnames:
    - __EXTERNAL_URL__
  rules:
    - filters:
        - type: RequestRedirect
          requestRedirect:
            scheme: https
            statusCode: 301
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: harbor
  namespace: __NAMESPACE__
spec:
  parentRefs:
    - name: harbor-gateway
      sectionName: https
  hostnames:
    - __EXTERNAL_URL__
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      timeouts:
        request: 0s               # 不限制请求超时，避免大镜像层推送被中断
      backendRefs:
        - name: harbor
          port: 80
"""

# harbor 数据面 envoy 镜像：定版 docker.io v1.36.3（EG v1.6.1 默认数据面版本；
# gateway 预载 DaemonSet 已 retag 进全部节点的 k8s.io 命名空间，IfNotPresent
# 命中即不拉网。quay 直拉 401、SWR v1.36.4 备货不全，均为实测。）
HARBOR_ENVOY_IMAGE = "docker.io/envoyproxy/envoy:distroless-v1.36.3"

# 平台入口网关安装参数（安装真源=scripts/gateway 三脚本；是否安装由用例
# 探测 GatewayClass 决定，不进配置）。
GATEWAY_CLASS = "envoy-gateway"  # CCE 插件与本地 kind 自建同名 class
GATEWAY_ELB_ID_FILE = "/root/elb-id.txt"  # 安装分支绑 ELB：echo <elb-id> > /root/elb-id.txt

# 节点侧 harbor 镜像拉取可达性（云上多节点）。真源 = 本用例内嵌 DaemonSet 模板
# 用例内嵌自包含执行（本节即 harbor-ca-trust DaemonSet 真源，运行期无外部文件依赖）。
# 客户端侧 endpoint 覆盖，不碰 config.toml、不落 CA、不重启 containerd：
#   ① /etc/hosts 写域名→网关 IP（节点宿主机 DNS 无该记录，NXDOMAIN）；
#   ② certs.d/<host>/hosts.toml 用 skip_verify=true 跳过自签 CA 校验
#      （containerd v2 已废弃 config.toml 的 insecure_skip_verify/mirrors，
#       仅 hosts.toml 生效；官方支持热更新，无需重启）。
# 域名必须保留（Envoy 按 SNI 路由，直连 IP 会 000），故只补 hosts 映射。
HARBOR_NODE_ACCESS_TEMPLATE = """\
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: harbor-ca-trust
  namespace: kube-system
  labels:
    app: harbor-ca-trust
spec:
  selector:
    matchLabels:
      app: harbor-ca-trust
  template:
    metadata:
      labels:
        app: harbor-ca-trust
    spec:
      tolerations:
        - operator: Exists
      containers:
        - name: registry-access
          image: docker.io/library/busybox:1.37
          imagePullPolicy: IfNotPresent
          command:
            - /bin/sh
            - -c
            - |
              set -e
              HOST=__HARBOR_HOST__
              GW=__GATEWAY_IP__
              # ① 域名解析：幂等写 hosts（删旧行再补，避免重复累积）
              grep -v " ${HOST}\\$" /host/etc/hosts > /tmp/hosts.sdp || true
              printf '%s %s\\n' "$GW" "$HOST" >> /tmp/hosts.sdp
              cp /tmp/hosts.sdp /host/etc/hosts
              rm -f /tmp/hosts.sdp
              # ② TLS：hosts.toml 跳过自签证书校验（containerd v2 热更新）
              DST="/host/etc/containerd/certs.d/${HOST}"
              mkdir -p "${DST}"
              cat > "${DST}/hosts.toml" <<EOF
              server = "https://${HOST}"

              [host."https://${HOST}"]
                capabilities = ["pull", "resolve", "push"]
                skip_verify = true
              EOF
              sleep infinity
          volumeMounts:
            - name: host-root
              mountPath: /host
      volumes:
        - name: host-root
          hostPath:
            path: /
            type: Directory
"""


@dataclass
class CleanEvidence:
    """Pre-install cleanup record; ``leftover_*`` are recomputed on every probe."""

    steps: list[SSHResult] = field(default_factory=list)
    releases_removed: list[str] = field(default_factory=list)
    secrets_removed: list[str] = field(default_factory=list)
    protected_pvcs: list[str] = field(default_factory=list)
    leftover_releases: list[str] = field(default_factory=list)
    leftover_secrets: list[str] = field(default_factory=list)
    leftover_pvcs: list[str] = field(default_factory=list)


def _pvc_protected(name: str) -> bool:
    """Peripheral data volumes (postgres) are never cleaned."""
    return name in PROTECTED_PVC_NAMES or name.startswith(PROTECTED_PVC_PREFIXES)


def _resource_names(result: SSHResult) -> set[str]:
    """Extract ``metadata.name`` from a kubectl ``-o json`` listing."""
    payload = _parse_json(result.stdout)
    names: set[str] = set()
    for item in payload.get("items", []):
        if isinstance(item, dict):
            name = item.get("metadata", {}).get("name")
            if name:
                names.add(str(name))
    return names


def _helm_release_names(result: SSHResult) -> set[str]:
    """Extract release names from ``helm list -o json`` (a JSON array)."""
    if not result.stdout.strip().startswith("["):
        return set()
    rows = json.loads(result.stdout)
    return {
        str(row.get("name")) for row in rows if isinstance(row, dict) and row.get("name")
    }


def clean_sdp(
    executor: SSHExecutor,
    namespace: str,
    timeout: float,
    interval: float,
    poll_timeout: float,
) -> CleanEvidence:
    """Wipe the previous platform deployment face so installation starts fresh.

    Scope (T2R + T2U, no data kept): helm releases console/runner/hub (hub
    cascades the keycloak subchart), the five TLS/CA secrets, and every PVC in
    the namespace except protected peripheral volumes. Gateway, postgres and
    Envoy shared infrastructure are peripheral and stay untouched. Uninstall
    runs without ``--wait``; convergence is proven by the polling probe, so a
    slow volume detach surfaces as leftover state instead of a killed command.
    """
    evidence = CleanEvidence()
    ns = shlex.quote(namespace)

    exists = executor.execute(f"kubectl get namespace {ns} -o name", timeout=timeout)
    evidence.steps.append(exists)
    if not exists.ok:
        return evidence  # namespace 不存在＝全新集群，无旧部署面可清

    listed = executor.execute(f"helm list -n {ns} -o json", timeout=timeout)
    evidence.steps.append(listed)
    installed = _helm_release_names(listed) if listed.ok else set()

    for release in CLEANUP_RELEASES:
        if release not in installed:
            continue
        _run_step(
            executor,
            f"helm uninstall {shlex.quote(release)} -n {ns}",
            evidence,
            timeout,
        )
        evidence.releases_removed.append(release)

    secret_q = executor.execute(f"kubectl get secrets -n {ns} -o json", timeout=timeout)
    evidence.steps.append(secret_q)
    if not secret_q.ok:
        raise RuntimeError(f"clean: list secrets failed: {secret_q.stderr.strip()}")
    doomed_secrets = sorted(_resource_names(secret_q) & set(CLEANUP_SECRETS))
    if doomed_secrets:
        tokens = " ".join(shlex.quote(secret) for secret in doomed_secrets)
        _run_step(
            executor,
            f"kubectl delete secret {tokens} -n {ns} --ignore-not-found",
            evidence,
            timeout,
        )
        evidence.secrets_removed = doomed_secrets

    pvc_q = executor.execute(f"kubectl get pvc -n {ns} -o json", timeout=timeout)
    evidence.steps.append(pvc_q)
    if not pvc_q.ok:
        raise RuntimeError(f"clean: list PVCs failed: {pvc_q.stderr.strip()}")
    pvc_names = _resource_names(pvc_q)
    evidence.protected_pvcs = sorted(name for name in pvc_names if _pvc_protected(name))
    doomed_pvcs = sorted(name for name in pvc_names if not _pvc_protected(name))
    if doomed_pvcs:
        tokens = " ".join(shlex.quote(pvc) for pvc in doomed_pvcs)
        _run_step(
            executor,
            f"kubectl delete pvc {tokens} -n {ns} --ignore-not-found",
            evidence,
            timeout,
        )

    def _probe() -> bool:
        release_q = executor.execute(f"helm list -n {ns} -o json", timeout=timeout)
        secret_q = executor.execute(f"kubectl get secrets -n {ns} -o json", timeout=timeout)
        pvc_q = executor.execute(f"kubectl get pvc -n {ns} -o json", timeout=timeout)
        for probe in (release_q, secret_q, pvc_q):
            if not probe.ok:
                raise RuntimeError(
                    f"clean probe failed (exit={probe.exit_code}): "
                    f"{probe.stderr.strip() or probe.stdout.strip()}"
                )
        evidence.leftover_releases = sorted(
            _helm_release_names(release_q) & set(CLEANUP_RELEASES)
        )
        evidence.leftover_secrets = sorted(
            _resource_names(secret_q) & set(CLEANUP_SECRETS)
        )
        names = _resource_names(pvc_q)
        evidence.protected_pvcs = sorted(name for name in names if _pvc_protected(name))
        evidence.leftover_pvcs = sorted(
            name for name in names if not _pvc_protected(name)
        )
        return not (
            evidence.leftover_releases
            or evidence.leftover_secrets
            or evidence.leftover_pvcs
        )

    try:
        WaitHelper(timeout=poll_timeout, interval=interval).until_true(_probe)
    except WaitTimeout:
        pass  # 最后快照留在 evidence，A0 断言给出具体残留项
    return evidence


# ---------- 证书 secret 重建（secret plan 内嵌于本用例 CERT_SECRET_PLAN） ----------
CERTS_DIR = "/root/sdp/certs"
# (secret 名, 类型, ((secret key, 证书文件名), ...))；key 命名是 chart volume 挂载契约，禁改
CERT_SECRET_PLAN: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    ("console-ingress-tls", "tls", (("tls.crt", "console.crt"), ("tls.key", "console.key"))),
    (
        "console-tls",
        "generic",
        (("ca.crt", "ca.crt"), ("server.crt", "console.crt"), ("server.key", "console.key")),
    ),
    ("hub-tls", "generic", (("ca.crt", "ca.crt"), ("server.crt", "hub.crt"), ("server.key", "hub.key"))),
    (
        "hub-keycloak-tls",
        "generic",
        (("ca.crt", "ca.crt"), ("tls.crt", "hub-keycloak-http.crt"), ("tls.key", "hub-keycloak-http.key")),
    ),
    ("sdp-ca", "generic", (("ca.crt", "ca.crt"),)),
)


@dataclass
class CertEvidence:
    """Certificate secret rebuild record; ``secrets_created`` follows CERT_SECRET_PLAN order."""

    steps: list[SSHResult] = field(default_factory=list)
    secrets_created: list[str] = field(default_factory=list)


def create_certs(executor: SSHExecutor, namespace: str, timeout: float) -> CertEvidence:
    """Rebuild the five TLS/CA secrets from the cert files under CERTS_DIR.

    Idempotent: every secret goes through ``create secret --dry-run=client -o yaml |
    kubectl apply -f -``, so the cluster always converges to the cert files (the
    single source of truth) even when a secret already exists. Pairs with
    clean_sdp (which deletes the same five names) to close the fresh-install loop.
    """
    evidence = CertEvidence()
    ns = shlex.quote(namespace)

    # 证书文件就位守卫：接线位置在 check_prerequisites 之后（已 SKIP 过缺失场景），
    # 这里再探一次让函数独立可复用；-s 拒绝空文件（截断的证书会被 helm 挂载期才暴露）。
    names = sorted({filename for _, _, mapping in CERT_SECRET_PLAN for _, filename in mapping})
    probe = executor.execute(
        f"for f in {' '.join(names)}; do [ -s {shlex.quote(CERTS_DIR)}/$f ] || "
        f'echo "missing: $f"; done',
        timeout=timeout,
    )
    evidence.steps.append(probe)
    missing = [
        line.removeprefix("missing: ")
        for line in probe.stdout.splitlines()
        if line.startswith("missing: ")
    ]
    if missing or not probe.ok:
        raise RuntimeError(
            f"cert files not usable under {CERTS_DIR}: "
            f"{', '.join(missing) or f'probe failed (exit={probe.exit_code})'}"
        )

    # 证书 secret 落在目标 ns：全新集群 ns 尚不存在（create_certs 先于部署 ns 创建执行），
    # 幂等建 ns 兜底
    _run_step(
        executor,
        f"kubectl create ns {ns} --dry-run=client -o yaml | kubectl apply -f -",
        evidence,
        timeout,
    )

    for secret, secret_type, mapping in CERT_SECRET_PLAN:
        if secret_type == "tls":
            params = (
                f"--cert={shlex.quote(CERTS_DIR)}/{mapping[0][1]} "
                f"--key={shlex.quote(CERTS_DIR)}/{mapping[1][1]}"
            )
        else:
            params = " ".join(
                f"--from-file={key}={shlex.quote(CERTS_DIR)}/{filename}"
                for key, filename in mapping
            )
        _run_step(
            executor,
            f"kubectl create secret {secret_type} {shlex.quote(secret)} -n {ns} "
            f"{params} --dry-run=client -o yaml | kubectl apply -f -",
            evidence,
            timeout,
        )
        evidence.secrets_created.append(secret)

    verify = executor.execute(
        f"kubectl get secret {' '.join(shlex.quote(s) for s in evidence.secrets_created)} "
        f"-n {ns} -o name",
        timeout=timeout,
    )
    evidence.steps.append(verify)
    if not verify.ok:
        raise RuntimeError(
            f"post-create secret verification failed (exit={verify.exit_code}): "
            f"{verify.stderr.strip() or verify.stdout.strip()}"
        )
    return evidence


def assert_certs_present(
    executor: SSHExecutor, namespace: str, timeout: float
) -> CertEvidence:
    """增量模式证书在位断言：五个 TLS/CA secret 存在即过（A-inc）。

    只锚定「在位」不校验内容——内容漂移由 post_verify 的 A-gateway 入口探针
    与 e2e TLS 路径兜底；缺失即 FAIL 带清单，改回 full 重跑即自愈。
    """
    evidence = CertEvidence()
    ns = shlex.quote(namespace)
    secrets = sorted({name for name, _, _ in CERT_SECRET_PLAN})
    probe = executor.execute(
        f"for s in {' '.join(shlex.quote(n) for n in secrets)}; do "
        f'kubectl get secret $s -n {ns} >/dev/null 2>&1 || echo "missing: $s"; done',
        timeout=timeout,
    )
    evidence.steps.append(probe)
    missing = [
        line.removeprefix("missing: ")
        for line in probe.stdout.splitlines()
        if line.startswith("missing: ")
    ]
    if missing or not probe.ok:
        raise RuntimeError(
            f"A-inc: incremental deploy (clean_before_install=false) requires "
            f"existing cert secrets, "
            f"missing={missing} (run a full deploy first)"
        )
    return evidence


# ---------- 集群监控栈（告警评估链路）：按集群形态分两路 ----------

MONITORING_STACK_NS = "monitoring"  # 集群监控栈固定 ns（集群级设施，与 chart 交付边界分离）
MONITORING_STACK_RELEASE = "kube-prometheus-stack"  # 自装路径的 helm release 名（亦为其 ruleSelector 的 release 标签约定值）
# chart 获取：节点直连 prometheus-community.github.io / github releases 均不可达
# （国内网络，helm repo add 卡死实测）；ghcr.io OCI 源从部署驱动侧可达。故 chart
# 由驱动侧 helm pull（OCI）后 scp 上节点、节点 install 本地包——与三组件 chart
# 经版本包 scp 的部署形态一致。版本钉扎：空 = 用 DEFAULT（真跑验证过的版本）。
MONITORING_CHART_OCI = "oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack"
DEFAULT_MONITORING_CHART_VERSION = "62.7.0"
# 自装安装/就绪等待的专用 SSH 命令超时：节点拉 quay.io 镜像实测 ~240KB/s，
# pre-install admission job 单镜像拉取 2-4min，helm hook 等待 --timeout 10m，
# SSH 命令上限同步放大（wait_resources_timeout 120s 是资源恢复轮询语义，不覆盖）。
MONITORING_INSTALL_TIMEOUT = 900.0


def detect_prometheus_operator(executor: SSHExecutor, timeout: float) -> bool:
    """集群是否已有 prometheus-operator（CRD + operator deployment 双条件）。

    只查 CRD 不够：监控栈卸载（helm uninstall）普遍不回收 CRD，残留 CRD 会让
    路径 a 误选——规则/SM 仍随 chart 下发，但 operator 已删、无人消费，告警链路
    静默失效。operator deployment 名含 prometheus-operator（CCE 插件与
    kube-prometheus-stack 命名均满足）。
    """
    probe = executor.execute(
        "kubectl get crd prometheuses.monitoring.coreos.com >/dev/null 2>&1 "
        "&& kubectl get deploy -A --no-headers 2>/dev/null | grep -q prometheus-operator "
        "&& echo OPERATOR-OK",
        timeout=timeout,
    )
    return "OPERATOR-OK" in probe.stdout


def wire_sdp_alerts_helm_sets(plan: DeployPlan, labels: str) -> None:
    """下发 sdp 告警规则的 helm 参数（alerting.rules.* 通道）。

    两条集群形态路径共用：PrometheusRule 随 hub chart 渲染，标签经
    alerting.rules.labels 通道注入，值须匹配消费方 operator 的 ruleSelector
    （CCE 监控插件要求 role=operator-prometheus；kube-prometheus-stack 默认
    release=<release 名>）。同时开 hub 自身 /metrics 抓取（alerting.metrics.*，
    ServiceMonitor 与 PrometheusRule 同属 monitoring.coreos.com/v1、同一
    operator 前提，无需单独探测）。
    """
    plan.helm_sets.extend(
        ("--set", "alerting.rules.enabled=true", "--set", "alerting.metrics.enabled=true")
    )
    for pair in labels.split():
        plan.helm_sets.extend(("--set", f"alerting.rules.labels.{pair}"))


def wire_sdp_alert_delivery(
    executor: SSHExecutor, namespace: str, webhook_url: str, timeout: float
) -> dict[str, Any]:
    """下发告警投递目标（AlertmanagerConfig CR，severity 单通道全路由）。

    消费 config `alerting_delivery_webhook_url`（空则主流程不调用本函数）：
    webhook URL 是环境级配置，属集群监控栈边界，不进 chart、不随版本包分发
    （与 Gateway 级资源同边界）；CR 经 operator 消费（alertmanagerConfigSelector
    约定见 hub 仓 scripts/alerting/alertmanager-config.example.yaml——CCE 插件
    要求 alertmanager-instance 标签、namespaceSelector 全 ns；自装 kps 由安装
    sets 全捡）。manifest 驱动侧生成（URL 不落盘为独立文件），apply 幂等可重复。
    真实投递以目标系统收到为准（用例门控的是收发链路层）。
    """
    manifest = f"""apiVersion: monitoring.coreos.com/v1
kind: AlertmanagerConfig
metadata:
  name: sdp-alert-delivery
  namespace: {namespace}
  labels:
    alertmanager-instance: alertmanager
spec:
  route:
    groupBy: [alertname, severity]
    groupWait: 30s
    groupInterval: 5m
    repeatInterval: 12h
    receiver: sdp-webhook
  receivers:
    - name: sdp-webhook
      webhookConfigs:
        - url: {webhook_url.strip()}
          sendResolved: true
"""
    steps: list[dict[str, Any]] = []
    write = executor.execute(
        f"cat <<'SDP-AM-EOF' > /tmp/sdp-alert-delivery.yaml\n{manifest}SDP-AM-EOF\necho MANIFEST-WRITTEN",
        timeout=30,
    )
    steps.append({"step": "write_manifest", "ok": "MANIFEST-WRITTEN" in write.stdout})
    assert "MANIFEST-WRITTEN" in write.stdout, f"manifest write failed:\n{write.stderr}"

    apply_cmd = executor.execute(
        "kubectl apply -f /tmp/sdp-alert-delivery.yaml && rm -f /tmp/sdp-alert-delivery.yaml",
        timeout=timeout,
    )
    steps.append(
        {"step": "apply_alertmanagerconfig", "ok": apply_cmd.exit_code == 0}
    )
    assert apply_cmd.exit_code == 0, (
        f"AlertmanagerConfig apply failed:\n{apply_cmd.stdout}\n{apply_cmd.stderr}"
    )
    return {"steps": steps, "namespace": namespace}


def ensure_cluster_monitoring_stack(
    executor: SSHExecutor, timeout: float, chart_version: str = ""
) -> dict[str, Any]:
    """路径二：集群无 prometheus 时自装 kube-prometheus-stack 全栈（评估+Alertmanager）。

    chart 获取走"驱动侧 OCI pull → scp 上节点 → 节点 install 本地包"：节点直连
    prometheus-community.github.io / github releases 实测不可达（helm repo add
    卡死），ghcr.io 经部署驱动侧网络可拉——与三组件 chart 经版本包 scp 的部署
    形态一致。复刻 k8s-install install_prometheus 的 chart 与约定（monitoring ns）；
    不含 Grafana NodePort 接线（那是 k8s-install 场景的附加项）。幂等：release
    已存在走 helm upgrade。
    """
    steps = []
    version = chart_version or DEFAULT_MONITORING_CHART_VERSION
    # 残留 CRD 清理：旧监控栈卸载普遍不回收 CRD，其字段被旧 field manager 持有
    # （实测 CCE 插件残留 CRD 让 helm 的 server-side apply 冲突退出）。走到本
    # 函数的前提 = detect_prometheus_operator 为假（CRD 或 operator deployment
    # 缺失）——CRD 在而 operator deployment 不在即残留态，CRD 已无活管理者，
    # 删除安全；级联删除的 CR 对象（PrometheusRule/SM/CR 实例）随后由本函数
    # 安装的栈与平台 chart 重新下发。
    leftover = executor.execute(
        "kubectl get crd prometheuses.monitoring.coreos.com "
        ">/dev/null 2>&1 && echo CRD-LEFTOVER || echo CRD-ABSENT",
        timeout=60,
    )
    if "CRD-LEFTOVER" in leftover.stdout:
        purge = executor.execute(
            "kubectl delete crd "
            "alertmanagerconfigs.monitoring.coreos.com "
            "alertmanagers.monitoring.coreos.com "
            "podmonitors.monitoring.coreos.com probes.monitoring.coreos.com "
            "prometheuses.monitoring.coreos.com prometheusrules.monitoring.coreos.com "
            "servicemonitors.monitoring.coreos.com thanosrulers.monitoring.coreos.com "
            "--ignore-not-found && echo CRD-PURGED",
            timeout=300,
        )
        steps.append(purge)
        assert "CRD-PURGED" in purge.stdout, f"leftover CRD purge failed:\n{purge.stdout}\n{purge.stderr}"

    with tempfile.TemporaryDirectory() as tmp:
        pull = subprocess.run(
            ["helm", "pull", MONITORING_CHART_OCI, "--version", version, "-d", tmp],
            capture_output=True, text=True, check=False,
        )
        assert pull.returncode == 0, (
            f"helm pull {MONITORING_CHART_OCI} --version {version} failed "
            "(deploy-driver side network):\n{pull.stdout}\n{pull.stderr}"
        )
        local_tgz = Path(tmp) / f"{MONITORING_STACK_RELEASE}-{version}.tgz"
        assert local_tgz.is_file(), f"chart tgz not found after pull: {pull.stdout}"
        remote_tgz = f"/tmp/{MONITORING_STACK_RELEASE}-{version}.tgz"
        executor.scp_via_jump(str(local_tgz), remote_tgz)
        steps.append({"pull": version, "remote": remote_tgz})

        # CRD 显式安装：节点 helm 为 v4——v4 不再自动安装 chart 的 crds/ 目录
        # （实测 fresh install "成功"但 CRD 缺失，Alertmanager/ServiceMonitor CR
        # 全部 mapping not found）。先解包 crds/ server-side apply（force-
        # conflicts 覆盖任何残留 field manager），再走 helm upgrade --install。
        # 两种 tgz 的 CRD 位置不同：ghcr OCI 包在 charts/crds/crds/（子 chart
        # 形态）、github release 包在顶层 crds/——find 兜底兼容。
        executor.execute("rm -rf /tmp/kps-crds && mkdir -p /tmp/kps-crds", timeout=30)
        unpack = executor.execute(
            f"tar -xzf {shlex.quote(remote_tgz)} -C /tmp/kps-crds && "
            f"CRD_DIR=$(find /tmp/kps-crds/{MONITORING_STACK_RELEASE} -type d "
            f"-path '*charts/crds/crds*' | head -1); "
            f'[ -z "$CRD_DIR" ] && CRD_DIR=/tmp/kps-crds/{MONITORING_STACK_RELEASE}/crds; '
            f'kubectl apply --server-side --force-conflicts -f "$CRD_DIR" && echo CRDS-APPLIED',
            timeout=MONITORING_INSTALL_TIMEOUT,
        )
        steps.append(unpack)
        assert "CRDS-APPLIED" in unpack.stdout, (
            f"CRD install failed:\n{unpack.stdout}\n{unpack.stderr}"
        )

        # selector 全捡（NilUsesHelmValues=false）：kube-prometheus-stack 默认给
        # ruleSelector/serviceMonitorSelector 自动加 release=<release> 标签要求——
        # 平台 PrometheusRule/SM 的标签通道随 hub chart 发车前不存在，全捡让规则
        # 无需标签即被消费（chart 发车后标签通道照常注入，全捡模式下依然兼容）。
        # Grafana 禁用：验证目标=评估+投递，看板非必需（省安装时间与资源）。
        # --timeout 10m：pre-install admission job 要拉 operator 镜像（节点
        # quay.io 链路慢），默认 5min 等待实测不足。失败态（failed/pending）
        # release 无状态可弃，先卸载保幂等重装；deployed 态不卸（真升级路径）。
        # 镜像注册表替换：节点直连 registry.k8s.io 必堵（certgen 镜像
        # ImagePullBackOff 实锤）、quay.io 慢（240KB/s）→ 全家桶经 m.daocloud.io
        # 镜像代理（registry.k8s.io/quay.io 双覆盖，实测存活）；admission
        # webhook 非验证目标直接禁用（其 certgen job 是首个卡死点）——
        # tls.enabled 必须同关：operator 的 tls-secret volume 由 certgen secret
        # 供给（chart 双键联动），只关 admissionWebhooks 会 MountVolume 死锁
        # （secret 恒不存在）。
        install = executor.execute(
            f"helm list -n {MONITORING_STACK_NS} | grep '^kube-prometheus-stack' "
            f"| grep -qE 'failed|pending-install' "
            f"&& helm uninstall {MONITORING_STACK_RELEASE} -n {MONITORING_STACK_NS} >/dev/null 2>&1; "
            f"helm upgrade --install {MONITORING_STACK_RELEASE} "
            f"{shlex.quote(remote_tgz)} "
            f"-n {MONITORING_STACK_NS} --create-namespace --timeout 10m "
            f"--set prometheusOperator.admissionWebhooks.enabled=false "
            f"--set prometheusOperator.tls.enabled=false "
            f"--set prometheusOperator.image.registry=m.daocloud.io/quay.io "
            f"--set prometheusOperator.prometheusConfigReloader.image.registry=m.daocloud.io/quay.io "
            f"--set alertmanager.alertmanagerSpec.image.registry=m.daocloud.io/quay.io "
            f"--set prometheus.prometheusSpec.image.registry=m.daocloud.io/quay.io "
            f"--set kube-state-metrics.image.registry=m.daocloud.io/registry.k8s.io "
            f"--set prometheus-node-exporter.image.registry=m.daocloud.io/quay.io "
            f"--set prometheus.prometheusSpec.ruleSelectorNilUsesHelmValues=false "
            f"--set prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues=false "
            f"--set alertmanager.alertmanagerSpec.alertmanagerConfigSelectorNilUsesHelmValues=false "
            f"--set grafana.enabled=false",
            timeout=MONITORING_INSTALL_TIMEOUT,
        )
        steps.append(install)
        assert install.exit_code == 0, (
            "monitoring stack install failed:\n"
            f"{install.stdout}\n{install.stderr}"
        )
        cleanup = executor.execute(f"rm -f {shlex.quote(remote_tgz)}", timeout=30)
        steps.append(cleanup)

    # 就绪等待而非仅 CRD 存在：CRD 残留场景（旧栈卸载未回收）下 CRD 恒在，
    # operator deployment 可用才是消费链路成立的信号。选择器用 set-based in
    # 列表：kube-prometheus-stack 的 operator 标签带 release 前缀
    # （app.kubernetes.io/name=kube-prometheus-stack-prometheus-operator），
    # 与 CCE 插件等其它发行形态（无前缀）并存。
    ready = executor.execute(
        f"kubectl wait deploy -n {MONITORING_STACK_NS} "
        f"--for=condition=available --timeout=300s "
        f"--selector='app.kubernetes.io/name in (prometheus-operator,kube-prometheus-stack-prometheus-operator)' "
        f"&& echo OPERATOR-READY",
        timeout=MONITORING_INSTALL_TIMEOUT,
    )
    steps.append(ready)
    assert "OPERATOR-READY" in ready.stdout, (
        "monitoring stack installed but operator deployment not available "
        "(see evidence.monitoring.steps)"
    )
    return {"steps": steps, "installed": True, "chart_version": version}


# ---------- 部署组合矩阵（2×2 = db_mode × registry_mode；用例独立 = 每例完整 clean→部署→收敛） ----------
# combo token 既是 active_combos 配置键也是 parametrize id（单一真源；ASCII 保证 -k 过滤、
# 终端与报告兼容）。维度语义：local=随平台部署的自建实例、remote=外部托管实例。
# 中文对照：database-local=自建PG database-remote=外部PG
# registry-remote=外部仓库 registry-local=自建Harbor。
DB_TOKENS = {"local": "database-local", "remote": "database-remote"}
REGISTRY_TOKENS = {"remote": "registry-remote", "local": "registry-local"}
def combo_token(db_mode: str, registry_mode: str, artifact_nfs: bool = False) -> str:
    """Stable combo token used in ``default.common.active_combos``.

    Shape: ``<database-local|database-remote>_<registry-local|registry-remote>
    [_artifact-nfs]``。``_artifact-nfs`` 后缀 = 制品 PVC 挂外部 NFS 静态 PV
    （存储对接场景，与 db×registry 正交，仅按需具名组合）。
    """
    token = f"{DB_TOKENS[db_mode]}_{REGISTRY_TOKENS[registry_mode]}"
    return f"{token}_artifact-nfs" if artifact_nfs else token


def resolve_db_config(common_config: Any, db_mode: str, namespace: str) -> Any:
    """Return the effective DbConfig for the combo; SKIP when its block is unconfigured.

    ``db_mode=local`` 对接 hub chart 默认 value 装出的集群内 PG：探针地址按
    chart 服务名常量派生 ``postgres.<ns>.svc``（其余连接参数用 DbConfig 模型
    默认），不进配置。"""
    if db_mode == "remote":
        db = common_config.db_external
        if not db.host:
            pytest.skip(
                "db_mode=remote but db_external.host is empty (edit config.yaml)"
            )
        return db
    return DbConfig(host=f"postgres.{namespace}.svc")


def resolve_registry_targets(
    common_config: Any, registry_mode: str
) -> tuple[str, str]:
    """Return ``(addr, project)`` for the combo's registry; SKIP when unconfigured."""
    if registry_mode == "remote":
        if not common_config.registry_addr or not common_config.registry_project:
            pytest.skip("registry_addr/registry_project not configured in default.common")
        return common_config.registry_addr, common_config.registry_project
    harbor = common_config.registry_harbor
    if not harbor.addr or not harbor.project:
        pytest.skip("registry_harbor.addr/project not configured in default.common")
    return harbor.addr, harbor.project


# ---- NFS 制品盘组合（artifact_nfs=True）：外部 NFS → 静态 PV → RWX 制品 PVC ----


def check_artifact_nfs_reachable(
    executor: SSHExecutor, server: str, timeout: float
) -> tuple[bool, str]:
    """只读探测：部署节点 → NFS 服务端 2049 TCP 可达（组合前置，缺连通确定性失败）。

    部署节点与集群同 VPC：节点侧可达是集群侧挂载的必要前提；2049 单端口探测
    配合 PV mountOptions vers=4.1（只走 2049，不依赖 rpcbind/mountd 端口面）。
    """
    probe = executor.execute(
        f"timeout 5 bash -c 'exec 3<>/dev/tcp/{shlex.quote(server)}/2049' "
        "&& echo OPEN || echo CLOSED",
        timeout=timeout,
    )
    ok = "OPEN" in probe.stdout and "CLOSED" not in probe.stdout
    return ok, probe.stdout.strip()


NFS_MOUNT_OPTIONS = "vers=4.1,hard,timeo=600,retrans=2"


def ensure_nfs_utils(executor: SSHExecutor, timeout: float) -> None:
    """部署链硬依赖 nfs-utils（mount.nfs）预检查与自举安装。

    部署节点的真实 mount 预检与集群节点的 kubelet NFS 挂载都依赖它：
    部署节点缺失则按 ensure_node_tools 同款纪律自举安装（yum/apt 按发行版
    探测），仍缺失即 ``pytest.fail``——NFS 组合缺 mount.nfs 的部署必然卡在
    ContainerCreating，早失败省掉整轮半程部署。集群节点侧的覆盖不在此处
    （部署链无节点 SSH 面），由收敛断言的 FailedMount 信息兜底。
    """
    probe = executor.execute(
        "command -v mount.nfs >/dev/null 2>&1"
        " || ls /sbin/mount.nfs* /usr/sbin/mount.nfs* >/dev/null 2>&1"
        " && echo PRESENT || echo MISSING",
        timeout=timeout,
    )
    if "PRESENT" in probe.stdout:
        return
    install = executor.execute(
        "command -v yum >/dev/null 2>&1 && yum install -y nfs-utils"
        " || command -v dnf >/dev/null 2>&1 && dnf install -y nfs-utils"
        " || command -v apt-get >/dev/null 2>&1 && apt-get install -y nfs-common",
        timeout=timeout,
    )
    verify = executor.execute(
        "command -v mount.nfs >/dev/null 2>&1"
        " || ls /sbin/mount.nfs* /usr/sbin/mount.nfs* >/dev/null 2>&1"
        " && echo PRESENT || echo MISSING",
        timeout=timeout,
    )
    if "PRESENT" not in verify.stdout:
        pytest.fail(
            "nfs-utils (mount.nfs) missing on the deploy node and bootstrap "
            f"install failed (exit={install.exit_code}): "
            f"{(install.stderr or install.stdout).strip()}; "
            "install nfs-utils manually or drop the artifact-nfs combo"
        )


def check_artifact_nfs_real_mount(
    executor: SSHExecutor, server: str, path: str, timeout: float
) -> None:
    """真实 mount 预检：部署节点按 PV 同款 mountOptions 实挂 NFS export。

    TCP 2049 探测只证明端口可达；export 权限、NFS 版本协商、mountOptions
    合法性、客户端 nfs-utils 这些只有真挂一次才知道。失败信息按确定性错误
    给出行动指引（nfs-utils / 导出权限 / vers 不匹配 / 防火墙）。
    """
    mnt = f"/tmp/sdp-nfs-probe-{int(time.time())}"
    probe = executor.execute(
        f"mkdir -p {shlex.quote(mnt)}"
        f" && mount -t nfs -o {shlex.quote(NFS_MOUNT_OPTIONS)}"
        f" {shlex.quote(server)}:{shlex.quote(path)} {shlex.quote(mnt)}"
        f" && touch {shlex.quote(mnt)}/.sdp-deploy-probe"
        f" && umount {shlex.quote(mnt)}"
        f" && rmdir {shlex.quote(mnt)}"
        " && echo MOUNT-OK || echo MOUNT-FAIL",
        timeout=timeout,
    )
    if "MOUNT-OK" not in probe.stdout:
        detail = (probe.stderr or probe.stdout).strip()
        pytest.fail(
            f"A-nfs: real-mount probe failed for {server}:{path} "
            f"(mount -t nfs -o {NFS_MOUNT_OPTIONS}): {detail!r}. "
            "Check: nfs-utils present on the node; export allows this host "
            "and the cluster nodes; server supports NFSv4.1 (vers=4.1); "
            "no firewall between node and server on port 2049"
        )


def reset_released_static_pv(
    executor: SSHExecutor, pv_name: str, timeout: float
) -> None:
    """Retain 静态 PV 跨 combo 复用卫生：释放上一轮残留的 claimRef。

    每个 combo 都跑全量 clean→deploy：helm uninstall 删 PVC 后，Retain 静态 PV
    进入 Released 且 claimRef 仍指旧 PVC，chart 重新 apply 的 PVC 永不绑定
    （组合第二次跑必挂）。Released → 移除 claimRef 复位为 Available；首次部署
    （PV 不存在）与 Available/Bound 之外的状态不动、原样透出。
    """
    probe = executor.execute(
        f"phase=$(kubectl get pv {shlex.quote(pv_name)} -o jsonpath='{{.status.phase}}' 2>/dev/null); "
        'case "$phase" in '
        "Released) "
        f"kubectl patch pv {shlex.quote(pv_name)} --type json "
        "-p '[{\"op\":\"remove\",\"path\":\"/spec/claimRef\"}]' >/dev/null "
        '&& echo CLAIMREF-CLEARED;; '
        '""|null) echo PV-ABSENT;; '
        '*) echo "PV-PHASE:$phase";; '
        "esac",
        timeout=timeout,
    )
    out = probe.stdout.strip()
    if not probe.ok or ("CLAIMREF-CLEARED" not in out and "PV-ABSENT" not in out and "PV-PHASE:Available" not in out and "PV-PHASE:Bound" not in out):
        raise RuntimeError(
            f"A-nfs: static PV {pv_name} not reusable (phase probe: {out!r}, "
            f"stderr: {probe.stderr.strip()!r}); Retain PV stuck in Released "
            "blocks chart PVC binding"
        )


def get_artifacts_pvc(
    executor: SSHExecutor, namespace: str, timeout: float
) -> dict[str, Any]:
    """读制品 PVC 绑定态：bound / volumeName / accessModes（kubectl -o json）。

    名字按 ``*-artifacts`` 后缀匹配（chart 制品 PVC 命名 = ``<component>-artifacts``），
    namespace 内有且仅有一个；查不到即不绑定态。
    """
    q = executor.execute(
        f"kubectl get pvc -n {shlex.quote(namespace)} -o json", timeout=timeout
    )
    if not q.ok:
        return {"bound": False, "volume_name": "", "access_modes": [], "detail": q.stderr.strip()}
    items = [
        item
        for item in json.loads(q.stdout).get("items", [])
        if item.get("metadata", {}).get("name", "").endswith("-artifacts")
    ]
    if len(items) != 1:
        return {
            "bound": False,
            "volume_name": "",
            "access_modes": [],
            "detail": f"expected exactly 1 *-artifacts PVC, found {len(items)}",
        }
    data = items[0]
    status = data.get("status", {})
    return {
        "bound": status.get("phase") == "Bound",
        "volume_name": data.get("spec", {}).get("volumeName", ""),
        "access_modes": list(status.get("accessModes") or []),
        "detail": "",
    }


def resolve_runner_image_tag(
    executor: SSHExecutor, runner_pkg: Any, timeout: float
) -> str:
    """Resolve the runner image tag (SemVer.stamp) from inside the runner
    delivery package (the chart copy build.sh renders at pack time).

    The version-matrix runner key is a deployment fact: both ends of the
    upgrade reconciliation (op.Detail and the new runner's agent_version)
    must equal the image tag. The chart default renders the bare SemVer from
    versions.yaml, but bare SemVer and immutable image tags are different
    version namespaces — injecting the bare value would leave ReconcileUpgrade
    mismatching forever and the patched image unpullable. Empty on resolution
    failure (deployment proceeds with the chart default; the gated real-upgrade
    test then SKIPs instead of failing the whole deployment).
    """
    r = executor.execute(
        f"tar -tzf {shlex.quote(runner_pkg.path)} | grep -oE "
        f"'images/software-distribution-platform-runner-[^/ ]+\\.tar' | head -1",
        timeout=timeout,
    )
    m = re.search(r"images/software-distribution-platform-runner-(.+)\.tar", r.stdout)
    return m.group(1) if m else ""


def db_helm_sets(db: Any) -> list[str]:
    """helm --set tokens injecting the external DB into hub and keycloak.

    Only used for ``db_mode=remote``; the local path relies on the chart
    defaults (postgres.sdp-workflow.svc, which deploy_postgresql provides).
    """
    return [
        "--set", f"postgres.host={db.host}",
        "--set", f"postgres.port={db.port}",
        "--set", f"postgres.user={db.user}",
        "--set", f"postgres.pwd={db.password}",
        "--set", f"postgres.dbname={db.dbname}",
        "--set", f"postgres.sslmode={db.sslmode}",
        "--set", f"keycloak.database.hostname={db.host}",
        "--set", f"keycloak.database.port={db.port}",
        "--set", f"keycloak.database.username={db.user}",
        "--set", f"keycloak.database.password={db.password}",
        "--set", f"keycloak.database.database={db.dbname}",
    ]


def _extra_sets_value(common_config: Any, key: str) -> str:
    """Extract one ``k=v`` value from ``helm_extra_sets`` (space-separated)."""
    for token in common_config.helm_extra_sets.split():
        if token.startswith(f"{key}="):
            return token.split("=", 1)[1]
    return ""


def _pods_ready(
    executor: SSHExecutor, namespace: str, selector: str, timeout: float
) -> bool:
    """True when at least one pod matches the selector and every pod is ready."""
    pods = executor.execute(
        f"kubectl get pods -n {shlex.quote(namespace)} -l {shlex.quote(selector)} -o json",
        timeout=timeout,
    )
    payload = _parse_json(pods.stdout) if pods.ok else {}
    items = [item for item in payload.get("items", []) if isinstance(item, dict)]
    return bool(items) and all(
        item.get("status", {}).get("phase") == "Running"
        and bool(item.get("status", {}).get("containerStatuses"))
        and all(
            bool(container.get("ready"))
            for container in item.get("status", {}).get("containerStatuses", [])
        )
        for item in items
    )


def render_pg_manifest(
    namespace: str, image_ref: str, pull_secret: str, storage_class: str
) -> str:
    """Fill PG_MANIFEST_TEMPLATE; empty ``storage_class`` omits the storageClassName line."""
    sc_line = f"  storageClassName: {storage_class}\n" if storage_class else ""
    return (
        PG_MANIFEST_TEMPLATE.replace("__NAMESPACE__", namespace)
        .replace("__PG_IMAGE__", image_ref)
        .replace("__PULL_SECRET__", pull_secret)
        .replace("__PG_STORAGE_CLASS__\n", sc_line)
    )


def deploy_postgresql(
    executor: SSHExecutor,
    namespace: str,
    image_ref: str,
    pull_secret: str,
    storage_class: str,
    timeout: float,
    wait_timeout: float,
) -> DeployEvidence:
    """Deploy the in-cluster postgres（安装动作真源=scripts/postgresql/install-postgresql.sh）.

    The rendered manifest stays in the test module (image/storage-class/namespace
    are case inputs); install + rollout wait + timeout diagnostics live in the
    script, uploaded to the node before execution. A script timeout is not a
    hard failure — the final state is left to the caller's A-pg assertion.
    """
    evidence = DeployEvidence()
    manifest = render_pg_manifest(namespace, image_ref, pull_secret, storage_class)
    remote_manifest = "/tmp/sdp-pg-manifest.yaml"
    _run_step(
        executor,
        f"cat > {remote_manifest} <<'PGEOF'\n{manifest}\nPGEOF",
        evidence,
        timeout,
    )
    _upload_script(
        executor,
        POSTGRESQL_SCRIPTS_DIR / "install-postgresql.sh",
        POSTGRESQL_REMOTE_DIR,
        "install-postgresql.sh",
        timeout,
    )
    try:
        # 脚本内含收敛轮询，SSH 命令超时须覆盖总时长；PG 首启（PVC 挂载 + 镜像
        # 拉取 + 初始化）实测超过资源收敛默认窗口，取两者较大值
        pg_timeout = max(wait_timeout, 300)
        install = executor.execute(
            f"bash {shlex.quote(POSTGRESQL_REMOTE_DIR)}/install-postgresql.sh "
            f"--manifest {shlex.quote(remote_manifest)} "
            f"--namespace {shlex.quote(namespace)} --deployment postgres "
            f"--timeout {int(pg_timeout)}",
            timeout=timeout + pg_timeout,
        )
        evidence.steps.append(install)
    finally:
        executor.execute(f"rm -f {remote_manifest}", timeout=timeout)
    return evidence


PULL_SECRET_NAME = "sdp-registry-auth"

_PULL_SECRET_SCRIPT = """\
import base64, json, os, subprocess
HOST = "__REGISTRY_HOST__"
cfg_path = os.path.join(
    os.environ.get("DOCKER_CONFIG", os.path.expanduser("~/.docker")), "config.json")
auth = None
try:
    data = json.load(open(cfg_path))
    for key, entry in (data.get("auths") or {}).items():
        if HOST in key:
            auth = entry.get("auth")
            break
except Exception:
    pass
if not auth:
    probe = subprocess.run(
        ["kubectl", "-n", "__HARBOR_NS__", "get", "secret", "harbor-core-envvars",
         "-o", "jsonpath={.data.HARBOR_ADMIN_PASSWORD}"],
        capture_output=True, text=True)
    if probe.returncode == 0 and probe.stdout.strip():
        pwd = base64.b64decode(probe.stdout.strip()).decode()
        auth = base64.b64encode(("admin:" + pwd).encode()).decode()
if not auth:
    raise SystemExit("no pull credentials for " + HOST)
user, pwd = base64.b64decode(auth).decode().split(":", 1)
secret = {
    "apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/dockerconfigjson",
    "metadata": {"name": "__SECRET_NAME__", "namespace": "__NAMESPACE__"},
    "data": {".dockerconfigjson": base64.b64encode(json.dumps(
        {"auths": {HOST: {"username": user, "password": pwd, "auth": auth}}}).encode()).decode()},
}
print(json.dumps(secret))
"""


def ensure_pull_secret(
    executor: SSHExecutor,
    namespace: str,
    registry_host: str,
    timeout: float,
    harbor_ns: str = "harbor",
) -> str:
    """Idempotently converge the registry pull secret; credentials never leave the node.

    Credential source (first match wins): the node's docker/nerdctl config.json
    auth entry for the registry host (manual or deploy_harbor's auto login),
    else the harbor-core-envvars secret's random admin password (self-hosted
    harbor). The remote script only prints the generated Secret manifest into
    ``kubectl apply -f -``, so no credential appears in the command string kept
    in evidence. Returns the secret name; the default SA patch below mirrors the
    env 真源 pg_phase (patch failure tolerated with the result recorded).
    """
    script = (
        _PULL_SECRET_SCRIPT.replace("__REGISTRY_HOST__", registry_host)
        .replace("__HARBOR_NS__", harbor_ns)
        .replace("__SECRET_NAME__", PULL_SECRET_NAME)
        .replace("__NAMESPACE__", namespace)
    )
    result = executor.execute(
        f"python3 - <<'PSEOF' | kubectl apply -f -\n{script}\nPSEOF", timeout=timeout
    )
    if not result.ok:
        raise RuntimeError(
            f"pull secret creation failed for {registry_host}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    ns = shlex.quote(namespace)
    sa_patch = executor.execute(
        f"kubectl patch serviceaccount default -n {ns} "
        f"-p '{{\"imagePullSecrets\":[{{\"name\":\"{PULL_SECRET_NAME}\"}}]}}'",
        timeout=timeout,
    )
    return PULL_SECRET_NAME if sa_patch.ok else f"{PULL_SECRET_NAME} (SA patch failed)"


def align_realm_admin_password(
    executor: SSHExecutor,
    api_base_url: str,
    admin_password: str,
    timeout: float,
) -> SSHResult:
    """Align sdp-realm admin password to the deploy truth source after converge.

    根因（2026-12-09 两次实证）：--import-realm 对已存在 realm skip，realm CM 里
    渲染的 adminPassword 从不落地；KC 引导 master 管理员只在首次建库时生效，重启
    不更新（存量库=legacy 引导口令）。二者叠加 = 每次重部署后 E2E login 401。本步
    用 master token 把 realm admin 重置回 adminPassword 真源值（master token 先试
    chart 值，存量库场景经 SDP_LEGACY_MASTER_PASSWORD 配置 legacy 引导口令后再试；
    兜底口令不写死在源码），随后 hub login 闭环验证。
    """
    root = api_base_url.rstrip("/")
    root = root.removesuffix("/api/v1")
    # 口令注入面收口：shell 单引号经 shlex.quote、JSON body 由 Python json.dumps
    # 参数化后再整体单引号——含特殊字符的口令不再破坏命令/注入远端 shell。
    # master 兜底口令不写死在源码：仅在 SDP_LEGACY_MASTER_PASSWORD 配置时尝试
    # （存量库 legacy 引导口令，经 .env 注入）。
    legacy_master = os.environ.get("SDP_LEGACY_MASTER_PASSWORD", "")
    reset_body = json.dumps(
        {"type": "password", "temporary": False, "value": admin_password}
    )
    login_body = json.dumps({"username": "admin", "password": admin_password})
    script = (
        "set -e\n"
        f"KC={shlex.quote(root + '/keycloak')}\n"
        "get_token() { curl -sk --max-time 10 -X POST "
        '"$KC/realms/master/protocol/openid-connect/token" '
        "-d grant_type=password -d client_id=admin-cli "
        '-d username=admin -d password="$1" | python3 -c '
        '"import sys,json;print(json.load(sys.stdin).get(\'access_token\',\'\'))"; }\n'
        f"TOKEN=$(get_token {shlex.quote(admin_password)})\n"
        + (
            f"[ -n \"$TOKEN\" ] || TOKEN=$(get_token {shlex.quote(legacy_master)})\n"
            if legacy_master
            else ""
        )
        + '[ -n "$TOKEN" ] || { echo "MASTER-TOKEN-FAIL"; exit 1; }\n'
        'UID_ADM=$(curl -sk -H "Authorization: Bearer $TOKEN" '
        '"$KC/admin/realms/sdp/users?username=admin&exact=true" | python3 -c '
        '"import sys,json;u=json.load(sys.stdin);'
        'print(u[0][\'id\'] if u else \'\')")\n'
        '[ -n "$UID_ADM" ] || { echo "ADMIN-USER-NOT-FOUND"; exit 1; }\n'
        "curl -sk -o /dev/null -w 'reset: %{http_code}\\n' -X PUT "
        '-H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" '
        f"-d {shlex.quote(reset_body)} "
        '"$KC/admin/realms/sdp/users/$UID_ADM/reset-password"\n'
        "curl -sk -o /dev/null -w 'clear-bruteforce: %{http_code}\\n' -X DELETE "
        '-H "Authorization: Bearer $TOKEN" '
        '"$KC/admin/realms/sdp/attack-detection/brute-force/users/$UID_ADM"\n'
        "curl -sk --max-time 10 -o /dev/null -w 'verify-login: %{http_code}\\n' "
        "-H 'Content-Type: application/json' "
        f"-d {shlex.quote(login_body)} "
        f"{shlex.quote(root + '/api/v1/auth/login')}\n"
    )
    return executor.execute(f"bash -s <<'REALMPW'\n{script}REALMPW\n", timeout=timeout)


def align_sdp_backend_client_secret(
    executor: SSHExecutor,
    api_base_url: str,
    admin_password: str,
    client_secret: str,
    timeout: float,
) -> SSHResult:
    """Align the sdp-backend client secret in KC to the deploy truth source.

    根因（2026-12-11）：--import-realm 对已存在 realm skip，realm CM 里的 client
    secret 只在首次导入落地；历史版本 CM 硬编码一份、.env 注入一份（双真源），
    任一侧漂移后 hub 的 SA token / token-exchange 即 401。契约（见 docs 仓
    shared/KEYCLOAK.md）：.env 的 SDP_BACKEND_CLIENT_SECRET = 唯一真源，每次部署
    后本步经 Admin API 把 KC 库内 secret 幂等收敛回真源值（GitOps "配置为准"），
    改 .env 即轮换。收敛走 GET 全量 representation → 改 secret 字段 → PUT 回写，
    避免 PUT 部分字段被重置为默认值；最后复核读回断言。
    """
    root = api_base_url.rstrip("/")
    root = root.removesuffix("/api/v1")
    # master 兜底口令不写死在源码：仅在 SDP_LEGACY_MASTER_PASSWORD 配置时尝试
    # （存量库 legacy 引导口令，经 .env 注入）。
    legacy_master = os.environ.get("SDP_LEGACY_MASTER_PASSWORD", "")
    script = (
        "set -e\n"
        f"KC={shlex.quote(root + '/keycloak')}\n"
        f"DESIRED={shlex.quote(client_secret)}\n"
        "get_token() { curl -sk --max-time 10 -X POST "
        '"$KC/realms/master/protocol/openid-connect/token" '
        "-d grant_type=password -d client_id=admin-cli "
        '-d username=admin -d password="$1" | python3 -c '
        '"import sys,json;print(json.load(sys.stdin).get(\'access_token\',\'\'))"; }\n'
        f"TOKEN=$(get_token {shlex.quote(admin_password)})\n"
        + (
            f"[ -n \"$TOKEN\" ] || TOKEN=$(get_token {shlex.quote(legacy_master)})\n"
            if legacy_master
            else ""
        )
        + '[ -n "$TOKEN" ] || { echo "MASTER-TOKEN-FAIL"; exit 1; }\n'
        'CID=$(curl -sk -H "Authorization: Bearer $TOKEN" '
        '"$KC/admin/realms/sdp/clients?clientId=sdp-backend" | python3 -c '
        '"import sys,json;c=json.load(sys.stdin);'
        'print(c[0][\'id\'] if c else \'\')")\n'
        '[ -n "$CID" ] || { echo "CLIENT-NOT-FOUND"; exit 1; }\n'
        'REP=$(curl -sk -H "Authorization: Bearer $TOKEN" '
        '"$KC/admin/realms/sdp/clients/$CID")\n'
        'CUR=$(printf "%s" "$REP" | python3 -c '
        '"import sys,json;print(json.load(sys.stdin).get(\'secret\',\'\'))")\n'
        'if [ "$CUR" = "$DESIRED" ]; then\n'
        '  echo "align: already-in-sync"\n'
        "else\n"
        '  printf "%s" "$REP" | python3 -c '
        '"import sys,json;d=json.load(sys.stdin);d[\'secret\']=sys.argv[1];'
        'print(json.dumps(d))" "$DESIRED" | '
        "curl -sk -o /dev/null -w 'update: %{http_code}\\n' -X PUT "
        '-H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" '
        '--data-binary @- "$KC/admin/realms/sdp/clients/$CID"\n'
        "fi\n"
        'CUR2=$(curl -sk -H "Authorization: Bearer $TOKEN" '
        '"$KC/admin/realms/sdp/clients/$CID" | python3 -c '
        '"import sys,json;print(json.load(sys.stdin).get(\'secret\',\'\'))")\n'
        '[ "$CUR2" = "$DESIRED" ] || { echo "SECRET-MISMATCH"; exit 1; }\n'
        'echo "verify: ok"\n'
    )
    return executor.execute(f"bash -s <<'REALMSEC'\n{script}REALMSEC\n", timeout=timeout)


# 平台 Secret（密文持久化 + 升级继承，2026-12-14）：单 Secret 多 key，ns 同部署 ns。
# (key, 生成算法, 外部真源标记)：算法经部署节点 openssl 独立随机生成——
#   hex32 = 恰 32 字节（CREDENTIAL_ENCRYPTION_KEY 的 codec 契约，AES-256）；
#   base64_32 = gateway token（只走 Secret 通道，不经命令行/values）；
#   hex16 = admin 口令与 client secret（要过 helm --set / realm JSON / curl，
#           避开 base64 的 URL/DSN 保留字符）。
# 继承契约见 ensure_platform_secret docstring；资产清单=docs shared/backup-restore.md。
# gateway-token key：存量 Secret 保留该 key 不删（升级继承契约不动存量），
# 但 hub 不消费——per-target 凭据是唯一机器身份（RUNNER-ENROLL-ONLY-2026-12-16）。
PLATFORM_SECRET_NAME = "sdp-platform-secrets"
PLATFORM_SECRET_PLAN: tuple[tuple[str, str, str], ...] = (
    ("credential-encryption-key", "hex32", ""),
    ("gateway-token", "base64_32", ""),
    ("backend-client-secret", "hex32", "backend"),
    ("admin-password", "hex16", "admin"),
    # #6 收口（2026-12-14）：告警 ingestion 共享 token（base64_32——只走 Secret/
    # tokenRef 通道，不经 helm --set/realm JSON/curl，无 URL 保留字符约束）。
    # hub chart alertIngest.tokenRef 指向本 key；Alertmanager http_config 侧
    # 同值接线由部署方完成（openssl rand -base64 32 等价真源）。
    ("alert-webhook-token", "base64_32", ""),
)


def ensure_runner_enroll_secret(
    executor: SSHExecutor,
    api_base_url: str,
    admin_password: str,
    target_name: str,
    namespace: str,
    timeout: float,
) -> SSHResult:
    """Ensure the runner enroll-token Secret before the runner helm install.

    RUNNER-ENROLL-ONLY-2026-12-16：runner chart 消费一次性 enroll token（
    target.enrollTokenRef → 平台 Secret key=enroll-token），首拨换发 per-target
    凭据。本步在 runner helm 段之前幂等编排四步（单层 heredoc，与
    align_realm_admin_password 同型）：

    1. hub BFF 登录（POST /api/v1/auth/login，console 同款请求）建 hub 会话
       —— /api/v1 的 Bearer 通道只认 azp=sdp-backend（KeycloakResourceClientID），
       sdp-console 直发 JWT 不在其上，会话 cookie 是唯一可用的用户侧凭据形态；
    2. GET /api/v1/targets 查重——target 行不存在才 POST（已存在放行，幂等）；
    3. POST /targets/:id/join-bundle 取一次性 enrollToken（24h 单次），
       并校验 console 注册弹窗消费的字段（gatewayUrl/caFingerprint/apiBaseUrl
       非空 + expiresIn=="24h"，joinbundle.go 契约）；
    4. kubectl patch Secret 补 enroll-token key（stringData 合并语义，
       不动其他 key；升级继承契约保留）。

    明文不出现在 evidence：join-bundle 响应只落节点 shell 变量与 /tmp 文件
    （0600，用后即删），会话 cookie jar 同为节点 /tmp 文件（curl 默认 0600，
    trap EXIT 清理），命令串与 stdout 均只含动作标记——不依赖 mask_secrets。
    join-bundle 需要 hub HUB_PUBLIC_URL 已配置（缺配置 501 = 部署编排失败，
    fail-fast 而非静默降级）。
    """
    root = api_base_url.rstrip("/")
    root = root.removesuffix("/api/v1")
    # target 名经环境变量传给节点侧 python（TNAME=... cmd 形态），不经
    # JSON 字符串插值——引号嵌套面归零；enroll token 只在节点 shell 变量与
    # /tmp 文件（0600）中存在，命令串与 stdout 均不含明文。
    script = (
        "set -e\n"
        f"TNAME={shlex.quote(target_name)}\n"
        f"API={shlex.quote(root)}\n"
        f"NS={shlex.quote(namespace)}\n"
        f"SECRET={shlex.quote(PLATFORM_SECRET_NAME)}\n"
        "JAR=/tmp/sdp-sess.jar\n"
        "trap 'rm -f \"$JAR\" /tmp/sdp-login.json' EXIT\n"
        'pick_id() { TNAME="$TNAME" python3 -c '
        "'import sys,json,os\n"
        "d=json.load(sys.stdin).get(\"data\") or {}\n"
        "items=d.get(\"items\") or []\n"
        "print(next((t[\"id\"] for t in items if t.get(\"name\")==os.environ[\"TNAME\"]), \"\"))'; }\n"
        "hub_login() { curl -sk --max-time 10 -o /tmp/sdp-login.json -w '%{http_code}' "
        "-c \"$JAR\" -H \"Content-Type: application/json\" "
        "-d \"{\\\"username\\\":\\\"admin\\\",\\\"password\\\":\\\"$1\\\"}\" "
        "\"$API/api/v1/auth/login\"; }\n"
        f"CODE=$(hub_login {shlex.quote(admin_password)})\n"
        '[ "$CODE" = "200" ] && grep -q sdp_sess "$JAR" || '
        '{ echo "HUB-LOGIN-FAIL"; exit 1; }\n'
        "LIST=$(curl -sk --max-time 10 -b \"$JAR\" "
        '"$API/api/v1/targets?pageSize=1000")\n'
        'TID=$(printf "%s" "$LIST" | pick_id)\n'
        "if [ -z \"$TID\" ]; then\n"
        '  BODY=$(TNAME="$TNAME" python3 -c '
        '\'import json,os;print(json.dumps({"name":os.environ["TNAME"],'
        "\"vendor\":\"sdp\",\"region\":\"deploy\",\"targetKind\":\"k8s\","
        '"accessMode":"agent"}))\')\n'
        "  CREATE=$(curl -sk --max-time 10 -o /tmp/sdp-target-create.json "
        "-w '%{http_code}' -X POST -b \"$JAR\" "
        "-H \"Content-Type: application/json\" -d \"$BODY\" "
        "\"$API/api/v1/targets\")\n"
        "  rm -f /tmp/sdp-target-create.json\n"
        "  [ \"$CREATE\" = \"200\" ] || [ \"$CREATE\" = \"201\" ] || "
        '{ echo "TARGET-CREATE-FAIL($CREATE)"; exit 1; }\n'
        "  LIST=$(curl -sk --max-time 10 -b \"$JAR\" "
        '"$API/api/v1/targets?pageSize=1000")\n'
        '  TID=$(printf "%s" "$LIST" | pick_id)\n'
        "fi\n"
        '[ -n "$TID" ] || { echo "TARGET-ID-FAIL"; exit 1; }\n'
        "RESP=$(curl -sk --max-time 10 -X POST "
        "-b \"$JAR\" "
        "\"$API/api/v1/targets/$TID/join-bundle\")\n"
        'ET=$(printf "%s" "$RESP" | python3 -c '
        "'import sys,json\n"
        "d=json.load(sys.stdin).get(\"data\") or {}\n"
        "for f in (\"enrollToken\",\"gatewayUrl\",\"caFingerprint\",\"apiBaseUrl\"):\n"
        "    if not d.get(f):\n"
        "        print(\"FIELD-FAIL:\"+f); sys.exit(3)\n"
        "if d.get(\"expiresIn\")!=\"24h\":\n"
        "    print(\"FIELD-FAIL:expiresIn\"); sys.exit(3)\n"
        "print(d[\"enrollToken\"])\n"
        "') || { echo \"$ET\"; exit 1; }\n"
        '[ -n "$ET" ] || { echo "JOIN-BUNDLE-FAIL"; exit 1; }\n'
        "kubectl -n \"$NS\" patch secret \"$SECRET\" --type merge "
        "-p \"{\\\"stringData\\\":{\\\"enroll-token\\\":\\\"$ET\\\"}}\" "
        ">/dev/null\n"
        "echo enroll-patched\n"
    )
    return executor.execute(f"bash -s <<'ENROLL'\n{script}ENROLL\n", timeout=timeout)


def probe_runner_online(
    executor: SSHExecutor,
    api_base_url: str,
    admin_password: str,
    target_name: str,
    timeout: float,
) -> tuple[str, int]:
    """Single-shot probe: console-same API view of one target's runner liveness.

    A-runner-online 探针（RUNNER-ENROLL-ONLY-2026-12-16 ③段）：与 console 接入
    管理页同款请求（hub BFF 登录建 sdp_sess 会话 → GET /api/v1/targets 带
    session cookie；/api/v1 的 Bearer 通道只认 azp=sdp-backend，sdp-console
    直发 JWT 不在其上），解析 target 行的
    status 与 lastHeartbeatAt。期望值来源 = hub models TargetStatusOnline
    （status=="online"）+ runner 心跳 15s 节奏（client.go:327）与
    e2e-verify.sh:55 的 120s 新鲜窗口先例。轮询（重试节奏）在 pytest 侧做，
    本函数只跑一轮探针——单次 SSH 命令远小于 wait_command_timeout。

    明文纪律：登录密码经 hub_login "$1" 传入（与全文件约定一致）；
    cookie jar 与登录响应只落节点 /tmp 文件（0600，trap EXIT 清理）；
    stdout 只含动作标记与 status/age 数字，不含凭据与响应原文。
    """
    root = api_base_url.rstrip("/")
    root = root.removesuffix("/api/v1")
    script = (
        "set -e\n"
        f"TNAME={shlex.quote(target_name)}\n"
        f"API={shlex.quote(root)}\n"
        "JAR=/tmp/sdp-sess.jar\n"
        "trap 'rm -f \"$JAR\" /tmp/sdp-login.json' EXIT\n"
        "hub_login() { curl -sk --max-time 10 -o /tmp/sdp-login.json -w '%{http_code}' "
        "-c \"$JAR\" -H \"Content-Type: application/json\" "
        "-d \"{\\\"username\\\":\\\"admin\\\",\\\"password\\\":\\\"$1\\\"}\" "
        "\"$API/api/v1/auth/login\"; }\n"
        f"CODE=$(hub_login {shlex.quote(admin_password)})\n"
        '[ "$CODE" = "200" ] && grep -q sdp_sess "$JAR" || '
        '{ echo "HUB-LOGIN-FAIL"; exit 1; }\n'
        "LIST=$(curl -sk --max-time 10 -b \"$JAR\" "
        '"$API/api/v1/targets?pageSize=1000")\n'
        'RESULT=$(printf "%s" "$LIST" | TNAME="$TNAME" python3 -c '
        "'import sys,json,os,datetime\n"
        "d=json.load(sys.stdin).get(\"data\") or {}\n"
        "items=d.get(\"items\") or []\n"
        "t=next((x for x in items if x.get(\"name\")==os.environ[\"TNAME\"]), None)\n"
        "if not t:\n"
        "    print(\"RUNNER-MISSING\"); sys.exit(0)\n"
        "hb=t.get(\"lastHeartbeatAt\") or \"\"\n"
        "age=-1\n"
        "try:\n"
        "    dt=datetime.datetime.fromisoformat(hb.replace(\"Z\",\"+00:00\"))\n"
        "    age=int((datetime.datetime.now(datetime.timezone.utc)-dt).total_seconds())\n"
        "except Exception:\n"
        "    pass\n"
        "print(\"status=\"+str(t.get(\"status\",\"\"))+\" age=\"+str(age))\n"
        "')\n"
        'echo "$RESULT"\n'
    )
    r = executor.execute(f"bash -s <<'PROBE'\n{script}PROBE\n", timeout=timeout)
    out = (r.stdout or "").strip()
    # 输出契约：RUNNER-MISSING | status=<s> age=<n> | HUB-LOGIN-FAIL（脚本 fail-fast）
    if out == "RUNNER-MISSING":
        return "RUNNER-MISSING", -1
    if out.startswith("status="):
        status = ""
        age = -1
        for part in out.split():
            if part.startswith("status="):
                status = part[len("status="):]
            elif part.startswith("age="):
                try:
                    age = int(part[len("age="):])
                except ValueError:
                    age = -1
        return f"status={status}", age
    return (out or "PROBE-FAIL"), -1


def ensure_platform_secret(
    executor: SSHExecutor,
    namespace: str,
    env_backend_secret: str,
    env_admin_password: str,
    timeout: float,
) -> tuple[dict[str, str], dict[str, str]]:
    """Idempotently ensure ``sdp-platform-secrets``; return effective values.

    生成 → 密文持久化 → 升级继承契约（一次生成（uuid 随机）、升级全部继承）：
    - Secret 不存在 → 各 key 经部署节点 openssl 独立随机生成并 kubectl create
      （密文持久化进集群 etcd）；杜绝 sdp-token-2026/sdp@12345 类可采值上生产。
    - 已存在 → 只补缺失 key；生成 key **永不覆写**（升级/重装继承同一值；
      credential-encryption-key 写过凭据后不可换，列入部署资产清单）。
    - 外部真源优先（唯一允许覆写的两类 key）：.env 的 SDP_BACKEND_CLIENT_SECRET /
      SDP_E2E_PASS（api.password）已配置时，backend-client-secret / admin-password
      每次部署对齐回外部值（等价既有「改 .env 即轮换」契约）；两者皆空 = 生成一次
      终身持有。

    返回 (values, actions)：values 为 key→明文（供 realm CM 首导字面量与 KC 对齐
    步骤消费，**不进 evidence**）；actions 为 key→动作（kept/generated/filled/
    synced-from-env，无值，是唯一进 evidence 的部分）。
    """
    plan = [
        [key, alg, {"backend": env_backend_secret, "admin": env_admin_password}.get(tag, "")]
        for key, alg, tag in PLATFORM_SECRET_PLAN
    ]
    # 单层 heredoc 直连 python3（⚠️ 实测两层嵌套 heredoc 经 bash -c/paramiko exec
    # 会把内层结束符泄漏进脚本——macOS bash 3.2 复现：bash -c 'bash -s <<A\n
    # python3 - <<B ... B\nA' 内层 B 行被执行为代码）；与 align_* 的单层
    # bash -s 先例同型。
    script = (
        "import base64, json, subprocess\n"
        f"NS = {namespace!r}\n"
        f"NAME = {PLATFORM_SECRET_NAME!r}\n"
        f"PLAN = json.loads({json.dumps(plan)!r})\n"
        "ALGS = {\n"
        "    'hex32': ['openssl', 'rand', '-hex', '32'],\n"
        "    'base64_32': ['openssl', 'rand', '-base64', '32'],\n"
        "    'hex16': ['openssl', 'rand', '-hex', '16'],\n"
        "}\n"
        "def rand(alg):\n"
        "    return subprocess.check_output(ALGS[alg], text=True).strip()\n"
        "try:\n"
        "    cur = json.loads(subprocess.check_output(\n"
        "        ['kubectl', '-n', NS, 'get', 'secret', NAME, '-o', 'json'],\n"
        "        text=True,\n"
        "    )).get('data', {})\n"
        "    mode = 'update'\n"
        "except subprocess.CalledProcessError:\n"
        "    cur = {}\n"
        "    mode = 'create'\n"
        "data = dict(cur)\n"
        "actions = {}\n"
        "for key, alg, forced in PLAN:\n"
        "    if forced:\n"
        "        b64v = base64.b64encode(forced.encode()).decode()\n"
        "        if cur.get(key) == b64v:\n"
        "            actions[key] = 'kept'\n"
        "        else:\n"
        "            data[key] = b64v\n"
        "            actions[key] = 'synced-from-env'\n"
        "        continue\n"
        "    if key in cur:\n"
        "        actions[key] = 'kept'\n"
        "        continue\n"
        "    data[key] = base64.b64encode(rand(alg).encode()).decode()\n"
        "    actions[key] = 'generated' if mode == 'create' else 'filled'\n"
        "if mode == 'create':\n"
        "    cmd = ['kubectl', '-n', NS, 'create', 'secret', 'generic', NAME]\n"
        "    for key, b64v in sorted(data.items()):\n"
        "        cmd.append('--from-literal=%s=%s' % (key, base64.b64decode(b64v).decode()))\n"
        "    subprocess.check_call(cmd)\n"
        "else:\n"
        "    changed = {k: v for k, v in data.items() if cur.get(k) != v}\n"
        "    if changed:\n"
        "        subprocess.check_call(['kubectl', '-n', NS, 'patch', 'secret', NAME,\n"
        "            '--type', 'merge', '-p', json.dumps({'data': changed})])\n"
        "print(json.dumps({'name': NAME, 'mode': mode,\n"
        "                  'keys': sorted(data), 'actions': actions}))\n"
    )
    ensure = _run_step(
        executor,
        # ⚠️ 定界符必须首尾一致（PENSURE/PENSURE）：实测首尾不一致时 bash 匹配不到
        # 结束符，heredoc 吃到 EOF、结束符行被 python 当代码执行（NameError）。
        f"python3 - <<'PENSURE'\n{script}PENSURE\n",
        DeployEvidence(),
        timeout,
    )
    summary = _parse_json(ensure.stdout)
    if not summary or sorted(summary.get("keys", [])) != sorted(
        key for key, _, _ in PLATFORM_SECRET_PLAN
    ):
        raise RuntimeError(
            f"ensure_platform_secret failed: stdout={ensure.stdout.strip()[:200]!r}, "
            f"stderr={ensure.stderr.strip()[:200]!r}"
        )

    # 读回 effective 值（独立执行、不经 _run_step——值不落 evidence；hex/base64
    # 值单行 JSON，末行解析）。realm CM 字面量与 KC 对齐步骤消费。
    # 单层 heredoc（两层嵌套经 bash -c/paramiko 会泄漏结束符，见上）。
    read_script = (
        "import base64, json, subprocess\n"
        f"NS = {namespace!r}\n"
        f"NAME = {PLATFORM_SECRET_NAME!r}\n"
        "out = subprocess.check_output(\n"
        "    ['kubectl', '-n', NS, 'get', 'secret', NAME, '-o', 'json'], text=True)\n"
        "data = json.loads(out).get('data', {})\n"
        "print(json.dumps({k: base64.b64decode(v).decode() for k, v in data.items()}))\n"
    )
    read = executor.execute(
        f"python3 - <<'PSREAD'\n{read_script}PSREAD\n", timeout=timeout
    )
    values = _parse_json(read.stdout)
    if sorted(values) != sorted(key for key, _, _ in PLATFORM_SECRET_PLAN):
        raise RuntimeError(
            f"platform secret read-back failed: "
            f"stdout={read.stdout.strip()[:200]!r}, stderr={read.stderr.strip()[:200]!r}"
        )
    return values, summary.get("actions", {})


def stock_registry_images(
    executor: SSHExecutor,
    runtime: str,
    registry_base: str,
    items: tuple[dict[str, str], ...],
    timeout: float,
) -> list[SSHResult]:
    """Pull/load third-party images and push them into ``registry_base``.

    Semantics mirror hub-repo ``scripts/sdp-node-ops.sh`` stock subcommand.
    Item keys: ``kind`` ("pull" or "load"), ``source`` (image ref for pull /
    tar path for load), ``source_ref`` (tag to re-tag after load), ``target``
    (repository name without registry), ``tag``.
    """
    steps: list[SSHResult] = []
    for item in items:
        target = f"{registry_base}/{item['target']}:{item['tag']}"
        if item["kind"] == "pull":
            steps.append(executor.execute(f"{runtime} pull {item['source']}", timeout=timeout))
            source = item["source"]
        else:
            steps.append(
                executor.execute(f"{runtime} load -i {item['source']}", timeout=timeout)
            )
            source = item["source_ref"]
        tagged = steps[-1]
        if not tagged.ok:
            raise RuntimeError(
                f"stock: acquire {source} failed: {tagged.stderr.strip() or tagged.stdout.strip()}"
            )
        tag = executor.execute(
            f"{runtime} tag {shlex.quote(source)} {shlex.quote(target)}", timeout=timeout
        )
        steps.append(tag)
        if not tag.ok:
            raise RuntimeError(f"stock: tag {target} failed: {tag.stderr.strip()}")
        push = executor.execute(f"{runtime} push {shlex.quote(target)}", timeout=timeout)
        steps.append(push)
        if not push.ok:
            raise RuntimeError(
                f"stock: push {target} failed: {push.stderr.strip() or push.stdout.strip()}"
            )
    return steps


def _harbor_already_ready(executor: SSHExecutor, timeout: float) -> bool:
    """harbor release 在且全部 Deployment 副本满员才视为就绪。

    只看副本满员不够：harbor-gateway 的 Envoy 数据面 Deployment 是 kubectl apply
    装的（不随 helm uninstall 移除），release 已卸时它仍 1/1 ready，会把
    "仅剩网关、harbor 本体已卸"的残留态误判为就绪 → 对不存在的 core 登录必炸。
    """
    probe = executor.execute(
        "helm -n harbor list -q 2>/dev/null | grep -qx harbor && "
        "kubectl -n harbor get deploy -o jsonpath="
        "'{range .items[*]}{.status.readyReplicas}/{.spec.replicas}{\"\\n\"}{end}'",
        timeout=timeout,
    )
    lines = [line.strip() for line in probe.stdout.splitlines() if line.strip()]
    return bool(lines) and all(
        line.split("/")[0] == line.split("/")[1] and line.split("/")[1].isdigit()
        for line in lines
    )


def render_harbor_values(
    harbor_cfg: Any, bootstrap_base: str, storage_class: str
) -> str:
    """渲染 harbor values——guard 镜像核验与 deploy_harbor 共用的唯一真源。

    两边必须吃同一份 values：guard 若只 --set imageRegistry 而不带 repository
    覆盖（bitnamilegacy/*），枚举的就是 chart 默认 bitnami/* 的 ref，核验对象
    与安装对象不一致。
    """
    return (
        HARBOR_VALUES_TEMPLATE.replace("__EXTERNAL_URL__", harbor_cfg.addr)
        .replace("__IMAGE_REGISTRY__", bootstrap_base)
        .replace("__STORAGE_CLASS__", storage_class)
        .replace(
            "__BOOTSTRAP_PULL_SECRET_LINES__",
            f"  imagePullSecrets:\n  - name: {PULL_SECRET_NAME}\n",
        )
    )


def _find_harbor_chart(
    executor: SSHExecutor, remote_work: str, timeout: float
) -> str:
    """节点 remote_work 目录 find harbor chart tgz（资产入节点即用，不写死版本号）。"""
    probe = executor.execute(
        f"find {shlex.quote(remote_work)} -maxdepth 1 -name 'harbor-*.tgz' "
        f"2>/dev/null | head -1",
        timeout=timeout,
    )
    chart = probe.stdout.strip().splitlines()[0] if probe.stdout.strip() else ""
    if not chart:
        pytest.skip(
            f"harbor chart tgz not found under {remote_work} on node "
            "(upload env repo harbor/harbor-*.tgz there first)"
        )
    return chart


def _harbor_missing_images(
    executor: SSHExecutor, harbor_cfg: Any, chart_path: str, bootstrap_base: str,
    storage_class: str, timeout: float,
) -> list[str]:
    """枚举 chart 全部镜像 + envoy 数据面镜像，逐个 manifest inspect；返回缺失清单。

    在 helm install 之前核验——缺镜像时安装必然 ImagePullBackOff，提前 SKIP
    带精确清单（备货入口 = hub 仓 scripts/sdp-node-ops.sh stock / 手工 push）。渲染必须带
    安装侧同款 values（含 allowInsecureImages：bitnami 归档 chart 对 registry
    替换有防篡改校验，不带该开关 template/install 直接 fail）。
    """
    values_text = render_harbor_values(harbor_cfg, bootstrap_base, storage_class)
    envoy_image = HARBOR_ENVOY_IMAGE
    script = (
        "RT=$(command -v docker >/dev/null 2>&1 && echo docker || echo nerdctl); "
        f"cat > /tmp/harbor-values.yaml <<'HVEOF'\n{values_text}\nHVEOF\n"
        f"helm template harbor {shlex.quote(chart_path)} -n harbor "
        "-f /tmp/harbor-values.yaml 2>/tmp/harbor-tpl.err "
        "| awk '/^[[:space:]]*image:[[:space:]]/{print $2}' | sort -u "
        "> /tmp/harbor-images.txt; "
        '[ -s /tmp/harbor-tpl.err ] && echo "missing: helm template failed: '
        '$(tail -n 1 /tmp/harbor-tpl.err | tr -d \'\\n\')" >> /tmp/harbor-images.txt; '
        f"echo {shlex.quote(envoy_image)} >> /tmp/harbor-images.txt; "
        'if [ ! -s /tmp/harbor-images.txt ]; then echo "missing: <chart rendered no images>"; '
        'else while IFS= read -r ref; do [ -n "$ref" ] || continue; '
        '"$RT" manifest inspect "$ref" >/dev/null 2>&1 || echo "missing: $ref"; '
        "done < /tmp/harbor-images.txt; fi; "
        "rm -f /tmp/harbor-values.yaml /tmp/harbor-tpl.err /tmp/harbor-images.txt"
    )
    result = executor.execute(script, timeout=timeout)
    if not result.ok:
        pytest.skip(
            "harbor image probe failed: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return [
        line.removeprefix("missing: ")
        for line in result.stdout.splitlines()
        if line.startswith("missing: ")
    ]


def check_selfhosted_harbor_prerequisites(
    executor: SSHExecutor,
    harbor_cfg: Any,
    remote_work: str,
    fallback_registry_base: str,
    storage_class: str,
    timeout: float,
) -> None:
    """SKIP-guard for ``registry_mode=local``：文件前置 + 安装前镜像核验。

    三类前置，全部在 helm install 之前完成，缺失即带清单 SKIP：
    ①chart tgz 与 harbor.crt/key 文件存在；②harbor 尚未就绪时，chart 全部镜像
    与 envoy 数据面镜像已在 bootstrap 仓库（缺镜像 → 安装后 ImagePullBackOff，
    不能等到轮询超时才发现）；③harbor 已就绪则直接复用（跨组合共享设施）。
    """
    chart = _find_harbor_chart(executor, remote_work, timeout)
    checks = (
        (chart, "chart"),
        (f"{CERT_DIR}/harbor.crt", "harbor.crt"),
        (f"{CERT_DIR}/harbor.key", "harbor.key"),
    )
    guard = executor.execute(
        " ; ".join(
            f'[ -s {shlex.quote(path)} ] || echo "missing: {label}"'
            for path, label in checks
        ),
        timeout=timeout,
    )
    missing = [
        line.removeprefix("missing: ")
        for line in guard.stdout.splitlines()
        if line.startswith("missing: ")
    ]
    if missing or not guard.ok:
        pytest.skip(
            "self-hosted harbor prerequisites missing (upload env repo assets): "
            + ", ".join(missing or ["probe failed"])
        )
    if _harbor_already_ready(executor, timeout):
        return
    bootstrap_base = fallback_registry_base
    missing_images = _harbor_missing_images(
        executor, harbor_cfg, chart, bootstrap_base, storage_class, timeout
    )
    if missing_images:
        pytest.skip(
            "harbor chart images missing in bootstrap registry (stock before install): "
            + ", ".join(missing_images)
        )


def ensure_harbor_node_access(
    executor: SSHExecutor,
    harbor_cfg: Any,
    gateway_ip: str,
    timeout: float,
    interval: float,
    poll_timeout: float,
) -> dict[str, Any]:
    """逐节点建立 harbor 镜像拉取可达性（客户端侧 endpoint 覆盖）。

    平台 pod 从 harbor.sdpworkflow.com 拉镜像发生在每个节点 containerd。节点
    宿主机 DNS 无该域名记录（NXDOMAIN），且 harbor 用自签 CA。用 DaemonSet
    每节点幂等写 /etc/hosts（域名→网关 IP，Envoy 按 SNI 路由必须保留域名）与
    certs.d/<host>/hosts.toml（skip_verify=true，containerd v2 唯一有效形式）。
    不落 CA 文件、不改 config.toml、不重启 containerd（hosts.toml 热更新）。
    模板真源 = 本用例内嵌 manifest。
    """
    evidence: dict[str, Any] = {"steps": [], "ready": False}
    steps: list[SSHResult] = []

    def _step(cmd: str) -> SSHResult:
        r = executor.execute(cmd, timeout=timeout)
        steps.append(r)
        if not r.ok:
            raise RuntimeError(
                f"harbor node-access command failed (exit={r.exit_code}, cmd={cmd!r}): "
                f"{r.stderr.strip() or r.stdout.strip()}"
            )
        return r

    if not gateway_ip:
        raise RuntimeError("harbor gateway IP empty; cannot render node /etc/hosts")
    manifest = (
        HARBOR_NODE_ACCESS_TEMPLATE.replace("__HARBOR_HOST__", harbor_cfg.addr)
        .replace("__GATEWAY_IP__", gateway_ip)
    )
    workdir = ""
    try:
        workdir = _step("mktemp -d").stdout.strip()
        if not workdir:
            raise RuntimeError("mktemp -d returned an empty workdir")
        remote = f"{workdir}/harbor-ca-trust.yaml"
        _step(f"cat > {shlex.quote(remote)} <<'CATEOF'\n{manifest}\nCATEOF")
        _step(f"kubectl apply -f {shlex.quote(remote)}")

        def _probe() -> bool:
            rollout = executor.execute(
                "kubectl -n kube-system rollout status ds/harbor-ca-trust "
                "--timeout=0s",
                timeout=timeout,
            )
            steps.append(rollout)
            return rollout.ok and "successfully rolled out" in rollout.stdout

        try:
            WaitHelper(timeout=poll_timeout, interval=interval).until_true(_probe)
        except WaitTimeout:
            pass
        ds = executor.execute(
            "kubectl -n kube-system get ds harbor-ca-trust -o jsonpath="
            "'{.status.numberReady}/{.status.desiredNumberScheduled}'",
            timeout=timeout,
        )
        steps.append(ds)
        status = ds.stdout.strip()
        evidence["status"] = status
        parts = status.split("/")
        evidence["ready"] = (
            ds.ok
            and len(parts) == 2
            and parts[0].isdigit()
            and parts[1].isdigit()
            and int(parts[0]) > 0
            and parts[0] == parts[1]
        )
        if evidence["ready"]:
            # DS Pod Ready 说明容器已启动，但 hosts/hosts.toml 写入与 kubelet
            # 感知有秒级延迟；留缓冲避免后续 pod 拉取赶在配置落地前。
            settle = executor.execute("sleep 15", timeout=timeout)
            steps.append(settle)
            evidence["settle_ok"] = settle.ok
    finally:
        if workdir:
            executor.execute(f"rm -rf {shlex.quote(workdir)}", timeout=timeout)
    evidence["steps"] = [asdict(s) for s in steps]
    return evidence


# ---- 部署面核验补充：StorageClass 预检 / 平台入口网关探针 ----


def check_storage_class(
    executor: SSHExecutor, storage_class: str, timeout: float
) -> SSHResult:
    """helm_extra_sets 指定 artifact.storageClassName 时，部署前只读校验该
    StorageClass 存在（云上部署前置预检；缺失属确定性
    错误，部署必败，早失败省掉整轮清理/安装）。"""
    return executor.execute(
        f"kubectl get storageclass {shlex.quote(storage_class)} -o name",
        timeout=timeout,
    )


# ---------- 平台入口网关部署（控制器探测/安装 + Gateway apply + 资源收敛 + hosts 固化） ----------

GATEWAY_CLASS_NAME = "envoy-gateway"

# gateway 安装脚本资产（安装分支真源）：本地目录=pytest/scripts/gateway，
# 上传到节点该目录执行（install/wire 两脚本 + chart tgz）。
GATEWAY_SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "gateway"
GATEWAY_REMOTE_DIR = "/root/sdp/gateway-scripts"

# 安装动作脚本资产（安装真源收口同 gateway 模式）：本地目录=pytest/scripts/<comp>，
# 上传节点执行；manifest/values/chart 等可变输入仍由用例渲染上传（SSOT 不下沉）。
POSTGRESQL_SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "postgresql"
POSTGRESQL_REMOTE_DIR = "/root/sdp/postgresql-scripts"
HARBOR_SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "harbor"
HARBOR_REMOTE_DIR = "/root/sdp/harbor-scripts"

# 证书生成脚本资产（scripts/cert-build 为生成真源）：CERT_DIR 是证书产物唯一
# 目录（前置检查/secret 重建/harbor 消费同源）；缺证书按组件调 self-signed 脚本补签。
CERT_SCRIPTS_DIR = Path(__file__).parents[2] / "scripts" / "cert-build"
CERT_SCRIPTS_REMOTE_DIR = "/root/sdp/cert-scripts"
CERT_DIR = "/root/sdp/certs"
CERT_COMPONENTS = ("console", "hub", "harbor", "hub-keycloak-http")


def _upload_script(
    executor: SSHExecutor, local_path: Path, remote_dir: str, name: str, timeout: float
) -> None:
    """Upload one install script to the node; missing local asset is a hard failure."""
    if not local_path.is_file():
        raise RuntimeError(f"local install script missing: {local_path}")
    mkdir = executor.execute(f"mkdir -p {shlex.quote(remote_dir)}", timeout=timeout)
    if not mkdir.ok:
        raise RuntimeError(f"mkdir {remote_dir} failed: {mkdir.stderr.strip()}")
    executor.scp_via_jump(str(local_path), f"{remote_dir}/{name}")

# 平台统一入口 Gateway（GatewayClass 由安装分支兜底创建或 CCE 插件预建；
# 控制器按 listeners 自动创建独享型 ELB；hub/console/runner 三仓 chart 自带
# HTTPRoute parentRef 到本 Gateway，无需在此重复声明）。
# 本模板是平台入口 Gateway 唯一真源。
PLATFORM_GATEWAY_YAML_TEMPLATE = """\
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: sdp-gateway
  namespace: {namespace}
spec:
  gatewayClassName: {gateway_class}
  listeners:
    - name: http
      protocol: HTTP
      port: 80
      hostname: {hostname}
      allowedRoutes:
        namespaces:
          from: Same
    - name: https
      protocol: HTTPS
      port: 443
      hostname: {hostname}
      tls:
        mode: Terminate
        certificateRefs:
          - kind: Secret
            name: console-ingress-tls
      allowedRoutes:
        namespaces:
          from: Same
"""

# envoy proxy 数据面资源收敛（原脚本 envoy_preflight 双分支）：
# EnvoyProxy CR 存在 → 直接 patch；CCE 插件不暴露 EnvoyProxy CR → 改
# kube-system/envoy-gateway-config 的 envoy-gateway.yaml（插件默认 8000m requests
# 会让 8 核节点 proxy 副本 Insufficient cpu、Gateway 无法 PROGRAMMED）。
_ENVOY_RESOURCE_TUNE_SH = r"""
set -e
ep=$(kubectl get envoyproxy -A -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
ep_ns=$(kubectl get envoyproxy -A -o jsonpath='{.items[0].metadata.namespace}' 2>/dev/null || true)
if [ -n "$ep" ] && [ -n "$ep_ns" ]; then
    kubectl -n "$ep_ns" patch envoyproxy "$ep" --type=merge \
        -p '{"spec":{"provider":{"kubernetes":{"envoyDeployment":{"pod":{"resources":{"requests":{"cpu":"500m","memory":"512Mi"}}}}}}}}'
    echo "tuned: EnvoyProxy $ep_ns/$ep"
    exit 0
fi
if kubectl -n kube-system get cm envoy-gateway-config >/dev/null 2>&1; then
    kubectl -n kube-system get cm envoy-gateway-config -o json > /tmp/eg-cm.json
    python3 - /tmp/eg-cm.json <<'PYCODE'
import json, sys
p = sys.argv[1]
with open(p) as f:
    d = json.load(f)
raw = d["data"]["envoy-gateway.yaml"]
lines = raw.splitlines(keepends=True)
in_envoy = False
in_req = False
done = 0
for i, line in enumerate(lines):
    if "envoyDeployment:" in line:
        in_envoy = True
    if in_envoy and line.strip() == "requests:":
        in_req = True
        continue
    if in_req and line.strip().startswith("cpu:"):
        indent = line[:len(line)-len(line.lstrip())]
        lines[i] = indent + "cpu: 500m\n"
        done += 1
    elif in_req and line.strip().startswith("memory:"):
        indent = line[:len(line)-len(line.lstrip())]
        lines[i] = indent + "memory: 512Mi\n"
        done += 1
        in_req = False
        in_envoy = False
if done != 2:
    sys.exit("expected 2 resource fields, got %d" % done)
d["data"]["envoy-gateway.yaml"] = "".join(lines)
with open(p, "w") as f:
    json.dump(d, f)
PYCODE
    kubectl -n kube-system replace -f /tmp/eg-cm.json
    rm -f /tmp/eg-cm.json
    kubectl -n kube-system rollout restart deploy/envoy-gateway || true
    echo "tuned: CCE envoy-gateway-config configmap"
    exit 0
fi
echo "warn: no EnvoyProxy CR nor CCE envoy-gateway-config found; resource tune skipped"
"""


def _gateway_helm_version() -> str:
    """EG 版本从仓内 chart 资产文件名派生（资产即版本真源，升版本只换 tgz）。"""
    charts = sorted(GATEWAY_SCRIPTS_DIR.glob("gateway-helm-*.tgz"))
    if not charts:
        raise RuntimeError(f"gateway chart asset missing under {GATEWAY_SCRIPTS_DIR}")
    return charts[-1].name.removeprefix("gateway-helm-").removesuffix(".tgz")


def assert_gateway_present(
    executor: SSHExecutor, namespace: str, hostname: str, timeout: float
) -> dict[str, Any]:
    """增量模式网关在位断言（A-inc）：Gateway 有 status address + 节点 hosts 固化在位。

    返回与 ensure_platform_gateway 兼容的字段形态（gateway_applied/address/
    hosts_fixed/steps），A-gateway 三断言原样复用；不满足即 FAIL——前提 =
    同环境全量成功跑过一次，入口面漂移改回 full 重跑即自愈。
    """
    evidence: dict[str, Any] = {"steps": [], "incremental": True}
    addr = executor.execute(
        f"kubectl get gateway sdp-gateway -n {shlex.quote(namespace)} "
        f"-o jsonpath='{{.status.addresses[0].value}}'",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(addr))
    address = addr.stdout.strip()
    evidence["address"] = address if addr.ok and address else None
    evidence["gateway_applied"] = bool(addr.ok and address)
    hosts = executor.execute(
        f"grep -Eq '(^|[[:space:]]){shlex.quote(hostname)}([[:space:]]|$)' /etc/hosts",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(hosts))
    evidence["hosts_fixed"] = hosts.ok
    if not evidence["gateway_applied"]:
        raise RuntimeError(
            "A-inc: gateway sdp-gateway has no status address in incremental mode "
            "(run a full deploy first)"
        )
    if not hosts.ok:
        raise RuntimeError(
            f"A-inc: node /etc/hosts entry missing for {hostname} in incremental mode"
        )
    return evidence


def ensure_platform_gateway(
    executor: SSHExecutor,
    namespace: str,
    hostname: str,
    timeout: float,
    poll_timeout: float,
    interval: float,
) -> dict[str, Any]:
    """平台入口网关部署动作：探测 GatewayClass → 缺失即调 pytest/scripts/gateway
    安装脚本固化安装（镜像预载 → install-gateway.sh：xCRDs 预应用 + helm
    --skip-crds + GatewayClass 兜底）→ 幂等 apply Gateway → 数据面资源收敛 →
    安装形态下 wire-gateway-elb.sh 绑 ELB → address 出来后幂等固化节点 hosts。

    是否安装由探测结果决定（class 在=环境已有控制器，直接复用；class 缺=用例
    自装），不进配置。前置：ns 可创建；console-ingress-tls secret 已由
    create_certs 建好（Gateway https listener 引用它）；安装分支依赖节点
    /root/dockerlogin.txt（SWR 凭据）与 GATEWAY_ELB_ID_FILE（ELB 实例 ID）。
    返回 {controller_present, installed, gateway_applied, tuned, address,
    hosts_fixed, steps}。"""
    gateway_class = GATEWAY_CLASS
    evidence: dict[str, Any] = {"steps": []}
    evidence["controller_present"] = False
    evidence["installed"] = False

    gc = executor.execute(
        f"kubectl get gatewayclass {shlex.quote(gateway_class)} -o name",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(gc))
    controller_present = gc.ok
    evidence["controller_present"] = controller_present

    if not controller_present:
        # 安装分支全流程收口在 pytest/scripts/gateway 三脚本（安装真源），
        # 本地资产经 scp 上传节点执行；缺本地资产直接失败，静默跳过 = 假绿
        helm_version = _gateway_helm_version()
        remote_dir = GATEWAY_REMOTE_DIR
        uploader = executor.execute(f"mkdir -p {shlex.quote(remote_dir)}", timeout=timeout)
        evidence["steps"].append(asdict(uploader))
        if not uploader.ok:
            raise RuntimeError(f"gateway: mkdir {remote_dir} failed: {uploader.stderr.strip()}")
        for name in (
            f"gateway-helm-{helm_version}.tgz",
            f"gateway-crds-helm-{helm_version}.tgz",
            "install-gateway.sh",
            "wire-gateway-elb.sh",
        ):
            local_path = GATEWAY_SCRIPTS_DIR / name
            if not local_path.is_file():
                raise RuntimeError(f"gateway: local asset missing: {local_path}")
            executor.scp_via_jump(str(local_path), f"{remote_dir}/{name}")
        chart_remote = f"{remote_dir}/gateway-helm-{helm_version}.tgz"

        install = executor.execute(
            f"bash {remote_dir}/install-gateway.sh --chart {shlex.quote(chart_remote)} "
            f"--crds-chart {shlex.quote(remote_dir)}/gateway-crds-helm-{helm_version}.tgz "
            f"--class {shlex.quote(gateway_class)} --timeout {int(poll_timeout)}",
            timeout=poll_timeout,
        )
        evidence["steps"].append(asdict(install))
        if not install.ok:
            raise RuntimeError(
                "gateway: install-gateway.sh failed: "
                f"{install.stderr.strip() or install.stdout.strip()}"
            )
        evidence["installed"] = True

    ns = executor.execute(
        f"kubectl create ns {shlex.quote(namespace)} --dry-run=client -o yaml "
        f"| kubectl apply -f -",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(ns))
    if not ns.ok:
        raise RuntimeError(f"gateway: create ns failed: {ns.stderr.strip()}")

    manifest = PLATFORM_GATEWAY_YAML_TEMPLATE.format(
        namespace=namespace, hostname=hostname, gateway_class=gateway_class
    )
    apply_step = executor.execute(
        f"kubectl apply -f - <<'GATEWAYEOF'\n{manifest}GATEWAYEOF",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(apply_step))
    if not apply_step.ok:
        raise RuntimeError(
            f"gateway: apply Gateway failed: "
            f"{apply_step.stderr.strip() or apply_step.stdout.strip()}"
        )
    evidence["gateway_applied"] = True

    tune = executor.execute(_ENVOY_RESOURCE_TUNE_SH, timeout=poll_timeout)
    evidence["steps"].append(asdict(tune))
    evidence["tuned"] = tune.ok

    # 安装形态：数据面 Service 绑 ELB（CCE 云供应商要求显式 elb.id 注解，
    # 裸 LoadBalancer 不自动建 ELB）；ELB ID 文件为固定节点路径
    if evidence["installed"]:
        wire = executor.execute(
            f"bash {GATEWAY_REMOTE_DIR}/wire-gateway-elb.sh "
            f"--elb-id-file {shlex.quote(GATEWAY_ELB_ID_FILE)} "
            f"--gw-ns {shlex.quote(namespace)} --gw-name sdp-gateway "
            f"--timeout {int(poll_timeout)}",
            timeout=poll_timeout,
        )
        evidence["steps"].append(asdict(wire))
        evidence["elb_wired"] = wire.ok
        if not wire.ok:
            raise RuntimeError(
                "gateway: wire-gateway-elb.sh failed: "
                f"{wire.stderr.strip() or wire.stdout.strip()}"
            )

    def _probe() -> bool:
        addr = executor.execute(
            f"kubectl get gateway sdp-gateway -n {shlex.quote(namespace)} "
            f"-o jsonpath='{{.status.addresses[0].value}}'",
            timeout=timeout,
        )
        value = addr.stdout.strip()
        if addr.ok and value:
            evidence["address"] = value
            return True
        return False

    try:
        WaitHelper(timeout=poll_timeout, interval=interval).until_true(_probe)
    except WaitTimeout:
        evidence["address"] = None
        evidence["hosts_fixed"] = False
        return evidence

    address = evidence["address"]
    # 幂等固化：删旧行再补（防重复累积），Envoy 按 SNI 路由必须保留域名
    hosts_fix = executor.execute(
        f"grep -v ' {shlex.quote(hostname)}$' /etc/hosts > /tmp/hosts.sdp || true; "
        f"printf '%s %s\\n' {shlex.quote(address)} {shlex.quote(hostname)} "
        f">> /tmp/hosts.sdp && cp /tmp/hosts.sdp /etc/hosts && rm -f /tmp/hosts.sdp",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(hosts_fix))
    evidence["hosts_fixed"] = hosts_fix.ok
    return evidence


def probe_ingress_gateway(
    executor: SSHExecutor,
    namespace: str,
    api_base_url: str,
    timeout: float,
) -> dict[str, Any]:
    """平台入口网关探针（A-gateway 验证侧；部署侧见 ensure_platform_gateway）：
    HTTPRoute 在位（chart 自带 hub/console 路由）+ 入口域名 HTTP 可达
    （api_base_url 取自配置 api 段，空则只做 HTTPRoute 在位检查）。
    返回 {routes, routes_ok, entry_http_code, entry_ok, steps}。"""
    evidence: dict[str, Any] = {"steps": []}
    routes = executor.execute(
        f"kubectl get httproute -n {shlex.quote(namespace)} -o name",
        timeout=timeout,
    )
    evidence["steps"].append(asdict(routes))
    names = routes.stdout.split()
    evidence["routes"] = names
    # -o name 输出形如 httproute.gateway.networking.k8s.io/hub；按短名精确匹配，
    # 避免子串误报（如未来出现 hub-canary）。
    short_names = {n.rsplit("/", 1)[-1] for n in names}
    evidence["routes_ok"] = routes.ok and {"hub", "console"} <= short_names
    evidence["entry_http_code"] = None
    evidence["entry_ok"] = None
    if api_base_url:
        probe = executor.execute(
            f"code=$(curl -s -k --noproxy '*' -o /dev/null -w '%{{http_code}}' "
            f"{shlex.quote(api_base_url.rstrip('/') + '/users')}) && echo $code",
            timeout=timeout,
        )
        evidence["steps"].append(asdict(probe))
        code = probe.stdout.strip()
        evidence["entry_http_code"] = code
        # 入口链路存活判据：网关→hub 返回任意应用层响应（200/401/404）即通；
        # 5xx/000 说明网关数据面或 hub 不健康（e2e-smoke 先例：/users 预期 404）。
        evidence["entry_ok"] = code in {"200", "401", "404"}
    return evidence


def _deploy_harbor_background(
    ssh_config: Any,
    runtime: str,
    harbor_cfg: Any,
    remote_work: str,
    fallback_registry_base: str,
    storage_class: str,
    interval: float,
) -> tuple[threading.Thread, dict[str, Any]]:
    """harbor 部署后台化（P-9 并行化，PERFORMANCE-100X）。

    依赖分析：harbor 只依赖 clean（无证书/网关依赖），certs→gateway 只依赖
    证书链——两段互不依赖，把 harbor（链上最长段之一：镜像拉取 + pods ready）
    放到独立 SSH 会话的后台线程，与 certs/gateway 重叠执行，join 后断言语义
    与串行版完全一致。SSHExecutor 是会话级单连接（非线程安全），后台线程
    必须自建 executor，与主线程的会话互不共享。evidence 与异常经 holder 回
    主线程：异常在 join 处按串行语义重新抛出，失败归因不变。
    """
    holder: dict[str, Any] = {"evidence": None, "error": None}

    def _run() -> None:
        host, port = ssh_config.target
        executor = SSHExecutor(
            host=host,
            port=port,
            username=ssh_config.username or None,
            password=ssh_config.password or None,
            timeout=ssh_config.timeout,
        )
        try:
            executor.connect()
            holder["evidence"] = deploy_harbor(
                executor,
                runtime,
                harbor_cfg,
                remote_work,
                fallback_registry_base,
                storage_class,
                ssh_config.wait_command_timeout,
                interval,
                HARBOR_READY_POLL_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - 异常回主线程按串行语义断言
            holder["error"] = exc
        finally:
            try:
                executor.close()
            except Exception:  # noqa: BLE001, S110 - 关连接失败不影响结果
                pass

    thread = threading.Thread(target=_run, name="deploy-harbor", daemon=True)
    return thread, holder


def deploy_harbor(
    executor: SSHExecutor,
    runtime: str,
    harbor_cfg: Any,
    remote_work: str,
    fallback_registry_base: str,
    storage_class: str,
    timeout: float,
    interval: float,
    poll_timeout: float,
) -> dict[str, Any]:
    """Install self-hosted harbor and prepare node-side push/pull access.

    真源 = 本仓 scripts/harbor/install-harbor.sh（bitnami chart 27.0.3、admin 口令随机生成
    从 harbor-core-envvars 取回、独立 harbor-gateway 网关暴露）。云上差异点走参数：
    chart 镜像经 bootstrap 仓库备货（global.imageRegistry），envoy 数据面直拉 quay，
    节点 DNS 经 /etc/hosts 指网关 svc ClusterIP（本地真源是 CoreDNS rewrite，kind 专属）。
    Returns an evidence dict; raises RuntimeError on hard failures (caller
    surfaces them as case failure, not SKIP — harbor install is part of the
    combo under test).
    """
    bootstrap_base = fallback_registry_base
    evidence: dict[str, Any] = {"bootstrap": bootstrap_base, "steps": []}
    chart_path = _find_harbor_chart(executor, remote_work, timeout)

    # 0) 已就绪复用：harbor 跨组合共享（clean_sdp 不卸 harbor release），全部副本
    #    满员则跳过 install/gateway/就绪等待三段，仅保留 DNS/login/project 幂等收尾
    already_ready = _harbor_already_ready(executor, timeout)
    evidence["already_ready"] = already_ready
    if already_ready:
        # 复用路径不进安装分支，pods_ready 断言按就绪事实置位（A-harbor 取值来源）
        evidence["pods_ready"] = True

    workdir = ""
    steps: list[SSHResult] = []
    try:
        if not already_ready:
            # 0b) harbor ns 先行：pull secret/TLS secret 都建在 harbor ns，
            #     而 helm 的 --create-namespace 在 install 阶段才建 ns（顺序倒置）
            ns = executor.execute(
                "kubectl create ns harbor --dry-run=client -o yaml "
                "| kubectl apply -f -",
                timeout=timeout,
            )
            evidence["steps"].append(ns)
            if not ns.ok:
                raise RuntimeError(f"create ns harbor failed: {ns.stderr.strip()}")

            # 0c) 残留 PVC 清理：release 不存在但 PVC 在 = 卸载残留。bitnami chart
            #     只在 DB 未初始化时种子 admin 密码（"already has its encrypted
            #     password"），旧 DB 的旧密码与新 secret 的随机密码错位 → 登录
            #     永久 401。按显式名单删（--all 类批量删除不做）。
            pvc_q = executor.execute(
                "kubectl -n harbor get pvc -o jsonpath='{.items[*].metadata.name}'",
                timeout=timeout,
            )
            evidence["steps"].append(pvc_q)
            stale_pvcs = pvc_q.stdout.split()
            evidence["stale_pvcs_removed"] = []
            if stale_pvcs:
                names = " ".join(shlex.quote(name) for name in stale_pvcs)
                pvc_del = executor.execute(
                    f"kubectl -n harbor delete pvc {names} --wait=false",
                    timeout=timeout,
                )
                evidence["steps"].append(pvc_del)
                if not pvc_del.ok:
                    raise RuntimeError(
                        f"stale harbor PVC cleanup failed: {pvc_del.stderr.strip()}"
                    )
                evidence["stale_pvcs_removed"] = stale_pvcs

            # 1) bootstrap 拉取凭据（harbor pod 从 bootstrap 仓库拉 bitnamilegacy 镜像）
            bootstrap_host = bootstrap_base.split("/")[0]
            pull_secret = ensure_pull_secret(executor, "harbor", bootstrap_host, timeout)
            evidence["pull_secret"] = pull_secret

            # 2) harbor-tls（cert 产物目录，SAN *.sdpworkflow.com 由 cert-create.sh 保证）
            cert_dir = shlex.quote(CERT_DIR)
            tls = executor.execute(
                f"kubectl create secret tls harbor-tls -n harbor "
                f"--cert={cert_dir}/harbor.crt --key={cert_dir}/harbor.key "
                f"--dry-run=client -o yaml | kubectl apply -f -",
                timeout=timeout,
            )
            evidence["steps"].append(tls)
            if not tls.ok:
                raise RuntimeError(f"harbor-tls secret failed: {tls.stderr.strip()}")

            # 3) 渲染 values + gateway 并落盘节点（values 与 guard 核验共用 render_harbor_values）
            values_text = render_harbor_values(harbor_cfg, bootstrap_base, storage_class)
            gateway_text = (
                HARBOR_GATEWAY_TEMPLATE.replace("__NAMESPACE__", "harbor")
                .replace("__EXTERNAL_URL__", harbor_cfg.addr)
                .replace("__ENVOY_IMAGE__", HARBOR_ENVOY_IMAGE)
                .replace("__PULL_SECRET_NAME__", PULL_SECRET_NAME)
            )
            mktemp = executor.execute("mktemp -d", timeout=timeout)
            steps.append(mktemp)
            if not mktemp.ok:
                raise RuntimeError(f"mktemp -d failed: {mktemp.stderr.strip()}")
            workdir = mktemp.stdout.strip()
            if not workdir:
                raise RuntimeError("mktemp -d returned an empty workdir")
            values_step = executor.execute(
                f"cat > {workdir}/values.yaml <<'HVEOF'\n{values_text}\nHVEOF",
                timeout=timeout,
            )
            steps.append(values_step)
            if not values_step.ok:
                raise RuntimeError(f"write harbor values failed: {values_step.stderr.strip()}")
            gateway_step = executor.execute(
                f"cat > {workdir}/gateway.yaml <<'HGEOF'\n{gateway_text}\nHGEOF",
                timeout=timeout,
            )
            steps.append(gateway_step)
            if not gateway_step.ok:
                raise RuntimeError(f"write harbor gateway failed: {gateway_step.stderr.strip()}")

            # 4) 安装收口（helm install + pods 收敛 + 网关 apply + envoy svc 发现
            #    + Gateway Programmed）→ scripts/harbor/install-harbor.sh（安装真源；
            #    脚本内含最长 poll_timeout 的收敛轮询，SSH 命令超时须覆盖总时长）
            _upload_script(
                executor,
                HARBOR_SCRIPTS_DIR / "install-harbor.sh",
                HARBOR_REMOTE_DIR,
                "install-harbor.sh",
                timeout,
            )
            install = executor.execute(
                f"bash {shlex.quote(HARBOR_REMOTE_DIR)}/install-harbor.sh "
                f"--chart {shlex.quote(chart_path)} "
                f"--values {shlex.quote(workdir)}/values.yaml "
                f"--gateway-yaml {shlex.quote(workdir)}/gateway.yaml "
                f"--namespace harbor --gateway-name harbor-gateway "
                f"--timeout {int(poll_timeout)}",
                timeout=timeout + poll_timeout,
            )
            evidence["steps"].append(install)
            if not install.ok:
                raise RuntimeError(
                    f"install-harbor.sh failed: "
                    f"{install.stderr.strip() or install.stdout.strip()}"
                )
            # 脚本成功即收敛；pods_ready 取就绪事实（A-harbor 断言取值来源）
            evidence["pods_ready"] = _pods_ready(
                executor, "harbor", "app.kubernetes.io/name=harbor", timeout
            )

        # 7) 节点 DNS：harbor 域名指网关数据面 svc ClusterIP（幂等，清旧行再写）。
        # EG v1.6 的数据面 svc 落在控制器所在 ns（envoy-gateway-system），不在
        # Gateway 同 ns——按 owning-gateway-name label 全集群发现（与
        # install-harbor.sh 同路径），svc 出现滞后由轮询消竞态
        envoy_ip = ""

        def _find_envoy_svc() -> bool:
            nonlocal envoy_ip
            svc_q = executor.execute(
                "kubectl get svc -A "
                "-l gateway.envoyproxy.io/owning-gateway-name=harbor-gateway "
                "-o jsonpath='{range .items[*]}{.spec.clusterIP}{\"\\n\"}{end}'",
                timeout=timeout,
            )
            evidence["steps"].append(svc_q)
            ip = svc_q.stdout.strip().splitlines()[0] if svc_q.ok else ""
            if ip and ip != "None":
                envoy_ip = ip
                return True
            return False

        try:
            WaitHelper(timeout=poll_timeout, interval=interval).until_true(
                _find_envoy_svc
            )
        except WaitTimeout:
            pass
        if not envoy_ip:
            raise RuntimeError("harbor envoy dataplane service (443) not found")
        evidence["envoy_cluster_ip"] = envoy_ip
        dns = executor.execute(
            f'grep -v "{harbor_cfg.addr}" /etc/hosts > /tmp/hosts.sdp && '
            f'printf "%s %s\\n" {shlex.quote(envoy_ip)} {shlex.quote(harbor_cfg.addr)} '
            f">> /tmp/hosts.sdp && cp /tmp/hosts.sdp /etc/hosts && rm -f /tmp/hosts.sdp",
            timeout=timeout,
        )
        evidence["steps"].append(dns)
        evidence["node_dns_updated"] = dns.ok

        # 8) admin 口令取回 + 节点 login（口令只在远端 shell 内流转，命令串无凭据）
        # login 前置：harbor 域名证书由共享 CA 签发，节点系统信任库缺 CA 时
        # nerdctl login 直接 x509 unknown authority——幂等安装 CA 后 update-ca-trust
        ca_trust = executor.execute(
            f"ca={shlex.quote(CERT_DIR)}/ca.crt; "
            f"[ -s \"$ca\" ] && cp \"$ca\" /etc/pki/ca-trust/source/anchors/sdp-ca.crt "
            "&& update-ca-trust extract",
            timeout=timeout,
        )
        evidence["steps"].append(ca_trust)
        evidence["node_ca_trusted"] = ca_trust.ok
        login = executor.execute(
            f'PASS=$(kubectl -n harbor get secret harbor-core-envvars '
            f"-o jsonpath='{{.data.HARBOR_ADMIN_PASSWORD}}' | base64 -d) && "
            f'printf "%s" "$PASS" | {runtime} login {shlex.quote(harbor_cfg.addr)} '
            f"-u admin --password-stdin",
            timeout=timeout,
        )
        evidence["steps"].append(login)
        evidence["node_logged_in"] = login.ok

        # 9) project 幂等创建（经 /etc/hosts 已映射的外部域名走网关数据面；
        #    节点宿主机解析不了 *.svc，集群内 service 地址在此不可达；-k 依赖
        #    已装的 CA 信任链之外的宽松校验，域名与证书 SAN 由 cert-create 保证）
        project_api = executor.execute(
            f'PASS=$(kubectl -n harbor get secret harbor-core-envvars '
            f"-o jsonpath='{{.data.HARBOR_ADMIN_PASSWORD}}' | base64 -d) && "
            f'code=$(curl -s -k -o /dev/null -w "%{{http_code}}" '
            f'-u "admin:$PASS" -X POST -H "Content-Type: application/json" '
            f'-d \'{{"project_name":"{harbor_cfg.project}","public":true}}\' '
            f"https://{harbor_cfg.addr}/api/v2.0/projects) && "
            f'echo "harbor-project-http:$code"',
            timeout=timeout,
        )
        evidence["steps"].append(project_api)
        evidence["project_http"] = (
            project_api.stdout.strip().removeprefix("harbor-project-http:")
            if project_api.ok
            else ""
        )
    finally:
        if workdir:
            executor.execute(f"rm -rf {workdir}", timeout=timeout)

    # 节点侧 harbor 镜像拉取可达性：harbor 复用路径也可能被清理过该 DaemonSet，
    # 故无条件确保每节点 hosts + certs.d/hosts.toml 就位（平台 pod 拉镜像前提）。
    # 网关 IP 复用 DNS 段的全集群 label 发现值（数据面 svc 在 envoy-gateway-system
    # ns 且名字带 hash 后缀，按名/按端口都取不到；ClusterIP 可能在重建后变化）。
    gateway_ip = envoy_ip
    node_ds = ensure_harbor_node_access(
        executor, harbor_cfg, gateway_ip, timeout, interval, poll_timeout
    )
    evidence["node_access_ds"] = node_ds

    evidence["steps"] = [asdict(s) for s in steps] + [
        asdict(s) if isinstance(s, SSHResult) else s for s in evidence["steps"]
    ]
    return evidence


@dataclass(frozen=True)
class PackageCandidate:
    """One remote bundle; ``build_stamp`` makes candidate selection deterministic."""

    path: str
    component: str
    version: str
    arch: str
    build_stamp: str


@dataclass
class DeployPlan:
    """Single-component deployment plan; ``chart_dir`` is relative to the temp workdir.

    镜像 tag 不在 plan 期固化：不可变 tag（版本+构建时间戳）的权威值在包内
    chart 渲染产物里，由 commit_deployment 解包后解析（registry 前缀在此配置）。
    """

    component: str
    package: PackageCandidate
    registry: str
    chart_dir: str
    namespace: str
    helm_sets: list[str]
    # runner 专用前置（RUNNER-ENROLL-ONLY-2026-12-16）：commit_deployment 在
    # helm 段之前消费——hub API 建 target → join-bundle 取一次性 enroll token →
    # patch 进平台 Secret 的 enroll-token key（chart target.enrollTokenRef 指向它）。
    enroll_prep: dict[str, str] | None = None


@dataclass
class DeployEvidence:
    """Atomic command results for one component; ``workdir`` is removed in ``finally``."""

    steps: list[SSHResult] = field(default_factory=list)
    workdir: str = ""
    image_ref: str = ""  # 从包内 chart 解析出的完整镜像引用（A5 断言的期望值）


@dataclass
class ConvergeState:
    """Last observed runtime snapshot; returned even when the wait times out."""

    releases: dict[str, str] = field(default_factory=dict)
    image_refs: dict[str, str] = field(default_factory=dict)
    ready: dict[str, bool] = field(default_factory=dict)


def resolve_target_version(registry: VersionRegistry, requested: str = "") -> str:
    """Resolve the version identity from the top-level keys of ``version_registry``."""
    versions = list(registry.root)
    if requested:
        if requested not in registry.root:
            raise ValueError(f"version {requested!r} not in version_registry: {versions}")
        return requested
    if len(versions) != 1:
        raise RuntimeError(
            f"version_registry has {len(versions)} entries ({versions}); "
            "pass an explicit requested version"
        )
    return versions[0]


def resolve_arch(executor: SSHExecutor) -> str:
    """Map ``uname -m`` to the ``amd``/``arm`` token used in package names."""
    machine = executor.get_architecture().strip()
    if machine not in _ARCH_MAP:
        raise RuntimeError(
            f"unsupported architecture {machine!r}; expected x86_64 or aarch64"
        )
    return _ARCH_MAP[machine]


def list_package_candidates(
    executor: SSHExecutor, glob_pattern: str
) -> list[PackageCandidate]:
    """List remote files matching the configured glob, newest build stamp first."""
    remote_dir = str(PurePosixPath(glob_pattern).parent)
    name_pattern = PurePosixPath(glob_pattern).name
    result = executor.execute(
        f"find {shlex.quote(remote_dir)} -maxdepth 1 -type f "
        f"-name {shlex.quote(name_pattern)} -print"
    )
    if not result.ok:
        raise RuntimeError(
            f"list package candidates failed (exit={result.exit_code}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )

    candidates: list[PackageCandidate] = []
    for line in result.stdout.splitlines():
        path = line.strip()
        if not path or not fnmatch.fnmatch(PurePosixPath(path).name, name_pattern):
            continue
        match = _PACKAGE_NAME.match(PurePosixPath(path).name)
        if match is None:
            raise RuntimeError(f"package name does not match VERSIONING.md: {path}")
        candidates.append(
            PackageCandidate(
                path=path,
                component=match.group("component"),
                version=match.group("version"),
                arch=match.group("arch"),
                build_stamp=match.group("stamp"),
            )
        )
    return sorted(candidates, key=lambda item: item.build_stamp, reverse=True)


def verify_package(
    executor: SSHExecutor, pkg: PackageCandidate, longname: str, version: str
) -> SSHResult:
    """Return the raw ``tar -tzf`` result; the caller asserts the required entries."""
    del longname, version  # 断言在用例层，避免证据与判定分散在两处
    return executor.execute(f"tar -tzf {shlex.quote(pkg.path)}")


def build_deploy_plan(
    pkg: PackageCandidate,
    registry_addr: str,
    registry_project: str,
    namespace: str,
) -> DeployPlan:
    """Assemble the image reference and helm ``--set`` tokens for one component."""
    registry = "/".join(
        part
        for part in (registry_addr.strip().rstrip("/"), registry_project.strip().strip("/"))
        if part
    )
    if not registry:
        raise RuntimeError(
            "registry_addr/registry_project must be configured in default.common"
        )
    longname = f"software-distribution-platform-{pkg.component}"
    return DeployPlan(
        component=pkg.component,
        package=pkg,
        registry=registry,
        chart_dir=f"charts/{longname}",
        namespace=namespace,
        helm_sets=[
            "--set",
            f"namespace={namespace}",
        ],
    )


SECRET_MASK = "***MASKED***"


def mask_secrets(payload: Any, secrets: Any) -> Any:
    """Recursively replace known secret values in an evidence payload.

    记录脱敏挂点：helm --set / --env 命令串里的明文口令在落盘前按值掩码，
    命令结构与其余字段原样保留（证据可诊断价值不变）。已知口令集合 =
    db.password + 平台 Secret 的 admin-password / backend-client-secret。
    """
    tokens = [s for s in dict.fromkeys(secrets) if s]
    if not tokens:
        return payload

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, str):
            for token in tokens:
                if token in node:
                    node = node.replace(token, SECRET_MASK)
            return node
        return node

    return _walk(payload)


def _run_step(
    executor: SSHExecutor, command: str, evidence: DeployEvidence, timeout: float
) -> SSHResult:
    """Execute one atomic command, record it, and raise on non-zero exit."""
    result = executor.execute(command, timeout=timeout)
    evidence.steps.append(result)
    if not result.ok:
        raise RuntimeError(
            f"deploy command failed (exit={result.exit_code}, cmd={command!r}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result


def commit_deployment(
    executor: SSHExecutor, plan: DeployPlan, runtime: str, timeout: float
) -> DeployEvidence:
    """Extract, push the image, render the chart, then submit the helm release."""
    evidence = DeployEvidence()
    workdir = ""
    longname = f"software-distribution-platform-{plan.component}"
    try:
        workdir = _run_step(executor, "mktemp -d", evidence, timeout).stdout.strip()
        if not workdir:
            raise RuntimeError("mktemp -d returned an empty workdir")
        evidence.workdir = workdir

        _run_step(
            executor,
            f"tar -zxf {shlex.quote(plan.package.path)} -C {shlex.quote(workdir)}",
            evidence,
            timeout,
        )
        chart_dir = f"{workdir}/{plan.chart_dir}"
        # 镜像引用真源 = 包内 chart 渲染产物：tag（版本+构建时间戳，不可变 tag）由
        # build.sh 打包时写入，此处解析而非复刻命名约定；registry 前缀取配置
        # （remote registry 组合经 --set 覆盖目标仓库）。
        image_tag = _run_step(
            executor,
            "sed -nE 's/^[[:space:]]*imageAddr:[[:space:]]*(.*):([^:]*)[[:space:]]*$/"
            "\\2/p' "
            f"{shlex.quote(chart_dir)}/values.yaml | head -1",
            evidence,
            timeout,
        ).stdout.strip()
        if not image_tag or ":" in image_tag or "/" in image_tag:
            raise RuntimeError(
                f"cannot resolve imageAddr tag from {chart_dir}/values.yaml: "
                f"{image_tag!r}"
            )
        image_tar = f"{workdir}/images/{longname}-{image_tag}.tar"
        source_tag = f"{longname}:{image_tag}"
        evidence.image_ref = f"{plan.registry}/{longname}:{image_tag}"

        _run_step(
            executor, f"{runtime} load -i {shlex.quote(image_tar)}", evidence, timeout
        )
        _run_step(
            executor,
            f"{runtime} tag {shlex.quote(source_tag)} {shlex.quote(evidence.image_ref)}",
            evidence,
            timeout,
        )
        _run_step(
            executor, f"{runtime} push {shlex.quote(evidence.image_ref)}", evidence, timeout
        )

        helm_args = " ".join(shlex.quote(token) for token in plan.helm_sets)
        helm_args += " --set " + shlex.quote(f"image.imageAddr={evidence.image_ref}")
        # runner 专用前置（RUNNER-ENROLL-ONLY-2026-12-16）：hub 已部署且 API 可达
        # 后，先建 target → join-bundle 取一次性 enroll token → patch 进平台
        # Secret 的 enroll-token key，runner chart 的 target.enrollTokenRef 指向
        # 该 key。明文不出现在 evidence（见 ensure_runner_enroll_secret docstring）。
        if plan.enroll_prep:
            enroll = ensure_runner_enroll_secret(
                executor,
                plan.enroll_prep["api_base_url"],
                plan.enroll_prep["admin_password"],
                plan.enroll_prep["target_name"],
                plan.namespace,
                timeout,
            )
            evidence.steps.append(enroll)
            assert "enroll-patched" in enroll.stdout, (
                f"runner enroll bootstrap failed "
                f"(stdout={enroll.stdout.strip()!r}, "
                f"stderr={enroll.stderr.strip()[:200]!r})"
            )
        # namespace 先于 helm 就绪（与 env 部署真源 kubectl create ns 同构，幂等化）
        _run_step(
            executor,
            f"kubectl create namespace {shlex.quote(plan.namespace)} "
            f"--dry-run=client -o yaml | kubectl apply -f -",
            evidence,
            timeout,
        )
        # SM/svc 随 helm 接管迁移（26.12.0）：老增量环境的 metrics svc/SM 由告警
        # 通道带外创建、无 helm 所有权元数据，升级会被 SSA adoption 拒绝
        # （missing managed-by/release-name）。chart 全量重建同形对象，先删带外
        # 孤儿再升级（--ignore-not-found 对全新环境为空操作）。
        _run_step(
            executor,
            f"kubectl delete service,servicemonitor {shlex.quote(plan.component)}-metrics "
            f"-n {shlex.quote(plan.namespace)} --ignore-not-found",
            evidence,
            timeout,
        )
        _run_step(
            executor,
            f"helm template {plan.component} {shlex.quote(chart_dir)} "
            f"-n {shlex.quote(plan.namespace)} {helm_args}",
            evidence,
            timeout,
        )
        # helm v4 默认 server-side apply：升级 E2E 等带外 kubectl set/patch 会在
        # live 对象上残留字段所有权（kubectl-set/kubectl-patch），helm 改同字段即
        # SSA conflict。部署是期望态权威——--force-conflicts 强制收敛所有权归 helm，
        # 下次带外改字段再被部署覆盖时同样由本旗标裁决。
        _run_step(
            executor,
            f"helm upgrade --install --force-conflicts {plan.component} {shlex.quote(chart_dir)} "
            f"-n {shlex.quote(plan.namespace)} {helm_args}",
            evidence,
            timeout,
        )
    finally:
        if workdir:
            executor.execute(f"rm -rf {shlex.quote(workdir)}", timeout=timeout)
    return evidence


def _parse_json(output: str) -> dict[str, Any]:
    """Return an empty mapping for non-JSON output; the caller's assertion fails."""
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def wait_converged(
    executor: SSHExecutor,
    namespace: str,
    components: list[str],
    timeout: float,
    interval: float,
) -> ConvergeState:
    """Poll helm and kubectl until releases, image tags and pods are all ready."""
    state = ConvergeState()
    ns = shlex.quote(namespace)

    def _probe() -> bool:
        listed = executor.execute(f"helm list -n {ns} -o json")
        if listed.ok:
            payload = json.loads(listed.stdout) if listed.stdout.strip().startswith("[") else []
            state.releases = {
                str(item.get("name")): str(item.get("status", ""))
                for item in payload
                if isinstance(item, dict) and item.get("name")
            }

        # P-10 部署提速（单快照收敛探测）：每轮 probe 只发 2 条命令
        # （helm list + kubectl get pods 全量快照）；镜像 ref 在三组件全部
        # ready 后一次性取回——原先每轮 2N+1 条命令、每条一次 SSH 往返。
        pods_q = executor.execute(f"kubectl get pods -n {ns} -o json")
        all_items = _parse_json(pods_q.stdout).get("items", []) if pods_q.ok else []
        state.ready = {}
        for component in components:
            # 标签候选链：自研 chart 用 app=<component>；子 chart（如 keycloakx）
            # 用 app.kubernetes.io/instance=<release>。两条都查，命中 pods 的
            # 全部要求就绪（hub 的 release 同时涵盖 hub deployment 与 keycloak）。
            pods_by_selector = [
                item
                for item in all_items
                if isinstance(item, dict)
                and (
                    (item.get("metadata", {}).get("labels") or {}).get(
                        "app.kubernetes.io/instance"
                    )
                    == component
                    or (item.get("metadata", {}).get("labels") or {}).get("app")
                    == component
                )
            ]
            state.ready[component] = bool(pods_by_selector) and all(
                item.get("status", {}).get("phase") == "Running"
                and bool(item.get("status", {}).get("containerStatuses"))
                and all(
                    bool(container.get("ready"))
                    for container in item.get("status", {}).get("containerStatuses", [])
                )
                for item in pods_by_selector
            )

        if all(state.ready.get(component) for component in components):
            state.image_refs = {}
            for component in components:
                values = executor.execute(
                    f"helm get values {shlex.quote(component)} -n {ns} -o json"
                )
                if values.ok:
                    payload = _parse_json(values.stdout)
                    image = payload.get("image")
                    if isinstance(image, dict) and image.get("imageAddr"):
                        state.image_refs[component] = str(image["imageAddr"])

        return (
            all(component in state.releases for component in components)
            and all(state.image_refs.get(component) for component in components)
            and all(state.ready.get(component) for component in components)
        )

    try:
        WaitHelper(timeout=timeout, interval=interval).until_true(_probe)
    except WaitTimeout:
        pass  # 返回最后快照，让 A4-A6 断言给出具体失败项
    return state


def check_database_ready(
    executor: SSHExecutor,
    pg_image_ref: str,
    namespace: str,
    db_host: str,
    db_port: int,
    db_user: str,
    timeout: float,
) -> None:
    """Probe database readiness from inside the cluster pod network; SKIP when unreachable.

    The probe runs ``pg_isready`` in a disposable ``pg_image_ref`` pod
    created via ``kubectl run --rm`` — the authoritative network position of
    the real consumers (hub/keycloak pods): ``*.svc`` names resolve through
    cluster DNS natively and external addresses are reached over the
    pod-network SNAT path, both without host-side workarounds. Pullability is
    guaranteed by ``ensure_registry_image`` (image pushed) plus
    ``ensure_pull_secret`` (default SA imagePullSecrets patch, inherited by
    the probe pod). Covers the in-cluster service address (``db_mode=local``)
    and an external database address (``db_mode=remote``).
    """
    if not db_host:
        pytest.skip("db_host not configured")
    probe_pod = "sdp-db-probe-$(date +%s)"
    probe = executor.execute(
        f"kubectl -n {shlex.quote(namespace)} run {probe_pod} --rm -i --restart=Never "
        f"--image={shlex.quote(pg_image_ref)} -- "
        f"pg_isready -h {shlex.quote(db_host)} -p {int(db_port)} -U {shlex.quote(db_user)}",
        timeout=timeout,
    )
    if not probe.ok or "accepting connections" not in probe.stdout:
        detail = (probe.stderr or probe.stdout).strip() or f"exit={probe.exit_code}"
        pytest.skip(f"database not ready ({db_host}:{db_port}): {detail}")


def reset_artifact_store_identity(
    executor: SSHExecutor,
    db: Any,
    pg_image_ref: str,
    namespace: str,
    timeout: float,
) -> None:
    """外部 DB 全量重装时复位制品卷身份记录（platform_settings.artifact_fs_identity）。

    hub §7 启动自检比对制品卷 ``.store-id`` 与 platform_settings 记录，不一致即
    拒绝启动（防意外换盘静默丢制品）。全量 clean→deploy 是有意换盘：clean 删
    PVC 换新盘后，持久外部库里的旧记录必须清掉让新盘重新登记——db_mode=local
    随 PG 清库自然复位，仅外部 DB 组合需要显式清除。经一次性 psql pod 执行
    （与 check_database_ready 同型：pod 网络位置即真实消费方位置）。
    """
    probe_pod = "sdp-id-reset-$(date +%s)"
    sql = "DELETE FROM platform_settings WHERE key='artifact_fs_identity'"
    result = executor.execute(
        f"kubectl -n {shlex.quote(namespace)} run {probe_pod} --rm -i --restart=Never "
        f"--image={shlex.quote(pg_image_ref)} "
        f"--env=PGPASSWORD={shlex.quote(db.password)} "
        f"--env=PGSSLMODE={shlex.quote(db.sslmode)} "
        f"-- psql -h {shlex.quote(db.host)} -p {int(db.port)} -U {shlex.quote(db.user)} "
        f"-d {shlex.quote(db.dbname)} -tAc {shlex.quote(sql)}",
        timeout=timeout,
    )
    out = (result.stdout or "").strip()
    if not result.ok or not out.startswith("DELETE"):
        raise RuntimeError(
            f"artifact store identity reset failed on external db {db.host}: "
            f"out={out!r} stderr={(result.stderr or '').strip()!r}"
        )


NODE_TOOLS_DIR = Path(__file__).resolve().parents[2] / "scripts"
NODE_TOOL_ARCHES = {"amd": "amd64", "arm": "arm64"}


def ensure_node_tools(
    executor: SSHExecutor, arch: str, timeout: float
) -> None:
    """部署链硬依赖工具（nerdctl/helm）预检查与自举安装。

    顺序：节点 ``command -v`` 在位即过；缺失则从本地 ``sdp-pytest/scripts/<tool>/``
    取对应架构的官方二进制 tar（``<tool>-*-linux-<amd64|arm64>.tar.gz``，版本通配
    不写死，命中多版本时自然序取最新）上传安装；
    本地包也没有 → ``pytest.fail``——部署链硬依赖不得降级为 SKIP（缺工具的部署
    必然失败，早失败省掉整轮半程部署）。安装验收以 version 命令输出为准（仅
    ``command -v`` 通过可能是残缺安装）。tar 形态差异按工具分支处理：nerdctl tar
    根下即二进制；helm tar 内嵌 ``linux-<arch>/helm`` 目录。
    """
    local_arch = NODE_TOOL_ARCHES[arch]
    for tool in ("nerdctl", "helm"):
        probe = executor.execute(f"command -v {tool} >/dev/null 2>&1", timeout=timeout)
        if probe.ok:
            continue
        pkg_dir = NODE_TOOLS_DIR / tool
        candidates = sorted(
            pkg_dir.glob(f"{tool}-*-linux-{local_arch}.tar.gz"),
            key=lambda p: [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", p.name)],
        )
        if not candidates:
            pytest.fail(
                f"{tool} missing on node and no local package to install: "
                f"expected {pkg_dir}/{tool}-*-linux-{local_arch}.tar.gz"
            )
        tar_path = candidates[-1]  # 通配命中多版本时自然序取最新（与 list_package_candidates 的 newest-first 同语义）
        remote_tar = f"/tmp/{tar_path.name}"
        executor.scp_via_jump(str(tar_path), remote_tar)
        if tool == "nerdctl":
            install = (
                f"tar -xzf {shlex.quote(remote_tar)} -C /usr/local/bin nerdctl "
                "&& chmod 755 /usr/local/bin/nerdctl"
            )
            verify = "nerdctl --version"
        else:
            install = (
                f"tar -xzf {shlex.quote(remote_tar)} -C /tmp "
                f"&& install -m 755 /tmp/linux-{local_arch}/{tool} /usr/local/bin/{tool} "
                f"&& rm -rf /tmp/linux-{local_arch}"
            )
            verify = "helm version --short"
        result = executor.execute(
            f"{install} && {verify} && rm -f {shlex.quote(remote_tar)}",
            timeout=timeout,
        )
        if not result.ok:
            pytest.fail(
                f"{tool} install from {tar_path.name} failed: "
                f"{(result.stderr or result.stdout).strip()}"
            )


REQUIRED_CERT_FILES = (
    "ca.key",
    "ca.crt",
    "console.crt",
    "console.key",
    "hub.crt",
    "hub.key",
    "hub-keycloak-http.crt",
    "hub-keycloak-http.key",
    "harbor.crt",
    "harbor.key",
)


def ensure_certs(
    executor: SSHExecutor, namespace: str, domainname: str, timeout: float
) -> None:
    """证书在位保证（生成真源=scripts/cert-build）：缺失时上传脚本全量重签。

    required 文件探测（CERT_DIR=/root/sdp/certs 唯一产物目录，ca.key 是 CA
    存在性判定的输入必须在内）→ 任一文件缺失即对全部组件跑
    self-signed-ca-cert.sh（CERTPATH=CERT_DIR，SAN 覆盖
    ``<svc>.<ns>.svc.cluster.local`` 链与 ``*.<domainname>``）→ 复测；补签失败
    pytest.skip（生成失败不假绿）。全量重签语义：脚本对缺失 ca.key/ca.crt 会
    重新生成 CA——只补缺的部分会留下「新 CA × 旧组件证书」混合体，BackendTLSPolicy
    用各 secret 的 ca.crt 验证组件证书即 CERTIFICATE_VERIFY_FAILED（503 铁证）；
    同一把 CA 下全量重签几秒完成且幂等。"""
    probe_cmd = (
        f"for f in {' '.join(REQUIRED_CERT_FILES)}; do "
        f'[ -s "{CERT_DIR}/$f" ] || echo "missing: $f"; done'
    )
    probe = executor.execute(probe_cmd, timeout=timeout)
    missing = [
        line.removeprefix("missing: ")
        for line in probe.stdout.splitlines()
        if line.startswith("missing: ")
    ]
    if probe.ok and not missing:
        return

    local_script = CERT_SCRIPTS_DIR / "self-signed-ca-cert.sh"
    _upload_script(
        executor, local_script, CERT_SCRIPTS_REMOTE_DIR, "self-signed-ca-cert.sh", timeout
    )
    ns = shlex.quote(namespace)
    dn = shlex.quote(domainname)
    # 任一缺失即全量重签四组件（脚本对缺失 ca.key/ca.crt 会重建 CA，只补缺
    # 会留下「新 CA × 旧组件证书」混合体；CERT_COMPONENTS 与 hub 仓 scripts/cert-build/cert-create.sh 同源）
    for component in CERT_COMPONENTS:
        result = executor.execute(
            f"CERTPATH={CERT_DIR} bash {shlex.quote(CERT_SCRIPTS_REMOTE_DIR)}"
            f"/self-signed-ca-cert.sh --service {shlex.quote(component)} "
            f"--namespace {ns} --domainname {dn}",
            timeout=timeout,
        )
        if not result.ok:
            pytest.skip(
                f"cert generation failed for {component}: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
    recheck = executor.execute(probe_cmd, timeout=timeout)
    still_missing = [
        line.removeprefix("missing: ")
        for line in recheck.stdout.splitlines()
        if line.startswith("missing: ")
    ]
    if not recheck.ok or still_missing:
        pytest.skip(
            f"certs still missing under {CERT_DIR} after generation: "
            + ", ".join(still_missing or ["probe failed"])
        )


@dataclass
class Prereqs:
    """check_prerequisites 的探测结果：调用方不再重复探测，也无需记忆元组顺序。"""

    version: str
    arch: str
    runtime: str
    packages: dict[str, PackageCandidate]


def check_prerequisites(
    executor: SSHExecutor,
    registry: VersionRegistry,
    registry_addr: str,
    registry_project: str,
    namespace: str,
    timeout: float,
    registry_login_probe: bool = True,
    domainname: str = "",
) -> Prereqs:
    """Probe all read-only prerequisites; SKIP on any missing item.

    Returns a :class:`Prereqs` so the caller never repeats a probe.
    Credential-helper setups are accepted without inspecting secrets: the
    push step itself proves whether the stored credential works.
    ``registry_login_probe=False`` covers registry_mode=local: node login to
    the not-yet-installed harbor happens inside deploy_harbor, so a
    pre-install probe would always fail. The database probe is NOT part of
    prerequisites — its timing depends on db_mode (remote: before deployment;
    local: after deploy_postgresql) and runs in the case body instead.
    ``domainname`` feeds ensure_certs' certificate SANs (public domain of the
    entry URL).
    """
    version = resolve_target_version(registry)
    arch = resolve_arch(executor)

    # 部署链硬依赖工具自举（nerdctl/helm）：缺则从本地 scripts/ 包安装，本地也没有
    # FAIL——硬依赖不得降级 SKIP。kubectl 是 CCE 节点自带件（无本地包语义），缺失维持 SKIP。
    ensure_node_tools(executor, arch, timeout)

    if not registry_addr or not registry_project:
        pytest.skip("registry_addr/registry_project not configured in default.common")

    packages: dict[str, PackageCandidate] = {}
    for component in COMPONENTS:
        entry = registry.root[version][component]
        glob_pattern = getattr(entry.packages["main"], arch)
        candidates = list_package_candidates(executor, glob_pattern)
        if not candidates:
            pytest.skip(f"package for {component} not found: {glob_pattern}")
        pkg = candidates[0]
        if pkg.component != component or pkg.version != version:
            raise RuntimeError(
                f"A1: {pkg.path} does not match {component}/{version}"
            )
        packages[component] = pkg

    probe = executor.execute(
        "command -v kubectl >/dev/null 2>&1", timeout=timeout
    )
    if not probe.ok:
        pytest.skip(f"kubectl not found on node (exit={probe.exit_code})")

    # 证书在位保证：缺失时调 scripts/cert-build 按组件补签（见 ensure_certs）；
    # 补签失败 SKIP 并带缺失清单，不假绿
    ensure_certs(executor, namespace, domainname, timeout)

    # DB 探针不在前置内：时序依赖 db_mode（remote=部署前 / local=deploy_postgresql 后），
    # 由用例体按 combo 调用 check_database_ready。

    try:
        runtime = detect_runtime(executor, timeout=timeout)
    except RuntimeError as exc:
        pytest.skip(f"container runtime not available on node: {exc}")

    if registry_login_probe:
        config = executor.execute(
            'cat "${DOCKER_CONFIG:-$HOME/.docker}/config.json" 2>/dev/null || true',
            timeout=timeout,
        )
        auth_data = _parse_json(config.stdout) if config.ok else {}
        auths = auth_data.get("auths") or {}
        helpers = auth_data.get("credHelpers") or {}
        has_store = bool(auth_data.get("credsStore"))
        host = registry_addr.strip().rstrip("/").split("//")[-1].split("/")[0]
        logged_in = has_store or any(host in str(key) for key in (*auths, *helpers))
        if not logged_in:
            pytest.skip(
                f"registry {host} not logged in on node: "
                "run docker/nerdctl login on the jump host or configure a credential helper"
            )

    return Prereqs(version=version, arch=arch, runtime=runtime, packages=packages)


# keycloak tag 不在此固化：备货经 ensure_bundle_images 从包内 tar 文件名解析
# （与 build.sh/chart 同源），上游兜底引用见 sdp-node-ops.sh stock
PG_IMAGE_TAG = "16-alpine"  # PG manifest 模板与 sdp-node-ops.sh stock 同源版本
PG_IMAGE_TAR = "/root/sdp/postgres_16-alpine.tar"  # 节点侧兜底 tar（节点本地执行现场，不入库；ensure_registry_image 按 pull 探针 miss 时 load→tag→push 到当前环境 registry——2026-12-10 registry-local 全量部署已备进 Harbor，探针命中；fresh 节点首次部署时 tar 仍是离线备货唯一来源）
HARBOR_READY_POLL_TIMEOUT = 600.0  # harbor pods ready 最长 600s


def ensure_registry_image(
    executor: SSHExecutor,
    runtime: str,
    image_ref: str,
    registry_base: str,
    stock_item: dict[str, str] | None,
    timeout: float,
) -> list[SSHResult]:
    """Pull-probe ``image_ref`` on the node; on miss, stock it from ``stock_item``.

    The pull probe doubles as existence proof (the registry copy is what pods
    will consume) and node-side cache warm-up. ``stock_item`` follows the
    stocking semantics of hub 仓 scripts/sdp-node-ops.sh stock subcommand.
    """
    probe = executor.execute(f"{runtime} pull {shlex.quote(image_ref)}", timeout=timeout)
    if probe.ok:
        return [probe]
    if stock_item is None:
        raise RuntimeError(
            f"image {image_ref} unavailable in registry and no stock source: "
            f"{probe.stderr.strip() or probe.stdout.strip()}"
        )
    item = dict(stock_item)
    item["target"] = image_ref.rsplit(":", 1)[0].rsplit("/", 1)[-1]
    item["tag"] = image_ref.rsplit(":", 1)[1]
    return stock_registry_images(executor, runtime, registry_base, (item,), timeout)


def ensure_bundle_images(
    executor: SSHExecutor,
    runtime: str,
    hub_package: str,
    registry_base: str,
    timeout: float,
) -> list[SSHResult]:
    """把 hub 发布包内附带的非组件镜像 tar 全量备货到目标 registry。

    包内 ``images/<repo-path>/<name>-<tag>.tar``（组件自身 tar 由 commit_deployment
    消费）由 build.sh 打包，文件名与包内 chart / 运行时引用同源——repo/tag 从文件
    名解析（支持嵌套 repo 路径如 ``images/sdp/busybox-1.36.tar`` → repo
    ``sdp/busybox``），用例侧不复刻命名约定（消双源漂移；chart 升级换 tag 无须同
    步用例）。registry 已有同名镜像时 pull 探针直接命中；缺失时 load→tag→push，
    部署不依赖上游镜像源可达。load 输出解析实际引用（build.sh 按上游完整引用 save）。
    """
    listing = executor.execute(
        f"tar -tzf {shlex.quote(hub_package)} | grep -E '^images/.+[.]tar$'",
        timeout=timeout,
    )
    if not listing.ok:
        raise RuntimeError(
            f"bundle image listing failed: {listing.stderr.strip() or listing.stdout.strip()}"
        )
    component_prefixes = tuple(
        f"images/software-distribution-platform-{c}-" for c in COMPONENTS
    )
    tar_names = [
        line.strip()
        for line in listing.stdout.splitlines()
        if line.strip().startswith("images/")
        and line.strip().endswith(".tar")
        and not line.strip().startswith(component_prefixes)
    ]
    if not tar_names:
        return []
    steps: list[SSHResult] = []

    def _step(command: str) -> SSHResult:
        result = executor.execute(command, timeout=timeout)
        steps.append(result)
        if not result.ok:
            raise RuntimeError(
                f"bundle image stock failed (exit={result.exit_code}, "
                f"cmd={command!r}): {result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    workdir = ""
    try:
        workdir = executor.execute("mktemp -d", timeout=timeout).stdout.strip()
        if not workdir:
            raise RuntimeError("mktemp -d returned an empty workdir")
        for tar_name in tar_names:
            base = tar_name.removeprefix("images/").removesuffix(".tar")
            name, tag = base.rsplit("-", 1)
            target_ref = f"{registry_base}/{name}:{tag}"
            probe = executor.execute(
                f"{runtime} pull {shlex.quote(target_ref)}", timeout=timeout
            )
            steps.append(probe)
            if probe.ok:
                continue
            _step(
                f"tar -zxf {shlex.quote(hub_package)} -C {shlex.quote(workdir)} "
                f"{tar_name}"
            )
            load = _step(f"{runtime} load -i {shlex.quote(workdir)}/{tar_name}")
            loaded = [
                line.split(":", 1)[1].strip()
                for line in load.stdout.splitlines()
                if line.startswith("Loaded image:")
            ]
            # OCI index tar 会额外导入 import@sha256:<digest> 伪引用，同名 tag
            # 也可能重复输出多条——按"不含 digest 引用"过滤后去重，仍不唯一即失败
            tagged = sorted({ref for ref in loaded if ref and "@" not in ref})
            if len(tagged) != 1:
                raise RuntimeError(
                    f"cannot resolve loaded image ref from load output: "
                    f"{load.stdout.strip()!r} (tar={tar_name}, candidates={tagged})"
                )
            _step(
                f"{runtime} tag {shlex.quote(tagged[0])} "
                f"{shlex.quote(target_ref)}"
            )
            _step(f"{runtime} push {shlex.quote(target_ref)}")
    finally:
        if workdir:
            executor.execute(f"rm -rf {shlex.quote(workdir)}", timeout=timeout)
    return steps


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class _PhaseClock:
    """Per-phase wall-clock recorder; each phase lands in evidence JSON "phases".

    SSHResult.duration 只覆盖单条远端命令；轮询 sleep、本地构造与 P-9 并行
    overlap 不落在任何命令里。阶段墙钟补齐这部分，作为部署耗时分析的分段
    报表数据源。start/stop 配对记录；异常路径不落 stop（仅成功运行写证据，
    phases 缺项即失败运行，不影响归因）。
    """

    def __init__(self) -> None:
        self.phases: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, tuple[float, str]] = {}
        self._total_started = time.monotonic()
        self._total_started_iso = _utc_now_iso()

    def start(self, name: str) -> None:
        self._pending[name] = (time.monotonic(), _utc_now_iso())

    def stop(self, name: str) -> None:
        if name not in self._pending:
            return
        started, started_iso = self._pending.pop(name)
        self.phases[name] = {
            "started": started_iso,
            "finished": _utc_now_iso(),
            "wall_seconds": round(time.monotonic() - started, 3),
        }

    def skip(self, name: str) -> None:
        """Record a skipped phase; the phase report distinguishes 跳过 from completion."""
        self.phases[name] = {
            "started": None,
            "finished": None,
            "skipped": True,
            "wall_seconds": 0.0,
        }

    def summary(self) -> dict[str, Any]:
        phases = dict(self.phases)
        phases["total"] = {
            "started": self._total_started_iso,
            "finished": _utc_now_iso(),
            "wall_seconds": round(time.monotonic() - self._total_started, 3),
        }
        return phases


def _run_deploy_combo(
    request: pytest.FixtureRequest,
    db_mode: str,
    registry_mode: str,
    ssh_executor: SSHExecutor,
    ssh_config: Any,
    node_config: Any,
    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
    artifact_nfs: bool = False,
) -> None:
    """Deploy SDP for one db×registry combo and prove the cluster reached a ready state.

    Every combo runs the full clean→deploy→converge cycle on its own (state
    isolation, combos never depend on each other); the 2×2 matrix is four
    named test functions below（组合与参数排定，不经配置开关）.

    ``artifact_nfs=True`` = 存储对接场景：制品 PVC 改挂外部 NFS 静态 PV
    （部署前幂等 apply PV + helm --set 覆盖 + 收敛后 PVC 绑定断言），与
    db×registry 维度正交。
    """
    combo = combo_token(db_mode, registry_mode, artifact_nfs)
    namespace = api_config.namespace
    # 增量语义由既有开关派生（不设独立旋钮）：clean_before_install=false =
    # 保留旧部署面（前提 = 同环境全量成功跑过一次）——跳过 clean/stock，
    # certs/gateway/PG 改在位断言（A-inc）
    incremental = not common_config.clean_before_install
    db = resolve_db_config(common_config, db_mode, namespace)
    registry_addr, registry_project = resolve_registry_targets(
        common_config, registry_mode
    )
    storage_class = _extra_sets_value(common_config, "artifact.storageClassName")
    # harbor bootstrap 仓库 = 安装前已可达的外部仓库（common 层 registry_addr/project）。
    # 不能用 registry_mode 解析结果：local 模式解析出 harbor 自身，拿安装目标当
    # bootstrap 是鸡生蛋（harbor 未就绪时 chart 镜像无处拉取）。
    external_registry_base = (
        f"{common_config.registry_addr.strip().rstrip('/')}/"
        f"{common_config.registry_project.strip().strip('/')}"
    )

    clock = _PhaseClock()
    clock.start("prerequisites")
    if registry_mode == "local":
        check_selfhosted_harbor_prerequisites(
            ssh_executor,
            common_config.registry_harbor,
            node_config.remote_work,
            external_registry_base,
            storage_class,
            ssh_config.wait_command_timeout,
        )

    # 证书 SAN 公开域名：入口 URL host 去 www. 前缀（www.sdpworkflow.com →
    # sdpworkflow.com，通配 *.<domainname> 须覆盖一级子域）
    cert_domainname = (urlparse(common_config.web_base_url).hostname or "").removeprefix(
        "www."
    )
    prereqs = check_prerequisites(
        ssh_executor,
        version_registry,
        registry_addr,
        registry_project,
        namespace,
        ssh_config.timeout,
        registry_login_probe=(registry_mode != "local"),
        domainname=cert_domainname,
    )

    # StorageClass 预检（A-sc）：helm_extra_sets 指定 storageClassName 而集群无此
    # SC 属确定性错误，在清理/安装前早失败
    if storage_class:
        sc_check = check_storage_class(
            ssh_executor, storage_class, ssh_config.wait_command_timeout
        )
        assert sc_check.ok, (
            f"A-sc: StorageClass {storage_class!r} (helm_extra_sets "
            "artifact.storageClassName) does not exist on the cluster; "
            "deployment would fail at volume provisioning"
        )

    # 认证必配预检（A-auth）：两端 chart 对 auth.* 必配键 fail-closed（required，
    # 缺任一 helm install 即失败）。在清理/安装前早失败并给出可读原因，而不是
    # 把空值一路穿透到集群上的 helm install 才爆。
    # adminClientSecret 不在必配清单（2026-12-14）：真源改「.env 优先，Secret 兜底」
    # ——空时由 ensure_platform_secret 生成并持久化（见 PLATFORM_SECRET_PLAN）。
    for auth_key in (
        "auth.keycloakIssuerUrl",
        "auth.keycloakClientId",
        "auth.keycloakRedirectUri",
    ):
        auth_val = _extra_sets_value(common_config, auth_key)
        assert auth_val, (
            f"A-auth: helm_extra_sets missing required auth key {auth_key!r} "
            "(charts are fail-closed: helm install would fail on the cluster)"
        )

    # NFS 制品盘组合（A-nfs 前置）：配置缺失 = SKIP；服务端不可达 / 部署节点
    # 缺 nfs-utils / 真实 mount 失败 = 确定性早失败。静态 PV 由 chart 渲染
    # （artifact.source=nfs），本用例只做连通与挂载能力预检；PV 由 chart 交付。
    nfs_cfg = common_config.artifact_nfs
    if artifact_nfs and not nfs_cfg.server.strip():
        pytest.skip("artifact_nfs.server not configured in default.common (edit config.yaml)")
    if artifact_nfs:
        nfs_ok, nfs_detail = check_artifact_nfs_reachable(
            ssh_executor, nfs_cfg.server.strip(), ssh_config.wait_command_timeout
        )
        assert nfs_ok, (
            f"A-nfs: NFS server {nfs_cfg.server.strip()}:2049 unreachable from "
            f"the deploy node (probe: {nfs_detail!r}); static PV would never bind"
        )
        ensure_nfs_utils(ssh_executor, ssh_config.wait_command_timeout)
        check_artifact_nfs_real_mount(
            ssh_executor,
            nfs_cfg.server.strip(),
            nfs_cfg.path.strip(),
            ssh_config.wait_command_timeout,
        )

    clock.stop("prerequisites")

    # --resume：仅跳过已 PASS 且包指纹未变的组合（清理永远全做，失败组合全量重跑）
    if request.config.getoption("--resume", default=False) and _combo_passed_before(
        evidence_writer, combo, prereqs.packages
    ):
        pytest.skip(
            f"resume: combo {combo} already PASSED with package stamp "
            f"{_packages_stamp(prereqs.packages)!r}"
        )

    clock.start("clean")
    clean_evidence: CleanEvidence | None = None
    if common_config.clean_before_install:
        clean_evidence = clean_sdp(
            ssh_executor,
            namespace,
            ssh_config.wait_command_timeout,
            wait_timing.interval,
            ssh_config.wait_resources_timeout,
        )
        assert not clean_evidence.leftover_releases, (
            f"A0: releases still present after clean: {clean_evidence.leftover_releases}"
        )
        assert not clean_evidence.leftover_secrets, (
            f"A0: secrets still present after clean: {clean_evidence.leftover_secrets}"
        )
        assert not clean_evidence.leftover_pvcs, (
            f"A0: unprotected PVCs still present after clean: "
            f"{clean_evidence.leftover_pvcs}"
        )

        # Retain 静态 PV 的 Released 残留产生于 clean（helm uninstall 删 PVC）之后，
        # 复位必须放在 clean 后、helm install 前——放在前置检查段会在 Released
        # 出现之前跑空，PVC 依然绑不上。残留 claimRef 会把任意名为 hub-artifacts
        # 的新 PVC 吸到旧静态 PV 上（与 artifact.source 是否 nfs 无关），故所有
        # combo 统一复位。
        reset_released_static_pv(
            ssh_executor, nfs_cfg.pv_name.strip(), ssh_config.wait_command_timeout
        )
    clock.stop("clean")
    if incremental:
        # 覆盖秒级空跑计时为显式 skipped 标记（分段报表区分「跳过」与「完成」）
        clock.skip("clean")

    # P-9 并行化（PERFORMANCE-100X）：local 模式的 harbor 部署与 certs/gateway
    # 无依赖关系——后台线程部署 harbor，主线程继续 certs→gateway；stock 前
    # join（stock 的镜像推送依赖 harbor 就绪）。join 与断言见 harbor 原段落。
    harbor_thread: threading.Thread | None = None
    harbor_holder: dict[str, Any] | None = None
    if registry_mode == "local":
        harbor_thread, harbor_holder = _deploy_harbor_background(
            ssh_config,
            prereqs.runtime,
            common_config.registry_harbor,
            node_config.remote_work,
            external_registry_base,
            storage_class,
            wait_timing.interval,
        )
        clock.start("harbor")
        harbor_thread.start()

    clock.start("certs")
    cert_evidence: CertEvidence | None = None
    if incremental:
        cert_evidence = assert_certs_present(
            ssh_executor, namespace, ssh_config.wait_command_timeout
        )
    else:
        cert_evidence = create_certs(
            ssh_executor, namespace, ssh_config.wait_command_timeout
        )
    clock.stop("certs")

    # 平台入口网关（A-gateway 部署侧）：控制器探测/安装 + Gateway 幂等 apply +
    # envoy 数据面资源收敛 + 节点 hosts 固化。console-ingress-tls 依赖 certs 先行，
    # 三组件 HTTPRoute parentRef 到它，故必须先于组件 helm install。
    clock.start("gateway_setup")
    gateway_hostname = urlparse(common_config.web_base_url).hostname or ""
    if incremental:
        gateway_evidence = assert_gateway_present(
            ssh_executor, namespace, gateway_hostname, ssh_config.wait_command_timeout
        )
    else:
        gateway_evidence = ensure_platform_gateway(
            ssh_executor,
            namespace,
            gateway_hostname,
            ssh_config.wait_command_timeout,
            ssh_config.wait_resources_timeout,
            wait_timing.interval,
        )
    assert gateway_evidence["gateway_applied"], (
        "A-gateway: platform Gateway apply failed (see evidence.gateway.steps)"
    )
    assert gateway_evidence["address"], (
        "A-gateway: Gateway sdp-gateway has no status address (not PROGRAMMED); "
        "check envoy controller and envoy data-plane resources"
    )
    assert gateway_evidence["hosts_fixed"], (
        "A-gateway: node /etc/hosts entry write failed "
        f"for {gateway_hostname} -> {gateway_evidence['address']}"
    )
    clock.stop("gateway_setup")

    registry_base = "/".join(
        part
        for part in (
            registry_addr.strip().rstrip("/"),
            registry_project.strip().strip("/"),
        )
        if part
    )
    pg_image_ref = f"{registry_base}/postgres:{PG_IMAGE_TAG}"

    harbor_evidence: dict[str, Any] | None = None
    if registry_mode == "local":
        # P-9 并行化：harbor 线程在 certs/gateway 执行期间已并发推进，此处只
        # join 收结果；异常按串行语义重新抛出，断言与 evidence 形状不变。
        assert harbor_thread is not None and harbor_holder is not None
        harbor_thread.join()
        clock.stop("harbor")
        if harbor_holder["error"] is not None:
            raise harbor_holder["error"]
        harbor_evidence = harbor_holder["evidence"]
        assert harbor_evidence.get("pods_ready"), (
            "A-harbor: harbor pods not ready (see evidence.harbor.steps)"
        )
        assert harbor_evidence.get("node_logged_in"), (
            "A-harbor: node login to harbor failed"
        )
        node_ds = harbor_evidence.get("node_access_ds") or {}
        assert node_ds.get("ready"), (
            "A-harbor: node harbor registry access DaemonSet not ready "
            f"(status={node_ds.get('status')!r}, see evidence.harbor.node_access_ds)"
        )

        # 平台 ns 拉取凭据：PG manifest imagePullSecrets + default SA patch（env 真源 pg_phase 同构）
    clock.start("pull_secret")
    pull_secret = ensure_pull_secret(
        ssh_executor, namespace, registry_addr, ssh_config.wait_command_timeout
    )
    clock.stop("pull_secret")

    # rollout 动态命名空间拉取凭据：rollout controller 在 sdp-run 现建 canary/stable
    # Deployment，凭据经 runner env SDP_ROLLOUT_IMAGE_PULL_SECRET（chart
    # rollout.imagePullSecret）按 PodSpec 注入——动态 ns 无法依赖平台 ns 的 default
    # SA patch。凭据取平台 ns 已收敛的 PULL secret 原样复制（单一真源，不做节点侧
    # 二次发现——SWR 等远端仓的 docker config 登录项不保证在位）。
    clock.start("pull_secret_run_ns")
    ns_ensure = ssh_executor.execute(
        "kubectl create namespace sdp-run --dry-run=client -o yaml"
        " | kubectl apply -f -",
        timeout=ssh_config.wait_command_timeout,
    )
    assert ns_ensure.ok, f"sdp-run namespace ensure failed: {ns_ensure.stderr.strip()}"
    py_rewrite = (
        "import json,sys; d=json.load(sys.stdin); "
        f'd["metadata"]={{"name": "{PULL_SECRET_NAME}", "namespace": "sdp-run"}}; '
        "print(json.dumps(d))"
    )
    secret_copy = ssh_executor.execute(
        f"kubectl -n {shlex.quote(namespace)} get secret {PULL_SECRET_NAME} -o json"
        f" | python3 -c '{py_rewrite}' | kubectl apply -f -",
        timeout=ssh_config.wait_command_timeout,
    )
    assert secret_copy.ok, (
        f"sdp-run pull secret copy failed: "
        f"{secret_copy.stderr.strip() or secret_copy.stdout.strip()}"
    )
    clock.stop("pull_secret_run_ns")

    # 第三方镜像在位保证（pull 探针兼作存在性证明与节点缓存预热）。keycloak
    # 直接用 hub 包内已备货的 tar（不依赖 quay 可达）；PG 走节点 tar 兜底。
    clock.start("stock")
    # 第三方镜像备货恒执行：ensure_* 为 pull 探针幂等语义（在位秒回、缺失才
    # load/tag/push）——增量部署新包同样要备货（组件自身镜像由 commit 阶段
    # load/tag/push，不在此列），探针成本仅秒级
    stock_steps: list[SSHResult] = []
    pg_stock = {
        "kind": "load",
        "source": PG_IMAGE_TAR,
        "source_ref": f"postgres:{PG_IMAGE_TAG}",
    }
    stock_steps.extend(
        ensure_bundle_images(
            ssh_executor,
            prereqs.runtime,
            prereqs.packages["hub"].path,
            registry_base,
            ssh_config.wait_command_timeout,
        )
    )
    stock_steps.extend(
        ensure_registry_image(
            ssh_executor,
            prereqs.runtime,
            pg_image_ref,
            registry_base,
            pg_stock,
            ssh_config.wait_command_timeout,
        )
    )
    clock.stop("stock")

    clock.start("postgres")
    pg_evidence: DeployEvidence | None = None
    if db_mode == "local":
        if not incremental:
            pg_evidence = deploy_postgresql(
                ssh_executor,
                namespace,
                pg_image_ref,
                PULL_SECRET_NAME,
                storage_class,
                ssh_config.wait_command_timeout,
                ssh_config.wait_resources_timeout,
            )
        assert _pods_ready(
            ssh_executor, namespace, "app=postgres", ssh_config.wait_command_timeout
        ), "A-pg: postgres deployment is not ready"

        check_database_ready(
            ssh_executor,
            pg_image_ref,
            namespace,
            db.host,
            db.port,
            db.user,
            ssh_config.wait_command_timeout,
        )
    elif db_mode == "remote":
        # 外部库不落集群：就绪探针与 local 同语义（一次性 pg client pod，
        # pod 网络位置即真实消费方位置）；不可达按 SKIP 上报。
        check_database_ready(
            ssh_executor,
            pg_image_ref,
            namespace,
            db.host,
            db.port,
            db.user,
            ssh_config.wait_command_timeout,
        )
        if not incremental:
            # 外部 DB 跨 clean 持久：全量重装换盘后显式复位制品卷身份记录，
            # 否则 hub 启动自检比对新盘 .store-id 与旧记录不一致拒绝启动
            # （组件 helm install 在此之后，复位必须先落库）。增量跳过
            # clean 不换盘，记录保持一致，无需复位。
            reset_artifact_store_identity(
                ssh_executor,
                db,
                pg_image_ref,
                namespace,
                ssh_config.wait_command_timeout,
            )

    clock.stop("postgres")

    clock.start("platform_secret")
    # 平台 Secret 幂等确保（sdp-platform-secrets，2026-12-14）：生成→密文持久化→
    # 升级继承。必须先于组件 helm install（P-9 三组件并行，hub/runner 的
    # secretKeyRef 都指向本 Secret）。evidence 只记 key 清单与动作，不记值。
    backend_secret_env = _extra_sets_value(common_config, "auth.adminClientSecret")
    secret_values, secret_actions = ensure_platform_secret(
        ssh_executor,
        namespace,
        backend_secret_env,
        api_config.password,
        ssh_config.wait_command_timeout,
    )
    clock.stop("platform_secret")

    clock.start("package_verify")
    selected: dict[str, str] = {}
    plans: list[DeployPlan] = []
    monitoring_stack_install_needed = False  # 路径二标记：hub plan 判定集群无 operator，需在 components 前自装监控栈（循环外持有，防迭代重置）
    prometheus_stack_present = common_config.alerting_metrics_enabled  # 最终监控栈在位与否（既有 operator 或自装）：runner 分支据此开 metrics 抓取（循环外持有，防迭代重置）
    for component in COMPONENTS:
        pkg = prereqs.packages[component]
        selected[component] = pkg.path

        longname = f"software-distribution-platform-{component}"
        listing = verify_package(ssh_executor, pkg, longname, prereqs.version)
        assert listing.ok, f"A2: tar -tzf failed for {pkg.path}: {listing.stderr.strip()}"
        assert f"charts/{longname}/" in listing.stdout, f"A2: chart missing in {pkg.path}"
        assert (
            f"images/{longname}-" in listing.stdout
        ), f"A2: component image tar missing in {pkg.path}"

        plan = build_deploy_plan(pkg, registry_addr, registry_project, namespace)
        # 环境级附加 --set（如云上 storageClass 覆盖）：与固定两键同型追加
        for extra in common_config.helm_extra_sets.split():
            plan.helm_sets.extend(("--set", extra))
        if component == "hub":
            # 平台 Secret 引用（2026-12-14，生产通道）：三个明文-only 键改经
            # secretKeyRef 注入，值不进 values/PodSpec（升级继承同一 Secret，
            # credential-encryption-key 永不轮换）。realm Secret 首导字面量与
            # keycloak.adminPassword 仍需明文 effective 值（--import-realm 只读
            # JSON，无 ref 通道；2026-12-14 #9：realm 载体 CM→Secret）；口令
            # 真源=Secret（SDP_E2E_PASS 已配置时 ensure 已对齐回外部值），部署
            # 与 E2E 仍消费同一真源。alert-webhook-token 经 tokenRef 通道注入
            # （#6 收口：值不进 values/PodSpec，Alertmanager 侧由部署方同值接线）。
            plan.helm_sets.extend(
                (
                    "--set", f"credentialEncryptionKeyRef.name={PLATFORM_SECRET_NAME}",
                    "--set", f"auth.adminClientSecretRef.name={PLATFORM_SECRET_NAME}",
                    "--set", f"auth.adminClientSecret={secret_values['backend-client-secret']}",
                    "--set", f"keycloak.adminPassword={secret_values['admin-password']}",
                    "--set", f"alertIngest.tokenRef.name={PLATFORM_SECRET_NAME}",
                )
            )
        if component == "hub" and "runner" in prereqs.packages:
            # 版本矩阵 runner key = runner 实际镜像 tag（部署事实注入）：升级对账
            # 两端（op.Detail=PACKAGE_VERSION_RUNNER ← 本键 / agent_version=镜像
            # tag ← ldflags）必须同为 imageTag——chart 默认的裸 SemVer 与不可变
            # tag 是两个版本命名空间（docs install-upgrade-executor-design §2/§6
            # 缺口裁定，2026-12-10）。解析失败不阻塞部署（CM 落 chart 默认，
            # 真实升级用例按门控 SKIP）。
            runner_tag = resolve_runner_image_tag(
                ssh_executor, prereqs.packages["runner"], ssh_config.timeout
            )
            if runner_tag:
                plan.helm_sets.extend(
                    ("--set", f"packageVersions.runner={runner_tag}")
                )
        if component == "hub" and common_config.alerting_rules_enabled:
            # 平台告警规则下发按集群形态分两路（两个函数，共用 wire 参数组装）：
            # a) 已有 prometheus-operator（CCE 监控插件/既有栈）→ 只 wire 规则；
            # b) 集群无 prometheus → components 前自装 kube-prometheus-stack 全栈
            #    （monitoring_setup 阶段），标签改按其 release 约定注入。
            if detect_prometheus_operator(ssh_executor, ssh_config.timeout):
                wire_sdp_alerts_helm_sets(plan, common_config.alerting_rule_labels)
                prometheus_stack_present = True
            else:
                wire_sdp_alerts_helm_sets(
                    plan,
                    f"release={MONITORING_STACK_RELEASE}"
                    + (
                        f" {common_config.alerting_rule_labels}"
                        if common_config.alerting_rule_labels
                        else ""
                    ),
                )
                monitoring_stack_install_needed = True
                prometheus_stack_present = True  # 自装全栈含 operator，SM CRD 同样在位
        if db_mode == "remote":
            # 外部 DB：连接信息经 chart 的 postgres.*/keycloak.database.* 注入
            # （bitnami externalDatabase 同构语义；自建走 chart 默认的集群内地址）
            plan.helm_sets.extend(db_helm_sets(db))
        if registry_mode == "local":
            # harbor 组合：keycloak 镜像指向自建仓库（追加在 helm_extra_sets 之后，同键以后者为准）
            plan.helm_sets.extend(
                ("--set", f"keycloak.image.repository={registry_base}/keycloak")
            )
        if component == "runner":
            # 一次性 enroll token 注入（RUNNER-ENROLL-ONLY-2026-12-16）：hub 不再
            # 消费共享 gateway token；runner 首拨消费 enroll token 换发 per-target
            # 凭据。Secret key=enroll-token 由部署编排（commit_deployment 前置步骤
            # ensure_runner_enroll_secret）经 hub API 幂等写入（建 target →
            # join-bundle 取一次性 token → patch Secret），明文不进 values/PodSpec。
            plan.helm_sets.extend(
                ("--set", f"target.enrollTokenRef.name={PLATFORM_SECRET_NAME}")
            )
            # enroll 编排前置（commit_deployment 消费）：hub API 地址 + admin 口令
            # 真源 + target 名（chart values target.name 默认 local-dev，部署不覆盖）。
            plan.enroll_prep = {
                "api_base_url": api_config.api_base_url,
                "admin_password": secret_values["admin-password"],
                "target_name": "local-dev",
            }
            # rollout 控制器动态命名空间拉取凭据：私有 registry 时 canary/stable
            # PodSpec 注入必需（缺省空 = 公开 registry，见 chart values rollout 段）
            plan.helm_sets.extend(
                ("--set", f"rollout.imagePullSecret={PULL_SECRET_NAME}")
            )
            if common_config.runner_self_upgrade_enabled:
                # 自升级开关（chart runner.selfUpgrade.enabled，默认 off）：开启时
                # chart 注入 patch 自身 Deployment 的 RBAC + 升级 env 组，不再注入
                # SDP_UPGRADE_DISABLED——真实升级对账用例（api 层 Tier B）的部署前提
                plan.helm_sets.extend(("--set", "selfUpgrade.enabled=true"))
            # rollout 流量面 <workload>-sdp 的 targetPort：controller 生成的
            # canary/stable 容器不声明 ports，缺省推断取不到 → 兜底 8080；测试
            # 镜像（nginx-canary/example）监听 80，不显式覆盖则健康探测与流量
            # 采样全部拒连（2026-11-24 gate 即经 --rollout-target-port 传入）
            plan.helm_sets.extend(
                ("--set", "rollout.serviceTargetPort=80")
            )
            # runner /metrics 抓取（metrics svc + ServiceMonitor 随 chart 渲染）：
            # 前提=集群最终存在 prometheus-operator（hub 分支探测或自装），与
            # alerting_rules_enabled 的 CRD 前提同源，故不再独立配置键
            if prometheus_stack_present:
                plan.helm_sets.extend(
                    ("--set", "metrics.enabled=true")
                )
        if artifact_nfs and component == "hub":
            # NFS 制品盘组合：静态 PV/PVC 由 chart 渲染——artifact.source=nfs
            # （server/path/pvName 对齐 config.artifact_nfs，volumeName 绑定断言
            # 锚定同名 PV；storage 控制申请量展示面）。同键覆盖环境级
            # helm_extra_sets（追加在后，后者生效）
            plan.helm_sets.extend(
                (
                    "--set", "artifact.source=nfs",
                    "--set", f"artifact.nfs.server={nfs_cfg.server.strip()}",
                    "--set", f"artifact.nfs.path={nfs_cfg.path.strip()}",
                    "--set", f"artifact.nfs.storage={nfs_cfg.storage}",
                    "--set", f"artifact.nfs.pvName={nfs_cfg.pv_name}",
                    "--set", "artifact.pvcEnabled=true",
                )
            )
        plans.append(plan)
    clock.stop("package_verify")

    monitoring_evidence: dict[str, Any] | None = None
    if monitoring_stack_install_needed:
        # 路径二：集群无 prometheus-operator——先自装 kube-prometheus-stack
        # （CRD + 评估 + Alertmanager），否则 hub chart 渲染 PrometheusRule 时
        # helm 直接失败（CRD 缺失）。必须在 components 之前完成。
        clock.start("monitoring_setup")
        monitoring_evidence = ensure_cluster_monitoring_stack(
            ssh_executor,
            ssh_config.wait_resources_timeout,
            common_config.monitoring_stack_chart_version,
        )
        clock.stop("monitoring_setup")

    alert_delivery_evidence: dict[str, Any] | None = None
    delivery_url = common_config.alerting_delivery_webhook_url.strip()
    if prometheus_stack_present and delivery_url:
        # 投递目标接线（AlertmanagerConfig CR，环境级配置不进 chart）：监控栈
        # 在位（路径 a 既有 operator 或路径 b 自装）才 apply，operator 异步把
        # CR 渲染进 Alertmanager 配置 secret；URL 空 = 保持收发层用例门控的
        # 现状（null receiver），不触碰集群监控栈。
        clock.start("alert_delivery")
        alert_delivery_evidence = wire_sdp_alert_delivery(
            ssh_executor, namespace, delivery_url, ssh_config.wait_command_timeout
        )
        clock.stop("alert_delivery")

    clock.start("components_commit")
    # P-9 并行化：三个组件 release 互不依赖（各自 helm install），并发提交；
    # 证据按组件归位，失败原样透出（A3 断言语义不变）。SSHExecutor 经
    # paramiko 多通道并发执行，与 P-9 harbor 后台线程同源先例。
    commit_evidence: dict[str, DeployEvidence] = {}
    with ThreadPoolExecutor(max_workers=len(plans)) as pool:
        futures = {
            plan.component: pool.submit(
                commit_deployment,
                ssh_executor,
                plan,
                prereqs.runtime,
                ssh_config.wait_command_timeout,
            )
            for plan in plans
        }
        for component, future in futures.items():
            commit_evidence[component] = future.result()
    steps = [step for result in commit_evidence.values() for step in result.steps]
    assert all(step.ok for step in steps), "A3: at least one deploy command failed"
    clock.stop("components_commit")

    clock.start("converge")

    state = wait_converged(
        ssh_executor,
        namespace,
        list(COMPONENTS),
        ssh_config.wait_resources_timeout,
        wait_timing.interval,
    )

    clock.stop("converge")

    clock.start("post_verify")
    for component in COMPONENTS:
        assert component in state.releases, f"A4: helm release {component} not found"
        expected_ref = commit_evidence[component].image_ref
        assert state.image_refs.get(component, "") == expected_ref, (
            f"A5: {component} running image is not the package-declared ref "
            f"(expected {expected_ref!r}, got {state.image_refs.get(component)!r})"
        )
        assert state.ready.get(component) is True, f"A6: {component} pods are not ready"

    # NFS 制品盘绑定断言（A-nfs）：制品 PVC 必须绑定到静态 PV 且带 RWX
    # （挂载失败会让 hub 副本起不来，A6 已兜底；此处锚定"绑的是 NFS 那块盘"）
    artifacts_pvc: dict[str, Any] | None = None
    if artifact_nfs:
        artifacts_pvc = get_artifacts_pvc(
            ssh_executor, namespace, ssh_config.wait_command_timeout
        )
        assert artifacts_pvc["bound"], (
            f"A-nfs: artifacts PVC is not Bound (detail={artifacts_pvc['detail']!r}); "
            f"static PV {nfs_cfg.pv_name!r} missing or not Available"
        )
        assert artifacts_pvc["volume_name"] == nfs_cfg.pv_name, (
            "A-nfs: artifacts PVC bound to unexpected volume "
            f"{artifacts_pvc['volume_name']!r} (expected static PV {nfs_cfg.pv_name!r})"
        )
        assert "ReadWriteMany" in artifacts_pvc["access_modes"], (
            f"A-nfs: artifacts PVC accessModes lack ReadWriteMany: "
            f"{artifacts_pvc['access_modes']}"
        )

    # 平台入口网关探针（A-gateway）：HTTPRoute 在位 + 入口域名可达
    # （api_base_url 取自配置 api 段，留空则只查 HTTPRoute 在位）
    gateway = probe_ingress_gateway(
        ssh_executor,
        namespace,
        api_config.api_base_url,
        ssh_config.wait_command_timeout,
    )
    assert gateway["routes_ok"], (
        f"A-gateway: hub/console HTTPRoute not found in {namespace}: "
        f"{gateway['routes']}"
    )
    if api_config.api_base_url:
        assert gateway["entry_ok"], (
            "A-gateway: entry probe via "
            f"{api_config.api_base_url}/users returned "
            f"{gateway['entry_http_code']!r} (gateway data plane or hub unhealthy)"
        )

    # realm admin 密码对齐（A-realm-pw）：见 align_realm_admin_password docstring。
    # 口令真源 = sdp-platform-secrets 的 admin-password（2026-12-14：纳入随机生成；
    # SDP_E2E_PASS 已配置时 ensure 已把该 key 对齐回外部值）。对齐动作恒执行
    # （ensure 恒产出非空口令，不再有「本地开发形态无真源」分支）。
    realm_pw = align_realm_admin_password(
        ssh_executor,
        api_config.api_base_url,
        secret_values["admin-password"],
        ssh_config.wait_command_timeout,
    )
    assert "verify-login: 200" in realm_pw.stdout, (
        f"A-realm-pw: realm admin password alignment failed "
        f"(stdout={realm_pw.stdout.strip()!r}, "
        f"stderr={realm_pw.stderr.strip()[:200]!r})"
    )

    # sdp-backend client secret 对齐（A-realm-secret）：见
    # align_sdp_backend_client_secret docstring。真源 = sdp-platform-secrets 的
    # backend-client-secret（.env 的 SDP_BACKEND_CLIENT_SECRET 已配置时 ensure 已
    # 对齐回外部值 =「改 .env 即轮换」语义保留；空 = 生成一次终身持有）。
    # --import-realm 对已存在 realm skip，KC 库内值被幂等收敛回真源（漂移即 hub SA 401）。
    realm_sec = align_sdp_backend_client_secret(
        ssh_executor,
        api_config.api_base_url,
        secret_values["admin-password"],
        secret_values["backend-client-secret"],
        ssh_config.wait_command_timeout,
    )
    assert "verify: ok" in realm_sec.stdout, (
        f"A-realm-secret: sdp-backend client secret alignment failed "
        f"(stdout={realm_sec.stdout.strip()!r}, "
        f"stderr={realm_sec.stderr.strip()[:200]!r})"
    )

    # runner 注册链路端到端验证（A-runner-online，RUNNER-ENROLL-ONLY-2026-12-16
    # ③段）：console 同款 API 全链路——① join-bundle 取凭证/注册地址
    # （ensure_runner_enroll_secret，helm 前置）→ ② runner helm 部署消费
    # （commit_deployment）→ ③ GET /targets 查状态。期望值来源 = hub models
    # TargetStatusOnline（status=="online"）+ runner 心跳 15s（client.go:327）；
    # 轮询窗 120s = e2e-verify.sh:55 心跳新鲜窗口先例（D-1 默认，真集群首跑采证）。
    # 认证类失败（HUB-LOGIN-FAIL）不会自愈 → fail-fast 不耗轮询窗。
    runner_status, hb_age = "PROBE-FAIL", -1
    probe_deadline = time.monotonic() + 120.0
    while True:
        runner_status, hb_age = probe_runner_online(
            ssh_executor,
            api_config.api_base_url,
            secret_values["admin-password"],
            plan.enroll_prep["target_name"],
            ssh_config.wait_command_timeout,
        )
        runner_online = runner_status == "status=online" and 0 <= hb_age <= 120
        if runner_online or runner_status in ("HUB-LOGIN-FAIL", "PROBE-FAIL"):
            break
        if time.monotonic() >= probe_deadline:
            break
        time.sleep(15.0)
    assert runner_online, (
        f"A-runner-online: runner not online via console API "
        f"(target={plan.enroll_prep['target_name']!r} probe={runner_status!r} "
        f"heartbeat_age={hb_age}s; chain: join-bundle(secret patch) -> runner "
        f"dial -> WS heartbeat -> GET /targets; runner pod readiness is "
        f"asserted separately by A6)"
    )

    clock.stop("post_verify")

    evidence_writer.write_json(
        f"deploy-sdp-{combo}.json",  # 组合维度进文件名，四次运行互不覆盖
        mask_secrets(
            {
            "combo": combo,
            "db_mode": db_mode,
            "registry_mode": registry_mode,
            "version": prereqs.version,
            "arch": prereqs.arch,
            "runtime": prereqs.runtime,
            "namespace": namespace,
            "registry": {"addr": registry_addr, "project": registry_project},
            "incremental": incremental,
            "pull_secret": pull_secret,
            "selected_packages": selected,
            "clean": asdict(clean_evidence) if clean_evidence is not None else None,
            "certs": asdict(cert_evidence) if cert_evidence is not None else None,
            "harbor": harbor_evidence,
            "postgres": asdict(pg_evidence) if pg_evidence is not None else None,
            "platform_gateway": gateway_evidence,
            # 平台 Secret（sdp-platform-secrets）：只记 key 清单与动作
            # （kept/generated/filled/synced-from-env），值永不落 evidence。
            "platform_secret": {
                "name": PLATFORM_SECRET_NAME,
                "actions": secret_actions,
            },
            "monitoring": monitoring_evidence,
            "alert_delivery": alert_delivery_evidence,
            "stock": [asdict(step) for step in stock_steps],
            "gateway": gateway,
            "artifact_nfs": (
                {
                    "server": nfs_cfg.server.strip(),
                    "path": nfs_cfg.path.strip(),
                    "pv": nfs_cfg.pv_name,
                    "pvc": artifacts_pvc,
                }
                if artifact_nfs
                else None
            ),
            "steps": [asdict(step) for step in steps],
            "converge": asdict(state),
            "phases": clock.summary(),
            },
            # 口令落盘脱敏：db.password + 平台 Secret 的 admin-password /
            # backend-client-secret（helm --set 命令串含明文，掩码保留其余结构）
            secrets=(
                db.password,
                secret_values["admin-password"],
                secret_values["backend-client-secret"],
            ),
        ),
    )
    # 收敛断言全过后记 journal，--resume 据此跳过该组合（包指纹变了记录即失效）
    _record_combo_passed(evidence_writer, combo, prereqs.packages)


# ---------------------------------------------------------------------------

# 2×2 组合矩阵的四个具名用例 + 存储对接场景（artifact-nfs 后缀两个变体，
# database_local_registry_local_artifact_nfs=环境部署默认组合）；-k 按函数名
# 过滤，函数名即 combo token（database-local_registry-remote 等）。


def test_deploy_sdp_database_local_registry_remote(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """自建 PG × 外部仓库：集群内 PG（chart 默认 value）+ SWR 拉镜像。"""
    _run_deploy_combo(
        request, "local", "remote", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
    )


def test_deploy_sdp_database_local_registry_local(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """自建 PG × 自建 harbor：集群内 PG + 集群内 harbor 全自建形态。"""
    _run_deploy_combo(
        request, "local", "local", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
    )


def test_deploy_sdp_database_remote_registry_remote(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """外部 PG × 外部仓库：db_external 连接信息 + SWR 拉镜像。"""
    _run_deploy_combo(
        request, "remote", "remote", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
    )


def test_deploy_sdp_database_remote_registry_local(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """外部 PG × 自建 harbor：db_external 连接信息 + 集群内 harbor。"""
    _run_deploy_combo(
        request, "remote", "local", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
    )


def test_deploy_sdp_database_local_registry_remote_artifact_nfs(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """自建 PG × 外部仓库 × NFS 制品盘：外部 NFS 静态 PV 承接 hub RWX 制品 PVC
    （存储对接场景，设计=object-storage-switch.md §6 形态 A）。"""
    _run_deploy_combo(
        request, "local", "remote", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
        artifact_nfs=True,
    )


def test_deploy_sdp_database_local_registry_local_artifact_nfs(
    request: pytest.FixtureRequest,
    ssh_executor: SSHExecutor,
    ssh_config: Any,

    node_config: Any,    common_config: Any,
    api_config: Any,
    version_registry: VersionRegistry,
    wait_timing: Any,
    evidence_writer: Any,
) -> None:
    """自建 PG × 自建 harbor × NFS 制品盘：全自建形态（环境部署默认组合）——
    集群内 PG + 集群内 harbor + 外部 NFS 静态 PV 承接 hub RWX 制品 PVC
    （存储对接场景，设计=object-storage-switch.md §6 形态 A）。"""
    _run_deploy_combo(
        request, "local", "local", ssh_executor, ssh_config, node_config, common_config,
        api_config, version_registry, wait_timing, evidence_writer,
        artifact_nfs=True,
    )
