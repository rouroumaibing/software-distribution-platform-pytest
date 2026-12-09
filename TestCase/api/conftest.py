"""api-layer suite fixtures: jump-host tunnel for hub API reachability.

用户环境裁定（2026-12-09）：本机无公网路径，hub API 只能经跳板机访问。本
conftest 为 api 层启用 SSH direct-tcpip 隧道（common/api_tunnel.py）：本地
127.0.0.1:8443 → 跳板机 → <api 域名>:443（跳板机侧 hosts 解析，零写死 IP），
api_base_url 覆盖为 :8443 形态——契约语义不变（Gateway API hostname 匹配
忽略端口），只修传输可达性。隧道断开/超时属于环境前提缺失 → SKIP 而非
假失败（与 conftest._ssh_session 的 SKIP 语义一致）。

启用开关：``SDP_E2E_API_TUNNEL=1``（未设置时维持 config.yaml 直连形态，不
影响 CI 或可达网络下的运行）。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from urllib.parse import urlparse

import pytest

from common.api_tunnel import ApiTunnel
from common.config_models import ApiConfig, SshConfig

TUNNEL_LISTEN_PORT = 8443
TUNNEL_REMOTE_PORT = 443


@pytest.fixture(scope="session")
def api_tunnel_enabled() -> bool:
    return os.environ.get("SDP_E2E_API_TUNNEL", "") == "1"


@pytest.fixture(scope="session", autouse=True)
def api_tunnel(
    api_tunnel_enabled: bool,
    ssh_config: SshConfig,
    api_config: ApiConfig,
) -> Iterator[ApiTunnel | None]:
    """隧道会话（SDP_E2E_API_TUNNEL=1 时启用）；未启用/不可达返回 None。

    autouse + session：先于根 conftest 的 hub_client 实例化，base_url 覆盖才
    能在其构建 HTTPClient 前生效。域名取自 config.yaml（api_config）——
    remote host 在跳板机侧经 hosts 解析，本模块与隧道都不写死任何环境地址。
    """
    if not api_tunnel_enabled:
        yield None
        return
    parsed = urlparse(api_config.api_base_url)
    if not parsed.hostname:
        pytest.skip(f"api_base_url has no hostname: {api_config.api_base_url}")
    try:
        tunnel = ApiTunnel(
            ssh_config,
            remote_host=parsed.hostname,
            listen_port=TUNNEL_LISTEN_PORT,
            remote_port=TUNNEL_REMOTE_PORT,
        )
        tunnel.start()
    except Exception as exc:  # noqa: BLE001 - 隧道不可达属环境前置缺失
        pytest.skip(f"api tunnel to jump host unavailable: {exc}")
    original = api_config.api_base_url
    api_config.api_base_url = (
        f"{parsed.scheme}://{parsed.hostname}:{TUNNEL_LISTEN_PORT}"
        f"{parsed.path.rstrip('/')}"
    )
    yield tunnel
    api_config.api_base_url = original
    tunnel.stop()
