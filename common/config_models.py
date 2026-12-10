"""Typed configuration sections shared by all three test layers.

Each class binds one top-level section under ``default`` via ConfigRegistry;
field placement mirrors config.yaml so a field's section is visible from its model.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, RootModel


class DbConfig(BaseModel):
    """Database connection info; ``password``/``sslmode`` feed the chart's postgres.* values."""

    host: str = ""
    port: int = 5432
    user: str = "sdp"
    password: str = ""  # ${VAR:-} 引 .env；经 helm --set 注入（与 env 部署真源 postgres.pwd 同型）
    dbname: str = "sdp"
    sslmode: str = "disable"


class RegistryHarborConfig(BaseModel):
    """Self-hosted harbor inputs (``registry_mode=local``).

    chart 路径用例在节点 remote_work 目录 find 查找；证书目录为代码常量
    CERT_DIR；bootstrap/envoy 镜像引用均由代码派生/常量定版。the admin
    password is never configured here — the bitnami chart generates it
    randomly and it is retrieved from the harbor-core secret.
    """

    addr: str = "harbor.sdpworkflow.com"
    project: str = "sdp"


class ArtifactNfsConfig(BaseModel):
    """外部 NFS 制品盘（``default.common.artifact_nfs``，形态 A：已有 NFS → 预置静态卷）。

    server 为空 = artifact-nfs 组合 SKIP。静态 PV/PVC 由 hub chart 渲染
    （``artifact.source=nfs``），本配置经 helm --set 注入 server/path/storage
    与 pvName（chart 里 PV 名默认 ``<component>-artifacts-nfs``，组合用
    ``pv_name`` 覆盖并锚定 PVC volumeName 断言）。部署前预检：2049 可达 +
    部署节点 nfs-utils + 真实 mount（PV 同款 mountOptions）。NFS 服务端即
    basic-services 安装器导出的测试机（建议同 ``basic_services.node_ip``）。
    """

    server: str = ""  # NFS 服务端地址（VPC 私网 IP；空 = 组合 SKIP）
    path: str = "/data/nfs/sdp-artifacts"  # 导出路径（导出根 data_path 下预建子目录）
    storage: str = "30Gi"  # PV 声明容量（NFS 不强制，仅 PVC 展示面）
    pv_name: str = "sdp-artifacts-nfs"  # chart 静态 PV 名（组合断言 PVC volumeName 锚定它）


class CommonConfig(BaseModel):
    """Cross-layer settings (``default.common``): timeouts, logging, images, registry."""

    web_base_url: str
    arch_mode: str = "x86"  # x86 / arm / multi-arch
    client_timeout: float = 60.0  # Hub HTTP + PG kubectl single-operation timeout
    skip_cleanup_on_failure: bool = False
    log_verbosity: int = 0
    wait_timeout: float = 30.0
    wait_interval: float = 1.0
    token_refresh_buffer_seconds: int = 500
    registry_addr: str = ""
    registry_project: str = ""
    default_image: str = ""
    helm_extra_sets: str = ""  # 附加 helm --set（空格分隔 k=v），如环境级 storageClass 覆盖
    alerting_rules_enabled: bool = False  # 集群已装 prometheus-operator（monitoring.coreos.com CRD 在位）时置 true：hub 部署追加 --set alerting.rules.enabled=true，平台告警规则（PrometheusRule sdp-alerts）随 chart 下发；对齐 chart 默认，CRD 缺失的集群不开此键
    alerting_rule_labels: str = ""  # PrometheusRule 附加 label（空格分隔 k=v，同 helm_extra_sets 型）：消费方 operator 的 ruleSelector 按标签捡规则（如 CCE 轻量插件要求 role=operator-prometheus），注入 chart alerting.rules.labels 通道
    alerting_metrics_enabled: bool = False  # hub/runner /metrics 抓取（ServiceMonitor）随 chart 下发；前提与 alerting_rules_enabled 相同（prometheus-operator CRD 在位，SM 与 PrometheusRule 同属 monitoring.coreos.com/v1）
    monitoring_stack_chart_version: str = ""  # 集群无 prometheus 时自装 kube-prometheus-stack 的 chart 版本钉扎（空=仓库 latest；可复现部署建议显式钉版本）
    alerting_delivery_webhook_url: str = ""  # 告警投递目标（AlertmanagerConfig CR 通道）：空=只测告警收发层（现状默认）；填 URL（IM 机器人/webhook 网关）则部署阶段 apply AlertmanagerConfig CR 把平台告警路由到该目标，真实投递由目标系统收到为准。生产环境同语义配置由 console 前端录入落 hub 数据库（链路见 docs 仓 shared/alerting-rules-design.md）
    clean_before_install: bool = True  # 部署前清理旧部署面（release+secret+PVC 全清不保留数据；postgres/Gateway 等周边服务不动）；false=增量部署（跳过 clean，certs/gateway/PG 改在位断言；stock 恒执行幂等备货，前提=同环境全量成功跑过一次）
    db_mode: str = "local"  # local=部署集群内 PG（chart 默认 value 对接，探针地址代码派生）| remote=对接外部库（连接信息走 db_external）
    registry_mode: str = "remote"  # remote=外部 OCI 仓库（registry_addr/project）| local=部署集群内 harbor
    runner_self_upgrade_enabled: bool = False  # runner 自升级开关（chart runner.selfUpgrade.enabled）：true 时 runner 部署追加 --set selfUpgrade.enabled=true（patch 自身 Deployment 的 RBAC 与升级 env 随 chart 注入，SDP_UPGRADE_DISABLED 不再注入）；真实升级对账前提见 install-upgrade-executor-design §6
    db_external: DbConfig = DbConfig()  # db_mode=remote 时的连接信息（经 helm --set 注入 hub/keycloak）
    registry_harbor: RegistryHarborConfig = RegistryHarborConfig()  # registry_mode=local 时的仓库与部署输入
    artifact_nfs: ArtifactNfsConfig = ArtifactNfsConfig()  # artifact-nfs 组合：外部 NFS → 静态 PV → RWX 制品 PVC


