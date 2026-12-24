"""ui-layer suite fixtures: jump-host tunnel for hub API (precedence over hub_client).

与 TestCase/api/conftest.py 的 ``api_tunnel`` 同语义、同开关（``SDP_E2E_API_TUNNEL=1``）：
本地 127.0.0.1:8443 → 跳板机 → <api 域名>:443，api_base_url 覆盖为 :8443 形态。

为什么 ui 目录需要它：UI-F 用例以 hub_client 造前置资源（组织/服务等），
而根 conftest 的 ``hub_client`` 是 **session 级**，会在模块级 ``ui_suite``
之前实例化并登录——隧道若在 ``ui_suite`` 内建立就来不及改 base_url。
autouse + session 保证先于 hub_client；隧道不可达 SKIP（环境前提缺失，非假失败）。

console 自身的 443 隧道（本地 8444）仍在 ``ui_suite`` 内建立：它只影响浏览器
driver，不参与 hub_client 的时序。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from urllib.parse import urlparse

import pytest

from common.api_tunnel import ApiTunnel
from common.config_models import ApiConfig, SshConfig

API_TUNNEL_LISTEN_PORT = 8443  # 与 api 层 TUNNEL_LISTEN_PORT 同值
API_TUNNEL_REMOTE_PORT = 443


@pytest.fixture(scope="session")
def ui_api_tunnel_enabled() -> bool:
    return os.environ.get("SDP_E2E_API_TUNNEL", "") == "1"


@pytest.fixture(scope="session", autouse=True)
def ui_api_tunnel(
    ui_api_tunnel_enabled: bool,
    api_config: ApiConfig,
    ssh_config: SshConfig,
) -> Iterator[ApiTunnel | None]:
    if not ui_api_tunnel_enabled:
        yield None
        return
    parsed = urlparse(api_config.api_base_url)
    if not parsed.hostname:
        pytest.skip(f"api_base_url has no hostname: {api_config.api_base_url}")
    try:
        tunnel = ApiTunnel(
            ssh_config,
            remote_host=parsed.hostname,
            listen_port=API_TUNNEL_LISTEN_PORT,
            remote_port=API_TUNNEL_REMOTE_PORT,
        )
        tunnel.start()
    except Exception as exc:  # noqa: BLE001 - 隧道不可达属环境前置缺失
        pytest.skip(f"ui-layer api tunnel to jump host unavailable: {exc}")
    original = api_config.api_base_url
    api_config.api_base_url = (
        f"{parsed.scheme}://{parsed.hostname}:{API_TUNNEL_LISTEN_PORT}"
        f"{parsed.path.rstrip('/')}"
    )
    yield tunnel
    api_config.api_base_url = original
    tunnel.stop()
