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
from testkit.config.loader import load_env_file, substitute_placeholders
from testkit.logging_setup import get_effective_level, setup_logging
from testkit.ssh.executor import SSHExecutor
from testkit.utils.wait import WaitHelper

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.clients import ApiCapture, HubClient, PgClient
from common.config_models import (
    ApiConfig,
    BasicServicesConfig,
    CommonConfig,
    NodeConfig,
    NodePoolConfig,
    SshConfig,
    VersionRegistry,
)
from common.evidence import EvidenceWriter
from common.seed_fixtures import seed_fixtures

_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_REGISTRIES: dict[str, ConfigRegistry] = {}


CONFIG_PATH = PROJECT_ROOT / "config.yaml"
NODE_POOL_PATH = PROJECT_ROOT / "node_pool.yaml"


def _read_node_pool() -> NodePoolConfig:
    """Read the node pool; environment ssh placeholders resolve from .env first."""
    if not NODE_POOL_PATH.exists():
        raise FileNotFoundError(f"node_pool.yaml not found at {NODE_POOL_PATH}")
    load_env_file(PROJECT_ROOT / ".env")
    document = yaml.safe_load(NODE_POOL_PATH.read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise TypeError(
            f"node_pool.yaml root must be a mapping, got {type(document).__name__}"
        )
    return NodePoolConfig.model_validate(substitute_placeholders(document, os.environ))


def _active_env(request: pytest.FixtureRequest) -> str | None:
    """环境名单一入口：None/空串/显式 default 都归一为「无覆盖」。"""
    env = request.config.getoption("--testkit-env", default=None) or os.environ.get(
        "TESTKIT_ENV"
    )
    return None if not env or env == "default" else env


def _assert_env_exists(env: str) -> None:
    """env 名必须在 node_pool.yaml environments 里登记过，防止拼错静默回落 default。"""
    envs = _read_node_pool().environments
    if env not in envs:
        available = ", ".join(sorted(envs)) or "(none)"
        raise RuntimeError(
            f"env '{env}' not registered in {NODE_POOL_PATH} 'environments' "
            f"(available: {available})"
        )


def _merge_ssh_overlay(base: SshConfig, overlay: dict[str, object]) -> SshConfig:
    """Apply sparse environment overrides without inheriting model defaults."""
    merged: dict[str, object] = base.model_dump()
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = {**current, **value}
        else:
            merged[key] = value
    return SshConfig.model_validate(merged)


def _read_common_toggles() -> dict[str, Any]:
    """config.yaml 尚不存在（如 CI 收集阶段）时返回空 dict，全部走默认值。"""
    if not CONFIG_PATH.exists():
        return {}
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return document.get("default", {}).get("common", {}) or {}


def _log_level(verbosity: int) -> int:
    """0=WARNING；1-5 走 testkit 分级（2=API 摘要 4=完整响应 5=链路追踪）。"""
    if verbosity <= 0:
        return logging.WARNING
    return get_effective_level(verbosity)


def pytest_configure(config: pytest.Config) -> None:
    toggles = _read_common_toggles()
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
    group.addoption(
        "--resume",
        action="store_true",
        default=False,
        help=(
            "Resume mode: skip combos already PASSED with the same package "
            "stamps, and skip the pre-deploy cleanup for combos being "
            "continued (partial state is kept, converge asserts still run)."
        ),
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # 执行分层：周边服务安装（mutating）→ SDP 部署（destructive）→ 其余验收层。
    # 稳定排序保留各层内的收集顺序。
    def _layer(item: pytest.Item) -> int:
        if item.get_closest_marker("mutating"):
            return 0
        if item.get_closest_marker("destructive"):
            return 1
        return 2

    items.sort(key=_layer)

    if config.getoption("--allow-mutate", default=False):
        return
    skip = pytest.mark.skip(reason="destructive tests require --allow-mutate")
    for item in items:
        if item.get_closest_marker("destructive"):
            item.add_marker(skip)


def _registry(request: pytest.FixtureRequest) -> ConfigRegistry:
    env = _active_env(request)
    key = env or "default"
    if key not in _REGISTRIES:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(
                "config.yaml not found at project root: it is a tracked repo file; "
                "restore it with 'git checkout -- config.yaml'"
            )
        if env:
            _assert_env_exists(env)
        # 环境登记表真源为 node_pool.yaml environments，config.yaml 不设 envs 段；
        # 环境 ssh 覆盖由 ssh_config fixture 读取后深合并，其余段沿用 default。
        registry = ConfigRegistry(CONFIG_PATH, env=key)
        registry.register(["common"], CommonConfig, fixture_name="common_config")
        registry.register(["api"], ApiConfig, fixture_name="api_config")
        registry.register(["ssh"], SshConfig, fixture_name="ssh_config")
        registry.register(["node"], NodeConfig, fixture_name="node_config")
        _REGISTRIES[key] = registry
    return _REGISTRIES[key]


@pytest.fixture(scope="session")
def common_config(request: pytest.FixtureRequest) -> CommonConfig:
    return _registry(request).get("common_config")


@pytest.fixture(scope="session")
def api_config(request: pytest.FixtureRequest) -> ApiConfig:
    return _registry(request).get("api_config")


@pytest.fixture(scope="session")
def version_registry() -> VersionRegistry:
    """顶层 version_registry（不在 default 下，ConfigRegistry 读不到，直接读 YAML）。

    版本身份表不含密码，无需占位替换；校验失败即报错，不静默回落空表。
    """
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            "config.yaml not found at project root; "
            "restore it with 'git checkout -- config.yaml'"
        )
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    section = document.get("version_registry")
    if not isinstance(section, dict):
        raise TypeError(
            f"config.yaml top-level 'version_registry' must be a mapping, got {type(section).__name__}"
        )
    return VersionRegistry.model_validate(section)


@pytest.fixture(scope="session")
def node_pool_config() -> NodePoolConfig:
    """Top-level ``node_pool.yaml``: machine pool and release environments."""
    return _read_node_pool()


@pytest.fixture(scope="session")
def ssh_config(request: pytest.FixtureRequest) -> SshConfig:
    """default 用部署节点；非 default 叠加 node_pool.yaml 的稀疏 ssh 覆盖。"""
    base = _registry(request).get("ssh_config")
    env = _active_env(request)
    if env is None:
        return base
    _assert_env_exists(env)
    return _merge_ssh_overlay(base, _read_node_pool().environments[env].ssh)


@pytest.fixture(scope="session")
def basic_services_config(request: pytest.FixtureRequest) -> BasicServicesConfig:
    """linux 基础服务测试配置（config.yaml 顶层 basic_services 段）。

    独立测试机的环境事实，与 --testkit-env 无关：顶层段不经 default/envs
    叠加，ConfigRegistry 读不到，同 version_registry 直读 YAML。段缺失
    （旧版 config）→ SKIP 兜底；node_ip 为空的连接 SKIP 在
    basic_services_executor fixture 里做。
    """
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            "config.yaml not found at project root; "
            "restore it with 'git checkout -- config.yaml'"
        )
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    section = document.get("basic_services")
    if not isinstance(section, dict):
        pytest.skip("basic_services section not configured in config.yaml")
    return BasicServicesConfig.model_validate(section)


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
def stable_evidence_dir(api_config: ApiConfig) -> Path:
    path = Path(api_config.evidence_dir)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def evidence_writer(api_config: ApiConfig) -> EvidenceWriter:
    root = Path(api_config.evidence_dir)
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    return EvidenceWriter(root=root)