class ApiConfig(BaseModel):
    """Hub API and browser connection settings (``default.api``)."""

    api_base_url: str
    verify_tls: bool = False
    user: str = "admin"
    password: str = ""
    viewer_user: str = ""
    viewer_password: str = ""
    normal_username: str = ""
    normal_password: str = ""
    namespace: str = "sdp-workflow"
    pg_pod: str = ""
    evidence_dir: str = "tmp/evidence"


class SshConfig(BaseModel):
    """SSH access to the jump host / cluster node.

    Connection target resolution: public_host wins when set (public_port only
    applies to the public link); otherwise private_host with the default port
    22. At least one address must be configured.
    """

    public_host: str = ""
    public_port: int = 22
    private_host: str = ""
    username: str = "root"
    password: str = ""  # 密码认证填（${VAR:-} 引 .env）；纯公钥免密留空，走 SSH 默认发现（agent / ~/.ssh/id_*）
    timeout: float = 10.0
    wait_command_timeout: float = 60.0
    wait_resources_timeout: float = 120.0

    @property
    def target(self) -> tuple[str, int]:
        """Resolved (host, port); raises when no address is configured."""
        if self.public_host:
            return self.public_host, self.public_port
        if self.private_host:
            return self.private_host, 22
        raise ValueError("ssh config requires public_host or private_host")

    @property
    def has_both_paths(self) -> bool:
        """True when public and private addresses are both configured."""
        return bool(self.public_host and self.private_host)


class YumServiceConfig(BaseModel):
    """安装器 yum 段（env 仓 linux-basic-services/config.yaml 原版字段）。"""

    enable: bool = True
    iso_path: str = ""  # 发行版 ISO 的节点路径（yum 用例前置探测，空则 SKIP）
    repo_dir: str = "/var/www/html/yum-repo"  # yum 对外仓库持久目录（httpd Alias /repo/）


class NfsServiceConfig(BaseModel):
    """安装器 nfs 段（原版字段）。"""

    enable: bool = True
    data_path: str = "/data/nfs"  # nfs 导出目录


class NtpServiceConfig(BaseModel):
    """安装器 ntp 段（原版字段；本地时钟授时 stratum 10）。"""

    enable: bool = True


class DnsServiceConfig(BaseModel):
    """安装器 dns 段（原版字段；dnsmasq 通配托管 domain 子域）。"""

    enable: bool = True
    domain: str = ""  # 托管域名（空则 SKIP）；必须为平台入口域名（web_base_url host）的后缀
    map_ip: str = ""  # 域名解析目标（空则 SKIP）；必须为节点存活 IPv4（实测现实断言）


class BasicServicesConfig(BaseModel):
    """linux 基础服务测试配置（default.basic_services，独立顶层段）。

    连接只需一个目标机 IP：经 default.ssh 跳板机隧道连到 ``node_ip`` 执行
    安装（SSHExecutor jump-host 模式），凭据沿用跳板机配置。服务参数即
    安装器 config.yaml 的原版字段，安装器 config 由用例运行时从本段渲染，
    仓库不存第二份。空值/未启用 = 相关用例 SKIP 并提示（不发明默认占位值）。
    """

    node_ip: str = ""  # 目标测试机 IP（跳板机可达；空 = 全部用例 SKIP）
    yum: YumServiceConfig = Field(default_factory=YumServiceConfig)
    nfs: NfsServiceConfig = Field(default_factory=NfsServiceConfig)
    ntp: NtpServiceConfig = Field(default_factory=NtpServiceConfig)
    dns: DnsServiceConfig = Field(default_factory=DnsServiceConfig)


class NodeConfig(BaseModel):
    """Remote node work directory for the ssh-layer test cases.

    kubectl/buildkit/hosts 等固定默认路径不进配置，代码直接用；容器运行时
    （docker/nerdctl）由 detect_runtime 按 SSH 探测结果决定，不可配置。
    需要上传到节点的文件统一放 remote_work 目录下。
    """

    remote_work: str
    gate_evidence_glob: str = "gate-evidence/*/summary.txt"


class PackagePaths(BaseModel):
    """Per-architecture remote globs for one package variant."""

    amd: str
    arm: str


class ComponentPackages(BaseModel):
    """One component's package candidates in ``version_registry``.

    ``packages`` maps a variant name (``main``) to per-arch remote globs.
    """

    type: str
    version: str
    packages: dict[str, PackagePaths]


class VersionRegistry(RootModel[dict[str, dict[str, ComponentPackages]]]):
    """Top-level ``version_registry``: version identity -> component -> entry."""


class NodeEntry(BaseModel):
    """One machine in ``node_pool.yaml``, available to test cases."""

    ip: str = ""
    type: str = ""
    os: str = ""
    arch: str = ""
    vip: str = ""
    status: str = "free"


class EnvironmentEntry(BaseModel):
    """One release environment's sparse overrides; only explicit fields win."""

    ssh: dict[str, object] = Field(default_factory=dict)


class NodePoolConfig(BaseModel):
    """Top-level ``node_pool.yaml``: machine pool plus release environments."""

    nodes: list[NodeEntry] = Field(default_factory=list)
    environments: dict[str, EnvironmentEntry] = Field(default_factory=dict)
