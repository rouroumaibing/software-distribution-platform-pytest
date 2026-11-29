"""Global fixtures for the SDP acceptance suites."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from testkit import ConfigRegistry
from testkit.logging_setup import get_effective_level, setup_logging
from testkit.ssh.executor import SSHExecutor
from testkit.utils.wait import WaitHelper

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.clients import ApiCapture, HubClient, PgClient
from common.config_models import CommonConfig, NodeConfig, SshConfig
from common.evidence import EvidenceWriter
from common.seed_fixtures import seed_fixtures

_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_REGISTRIES: dict[str, ConfigRegistry] = {}


CONFIG_PATH = PROJECT_ROOT / "config.yaml"


def _assert_env_exists(env: str) -> None:
    """env 名必须在 config.yaml 顶层 envs 里登记过，防止拼错静默回落 default。"""
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    envs = document.get("envs") or {}
    if not isinstance(envs, dict) or env not in envs:
        available = ", ".join(sorted(envs)) or "(none)"
        raise RuntimeError(
            f"env '{env}' not registered in {CONFIG_PATH} top-level 'envs' section "
            f"(available: {available})"
        )


def _read_api_toggles() -> dict[str, Any]:
    """config.yaml 尚不存在（如 CI 收集阶段）时返回空 dict，全部走默认值。"""
    if not CONFIG_PATH.exists():
        return {}
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return document.get("default", {}).get("api", {}) or {}


def _log_level(verbosity: int) -> int:
    """0=WARNING；1-5 走 testkit 分级（2=API 摘要 4=完整响应 5=链路追踪）。"""
    if verbosity <= 0:
        return logging.WARNING
    return get_effective_level(verbosity)


def pytest_configure(config: pytest.Config) -> None:
    toggles = _read_api_toggles()
    if toggles.get("skip_cleanup_on_failure"):
        config.option.testkit_skip_cleanup_on_failure = True
    setup_logging(level=_log_level(int(toggles.get("log_verbosity", 0))))


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("sdp", "SDP acceptance test options")
    group.addoption(
        "--allow-mutate",
        action="store_true",
        default=False,
        help="Enable tests marked destructive (real deploy, cleanup, certificate rotation).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--allow-mutate", default=False):
        return
    skip = pytest.mark.skip(reason="destructive tests require --allow-mutate")
    for item in items:
        if item.get_closest_marker("destructive"):
            item.add_marker(skip)


def _registry(request: pytest.FixtureRequest) -> ConfigRegistry:
    env = request.config.getoption("--testkit-env", default=None) or os.environ.get(
        "TESTKIT_ENV"
    )
    key = env or "default"
    if key not in _REGISTRIES:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(
                "config.yaml not found at project root: it is a tracked repo file; "
                "restore it with 'git checkout -- config.yaml'"
            )
        if env:
            _assert_env_exists(env)
        # env 名非 default 时，testkit 用顶层 envs.<name> 深合并覆盖 default
        # （多环境只登记跳板机字段，api/node 段沿用 default）。
        registry = ConfigRegistry(CONFIG_PATH, env=key)
        registry.register(["api"], CommonConfig, fixture_name="sdp_config")
        registry.register(["ssh"], SshConfig, fixture_name="ssh_config")
        registry.register(["node"], NodeConfig, fixture_name="node_config")
        _REGISTRIES[key] = registry
    return _REGISTRIES[key]


@pytest.fixture(scope="session")
def sdp_config(request: pytest.FixtureRequest) -> CommonConfig:
    return _registry(request).get("sdp_config")


@pytest.fixture(scope="session")
def ssh_config(request: pytest.FixtureRequest) -> SshConfig:
    return _registry(request).get("ssh_config")


@pytest.fixture(scope="session")
def node_config(request: pytest.FixtureRequest) -> NodeConfig:
    return _registry(request).get("node_config")


@pytest.fixture(scope="session")
def node_runtime(ssh_executor: SSHExecutor, ssh_config: SshConfig) -> str:
    """远端节点容器运行时（docker/nerdctl），按节点实际安装情况探测。

    探测结果缓存于会话级 fixture，同一连接只探测一次；节点两者皆无时报错。
    """
    from common.clients import detect_runtime

    return detect_runtime(ssh_executor, timeout=ssh_config.timeout)


def _ssh_session(config: SshConfig, unconfigured_reason: str) -> Iterator[SSHExecutor]:
    """按给定 SshConfig 建立会话级 SSH 连接（公网优先）；未配置/不可达明确 SKIP。"""
    try:
        host, port = config.target
    except ValueError:
        pytest.skip(unconfigured_reason)

    saved_proxy: dict[str, str] = {}
    for name in _PROXY_ENV:
        if name in os.environ:
            saved_proxy[name] = os.environ.pop(name)

    executor = SSHExecutor(
        host=host,
        port=port,
        username=config.username or None,
        password=config.password or None,
        timeout=config.timeout,
    )

    def _connect_and_verify() -> bool:
        executor.connect()
        return executor.verify()

    try:
        try:
            WaitHelper(
                timeout=max(config.timeout, 10.0), interval=1.0
            ).until_true(_connect_and_verify)
        except Exception as exc:  # noqa: BLE001 - 连接不可达属于环境前置缺失
            pytest.skip(f"SSH host unreachable or verify failed: {host} ({exc})")
        yield executor
    finally:
        executor.close()
        os.environ.update(saved_proxy)


def _default_ssh_config() -> SshConfig:
    """default 段的 ssh 配置（不受 --testkit-env overlay 影响）。

    用独立缓存键：与 _registry 的 "default" 键隔离，避免只注册了 ssh 段的
    registry 被无环境切换的完整注册表复用。
    """
    key = "__deploy_default__"
    if key not in _REGISTRIES:
        registry = ConfigRegistry(CONFIG_PATH, env="default")
        registry.register(["ssh"], SshConfig, fixture_name="ssh_config")
        _REGISTRIES[key] = registry
    return _REGISTRIES[key].get("ssh_config")


@pytest.fixture(scope="session")
def ssh_executor(ssh_config: SshConfig) -> Iterator[SSHExecutor]:
    """当前环境的 SSH 连接：默认=部署节点；--testkit-env=<name> 时切到该环境
    跳板机（发布后上去查进展的场景），ssh 层用例统一从这里走。"""
    yield from _ssh_session(
        ssh_config, "SSH not configured: set public_host or private_host in config.yaml"
    )


@pytest.fixture(scope="session")
def deploy_ssh_executor() -> Iterator[SSHExecutor]:
    """SDP 部署节点的 SSH 连接，恒绑 default.ssh（不受环境切换影响）。

    api 层的 PG 直查锚定它：api_base_url 恒为 default 域名，PG 核对必须
    对同一个部署的库，否则核对面错位。
    """
    yield from _ssh_session(
        _default_ssh_config(),
        "deployment-node SSH not configured: set default.ssh in config.yaml",
    )


@pytest.fixture(scope="session")
def stable_evidence_dir(sdp_config: CommonConfig) -> Path:
    path = Path(sdp_config.evidence_dir)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def evidence_writer(sdp_config: CommonConfig) -> EvidenceWriter:
    root = Path(sdp_config.evidence_dir)
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    return EvidenceWriter(root=root)


@pytest.fixture(scope="session")
def hub_client(sdp_config: CommonConfig) -> HubClient:
    client = HubClient(sdp_config)
    client.login()
    return client


@pytest.fixture(scope="session")
def viewer_cookie(sdp_config: CommonConfig) -> str:
    if not sdp_config.viewer_user or not sdp_config.viewer_password:
        pytest.skip("viewer credentials are not configured")
    client = HubClient(sdp_config)
    return client.login(sdp_config.viewer_user, sdp_config.viewer_password)


@pytest.fixture(scope="session")
def normal_cookie(sdp_config: CommonConfig) -> str:
    """普通用户档（非 admin 权限路径用例）；凭据未配置时明确 SKIP。"""
    if not sdp_config.normal_username or not sdp_config.normal_password:
        pytest.skip("normal-user credentials are not configured")
    client = HubClient(sdp_config)
    return client.login(sdp_config.normal_username, sdp_config.normal_password)


@dataclass(frozen=True)
class WaitTiming:
    """异步操作统一轮询参数（wait_timeout/wait_interval）。"""

    timeout: float
    interval: float


@pytest.fixture(scope="session")
def wait_timing(sdp_config: CommonConfig) -> WaitTiming:
    return WaitTiming(timeout=sdp_config.wait_timeout, interval=sdp_config.wait_interval)


@pytest.fixture(scope="session")
def pg_client(
    deploy_ssh_executor: SSHExecutor, sdp_config: CommonConfig
) -> Iterator[PgClient]:
    """PG 直查通道：SSH 到 SDP 部署节点执行 kubectl exec 进 PG pod 跑 psql。

    恒绑 default.ssh（deploy_ssh_executor）：api_base_url 恒为 default 域名，
    PG 核对必须对同一部署的库。节点没装 kubectl 时命令报错（不 skip）；
    部署节点 SSH 未配置时 skip。
    """
    client = PgClient(
        executor=deploy_ssh_executor,
        namespace=sdp_config.namespace,
        pod_name=sdp_config.pg_pod,
        timeout=sdp_config.timeout,
    )
    yield client
    client.close()


@pytest.fixture(scope="session")
def seed_data(
    hub_client: HubClient, pg_client: PgClient, stable_evidence_dir: Path
) -> dict[str, Any]:
    return seed_fixtures(hub_client, pg_client, stable_evidence_dir / "e2e-fixtures.json")


@pytest.fixture
def api_capture() -> ApiCapture:
    return ApiCapture()