@pytest.fixture(scope="session")
def hub_client(api_config: ApiConfig, common_config: CommonConfig) -> HubClient:
    # 口令兜底（2026-12-14）：SDP_E2E_PASS/config 未配置时经 SSH 从部署节点读回
    # sdp-platform-secrets 的 admin-password（部署用例随机生成持久化，升级继承）。
    # SSH 不可达 / Secret 不存在时保持空口令——login 以原错误信息失败，不新增
    # skip/失败模式；已配置口令时零行为变化。
    if not api_config.password:
        from common.platform_secrets import fetch_admin_password

        api_config.password = (
            fetch_admin_password(_default_ssh_config(), api_config.namespace)
            or api_config.password
        )
    client = HubClient(api_config, timeout=common_config.client_timeout)
    client.login()
    return client


@pytest.fixture(scope="session")
def viewer_cookie(api_config: ApiConfig) -> str:
    if not api_config.viewer_user or not api_config.viewer_password:
        pytest.skip("viewer credentials are not configured")
    client = HubClient(api_config)
    return client.login(api_config.viewer_user, api_config.viewer_password)


@pytest.fixture(scope="session")
def normal_cookie(api_config: ApiConfig) -> str:
    """普通用户档（非 admin 权限路径用例）；凭据未配置时明确 SKIP。"""
    if not api_config.normal_username or not api_config.normal_password:
        pytest.skip("normal-user credentials are not configured")
    client = HubClient(api_config)
    return client.login(api_config.normal_username, api_config.normal_password)


@dataclass(frozen=True)
class WaitTiming:
    """异步操作统一轮询参数（wait_timeout/wait_interval）。"""

    timeout: float
    interval: float


@pytest.fixture(scope="session")
def wait_timing(common_config: CommonConfig) -> WaitTiming:
    return WaitTiming(
        timeout=common_config.wait_timeout, interval=common_config.wait_interval
    )


@pytest.fixture(scope="session")
def pg_client(
    deploy_ssh_executor: SSHExecutor,
    api_config: ApiConfig,
    common_config: CommonConfig,
) -> Iterator[PgClient]:
    """PG 直查通道：SSH 到 SDP 部署节点执行 kubectl exec 进 PG pod 跑 psql。

    恒绑 default.ssh（deploy_ssh_executor）：api_base_url 恒为 default 域名，
    PG 核对必须对同一部署的库。节点没装 kubectl 时命令报错（不 skip）；
    部署节点 SSH 未配置时 skip。
    """
    client = PgClient(
        executor=deploy_ssh_executor,
        namespace=api_config.namespace,
        pod_name=api_config.pg_pod,
        timeout=common_config.client_timeout,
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
