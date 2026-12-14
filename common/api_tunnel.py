"""Local TCP tunnel over the jump-host SSH channel (api layer transport fix).

为什么存在：api 用例需要本机直连 hub API（纯 HTTP 客户端语义），但本机无公网
路径（用户裁定：本机无法访问，只能通过跳板机访问服务）——公网 DNS 漂移、ELB
443 未放通、跳板机 hosts 固化网关私网地址是仅有的稳定通道。SSH direct-tcpip
隧道把「网络可达性」收敛到传输层，用例契约语义零改变——与 PgClient 经 SSH 跑
kubectl exec 同一边界逻辑：通道可以绕行，契约断言不绕行。

设计要点：
- 目标 (www 域名, 443) 在**跳板机侧解析**（hosts 固化到网关私网 IP）——本模块
  不写死任何 IP，节点 hosts 更新即自动跟随；
- 自建 paramiko 连接（与 testkit SSHExecutor 同款凭据/形态）而不是复用其私有
  transport——executor 无公开访问器，且隧道生命周期独立于命令执行会话；
- 本地监听 127.0.0.1:<port>，配合本机 hosts 域名→127.0.0.1 与 api_base_url 的
  :<port> 形态（Gateway API hostname 匹配忽略端口）；
- 每个本地连接 = 一条 direct-tcpip channel + 两个方向各一个搬运线程，任一侧
  断开即关连接（requests 短连接，EOF 常态，噪声不外泄）。
"""

from __future__ import annotations

import os
import socket
import socketserver
import threading
from typing import Any

import paramiko

from common.config_models import SshConfig


def _host_key_policy() -> paramiko.MissingHostKeyPolicy:
    """主机密钥策略：默认 RejectPolicy（known_hosts 校验），配置可放宽为 AutoAdd。

    known_hosts 集合（load_system_host_keys 加载 ~/.ssh/known_hosts）之外的主机
    密钥一律拒绝连接，防跳板链路 MITM 截获凭据；内网临时环境无 known_hosts
    登记时，经 .env 注入 ``SDP_SSH_AUTOADD_HOSTKEY=true`` 显式放宽为 AutoAdd。
    """
    if os.environ.get("SDP_SSH_AUTOADD_HOSTKEY", "").strip().lower() in (
        "1", "true", "yes", "on"
    ):
        return paramiko.AutoAddPolicy()
    return paramiko.RejectPolicy()


def build_transport(ssh_config: SshConfig) -> paramiko.Transport:
    """按 SshConfig 建 SSH transport（testkit executor 同款直连形态）。"""
    host, port = ssh_config.target
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(_host_key_policy())
    client.connect(
        hostname=host,
        port=port,
        username=ssh_config.username or None,
        password=ssh_config.password or None,
        timeout=ssh_config.timeout,
        allow_agent=False,
        look_for_keys=False,
    )
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        raise RuntimeError(f"ssh transport not active after connect: {host}:{port}")
    return transport


class _ForwardHandler(socketserver.BaseRequestHandler):
    """一个本地 TCP 连接 = 一条 direct-tcpip channel，双向各一个搬运循环。"""

    def handle(self) -> None:
        transport: paramiko.Transport = self.server.ssh_transport  # type: ignore[attr-defined]
        target: tuple[str, int] = self.server.target  # type: ignore[attr-defined]
        try:
            channel = transport.open_channel(
                "direct-tcpip", target, self.request.getpeername()
            )
        except Exception as exc:  # noqa: BLE001 - 通道失败按连接关闭处理
            print(f"[api-tunnel] channel open failed for {target}: {exc}")
            return
        if channel is None:
            return
        back = threading.Thread(
            target=_pump, args=(channel, self.request), daemon=True
        )
        back.start()
        _pump(self.request, channel)


def _pump(src: Any, dst: Any) -> None:  # 双向搬运（每连接两线程）
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:  # noqa: BLE001, S110 - 任一侧断开即结束，无状态可留
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:  # noqa: BLE001, S110 - shutdown 失败无状态可留
            pass


class _ForwardServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self, listen_port: int, ssh_transport: paramiko.Transport, target: tuple[str, int]
    ) -> None:
        self.ssh_transport = ssh_transport
        self.target = target
        super().__init__(("127.0.0.1", listen_port), _ForwardHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # 断连噪声不进 pytest 输出（requests 短连接 EOF 常态）
        pass


class ApiTunnel:
    """127.0.0.1:listen_port --SSH 跳板机--> (remote_host, remote_port，远端解析)。"""

    def __init__(
        self,
        ssh_config: SshConfig,
        remote_host: str,
        listen_port: int = 8443,
        remote_port: int = 443,
    ) -> None:
        self._transport = build_transport(ssh_config)
        self._target = (remote_host, remote_port)
        self._listen_port = listen_port
        self._server: _ForwardServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url_port(self) -> int:
        return self._listen_port

    def start(self) -> None:
        self._server = _ForwardServer(self._listen_port, self._transport, self._target)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="api-tunnel"
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        try:
            self._transport.close()
        except Exception:  # noqa: BLE001, S110 - 关 transport 失败不影响结果
            pass
