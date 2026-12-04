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

    ``chart_path``/``ca_cert_dir`` are node-side paths (env repo assets uploaded
    beforehand); the admin password is never configured here — the bitnami chart
    generates it randomly and it is retrieved from the harbor-core secret.
    """

    addr: str = "harbor.sdpworkflow.com"
    project: str = "sdp"
    # harbor 网关数据面 envoy 镜像引用；空 = 代码默认 quay ref。quay 不可达环境
    # 经镜像源备货后指向备货 ref（guard 核验与 gateway 渲染共用此值）。
    envoy_image: str = ""
    chart_path: str = "/root/sdp/harbor-27.0.3.tgz"  # env 仓 harbor/harbor-27.0.3.tgz 上传到节点
    ca_cert_dir: str = "/root/sdp/certs"  # 证书产物目录（scripts/cert-build 生成或手工备货；含 harbor.crt/key 与共享 CA）
    bootstrap_image_registry: str = ""  # harbor chart 镜像的 bootstrap 仓库；空 = registry_addr/project
    bootstrap_image_project: str = ""  # bootstrap 镜像项目；空 = bootstrap_image_registry 单段仓库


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
    clean_before_install: bool = True  # 部署前清理旧部署面（release+secret+PVC 全清不保留数据；postgres/Gateway 等周边服务不动）
    create_cert_secrets: bool = True  # 部署前从 /root/sdp/certs 证书文件幂等重建 5 个 TLS/CA secret（文件为真源，覆盖已存在）
    db_host: str = ""  # 自建 PG 的数据库地址（db_mode=local 时的探针目标；留空跳过就绪检查）
    db_port: int = 5432
    db_user: str = "postgresql"
    db_mode: str = "local"  # local=部署集群内 PG | remote=对接外部库（连接信息走 db_external）
    registry_mode: str = "remote"  # remote=外部 OCI 仓库（registry_addr/project）| local=部署集群内 harbor
    active_combos: list[str] = [
        "database-local_registry-remote"
    ]  # 当次真跑的部署组合；parametrize 全矩阵生成 4 id，未列出的 SKIP（k8s e2e focus 语义）
    db_external: DbConfig = DbConfig()  # db_mode=remote 时的连接信息（经 helm --set 注入 hub/keycloak）
    gateway_class: str = "envoy-gateway"  # 平台入口 Gateway 的 GatewayClass（CCE 插件自建同名 class）
    gateway_install: bool = True  # GatewayClass 缺失时自动 helm 安装 envoy-gateway 控制器；false=缺失即 SKIP（CCE 插件须预装）
    gateway_helm_version: str = "v1.6.1"  # envoy-gateway 控制器版本（与本地 kind 集群基线一致；chart 资产真源=pytest/scripts/gateway）
    gateway_elb_id_file: str = ""  # 安装分支绑 ELB 用：节点上 ELB 实例 ID 文件路径（/root/elb-id.txt）；空=环境自行管理 ELB
    registry_harbor: RegistryHarborConfig = RegistryHarborConfig()  # registry_mode=local 时的仓库与部署输入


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
    evidence_dir: str = "evidence"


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
    password: str = ""
    key_filename: str = ""  # 私钥路径；纯公钥免密的主机填 ~/.ssh/id_ed25519 等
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
