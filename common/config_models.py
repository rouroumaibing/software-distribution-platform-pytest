"""Typed configuration sections shared by all three test layers."""

from __future__ import annotations

from pydantic import BaseModel


class CommonConfig(BaseModel):
    """Hub API and browser connection settings."""

    api_base_url: str
    web_base_url: str
    timeout: float = 60.0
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
    skip_cleanup_on_failure: bool = False
    log_verbosity: int = 0
    wait_timeout: float = 30.0
    wait_interval: float = 1.0
    token_refresh_buffer_seconds: int = 500
    default_image: str = ""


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


class NodeConfig(BaseModel):
    """Remote node work directory for the ssh-layer test cases.

    kubectl/buildkit/hosts 等固定默认路径不进配置，代码直接用；容器运行时
    （docker/nerdctl）由 detect_runtime 按 SSH 探测结果决定，不可配置。
    需要上传到节点的文件统一放 remote_work 目录下。
    """

    remote_work: str
    gate_evidence_glob: str = "gate-evidence/*/summary.txt"
