"""HTTP, PostgreSQL and browser-request helpers shared by all test layers."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import requests
from testkit import CookieAuth, HTTPClient

from .config_models import ApiConfig

if TYPE_CHECKING:
    from testkit.ssh.executor import SSHExecutor


class HubClient:
    """Hub API client.

    Authentication is deliberately explicit: the session cookie is obtained through
    the real login endpoint and then attached to every subsequent request. No test
    bypasses the auth path by inventing a token.
    """

    def __init__(self, config: ApiConfig, timeout: float = 60.0) -> None:
        self.config = config
        self.timeout = timeout
        self.cookie_value: str | None = None
        self._session = requests.Session()
        # 系统代理不参与 hub API 访问（e2e-smoke 内置 no_proxy 同语义）：代理
        # 对域名隧道/直连形态都会劫持并 502；代理可达性属环境问题，不属契约。
        self._session.trust_env = False
        self._session.verify = config.verify_tls
        self.http = self._build_http(None)

    def _build_http(self, cookie: str | None) -> HTTPClient:
        auth = CookieAuth({"sdp_sess": cookie}) if cookie else None
        return HTTPClient(
            self.config.api_base_url,
            auth=auth,
            timeout=self.timeout,
            verify=self.config.verify_tls,
        )

    def login(self, username: str | None = None, password: str | None = None) -> str:
        user = username or self.config.user
        secret = password if password is not None else self.config.password
        if not user or not secret:
            raise RuntimeError(
                "hub login requires SDP_E2E_USER and SDP_E2E_PASS (or config values)"
            )
        url = self.config.api_base_url.rstrip("/") + "/auth/login"
        response = self._session.post(
            url, json={"username": user, "password": secret}, timeout=self.timeout
        )
        match = re.search(r"sdp_sess=([^;]+)", response.headers.get("Set-Cookie", ""))
        if response.status_code != 200 or not match:
            raise RuntimeError(f"hub login failed: HTTP {response.status_code}")
        self.cookie_value = match.group(1)
        self.http = self._build_http(self.cookie_value)
        return self.cookie_value

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        response = self.http.request(method.upper(), path, **kwargs)
        if response.status_code == 401 and self.cookie_value:
            # 会话过期兜底：hub 不回传会话过期时间，token_refresh_buffer_seconds
            # 的主动刷新暂无锚点，先以 401 触发一次重登录重试。
            self.login()
            response = self.http.request(method.upper(), path, **kwargs)
        return response

    @staticmethod
    def data(response: requests.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            return response.text
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def create(self, path: str, payload: dict[str, Any]) -> Any:
        response = self.request("POST", path, json=payload)
        if response.status_code not in (200, 201):
            raise RuntimeError(f"POST {path} failed: HTTP {response.status_code}")
        return self.data(response)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self.request("GET", path, params=params)
        if response.status_code != 200:
            raise RuntimeError(f"GET {path} failed: HTTP {response.status_code}")
        return self.data(response)

    def update(self, path: str, payload: dict[str, Any]) -> Any:
        response = self.request("PUT", path, json=payload)
        if response.status_code != 200:
            raise RuntimeError(f"PUT {path} failed: HTTP {response.status_code}")
        return self.data(response)

    def delete(self, path: str) -> requests.Response:
        response = self.request("DELETE", path)
        if response.status_code not in (200, 202, 204):
            raise RuntimeError(f"DELETE {path} failed: HTTP {response.status_code}")
        return response


class PgClient:
    """PostgreSQL read/write access through kubectl on the jump host.

    All queries run remotely: the executor SSHes to the jump host / node and
    runs ``kubectl exec`` against the in-cluster postgres pod. A missing
    kubectl binary on the node surfaces as a command error, not a skip.
    """

    def __init__(
        self,
        executor: SSHExecutor,
        namespace: str,
        pod_name: str = "",
        timeout: float = 30.0,
    ) -> None:
        self.executor = executor
        self.namespace = namespace
        self.timeout = timeout
        self.pod_name = pod_name or self._discover_pod()
        if not self.pod_name:
            raise RuntimeError(f"no running postgres pod in namespace {namespace}")

    def _run(self, command: str) -> str:
        result = self.executor.execute(command, timeout=self.timeout)
        if not result.ok:
            raise RuntimeError(
                f"remote kubectl failed (exit={result.exit_code}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return result.stdout

    def _discover_pod(self) -> str:
        output = self._run(
            f"kubectl get pods -n {shlex.quote(self.namespace)} -o json"
        )
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"kubectl get pods returned non-JSON output: {output[:300]}") from exc
        for item in payload.get("items", []):
            name = item.get("metadata", {}).get("name", "")
            phase = item.get("status", {}).get("phase", "")
            if "postgres" in name and phase == "Running":
                return str(name)
        return ""

    def query(self, sql: str) -> list[str]:
        output = self._run(
            f"kubectl exec -n {shlex.quote(self.namespace)} {shlex.quote(self.pod_name)} "
            f"-- psql -U postgresql -d CMDB -t -A -c {shlex.quote(sql)}"
        )
        return [line for line in output.splitlines() if line.strip()]

    def scalar(self, sql: str) -> str | None:
        rows = self.query(sql)
        return rows[0].strip() if rows else None

    def execute(self, sql: str) -> None:
        self.query(sql)

    def close(self) -> None:
        # SSH 生命周期由 ssh_executor 会话夹具统一管理，这里无独立资源。
        return None


def detect_runtime(executor: SSHExecutor, timeout: float = 10.0) -> str:
    """按远端节点实际安装的容器运行时返回 ``docker`` 或 ``nerdctl``。

    部署脚本 --runtime 只接受这两个值；docker 与 nerdctl 并存时 docker 优先
    （存在 docker 环境即按 docker 路线）。两者都缺失视为环境前置缺失，报错。
    """
    result = executor.execute(
        "command -v docker >/dev/null 2>&1 && echo docker || "
        "command -v nerdctl >/dev/null 2>&1 && echo nerdctl || echo unknown",
        timeout=timeout,
    )
    if not result.ok:
        raise RuntimeError(f"runtime probe failed (exit={result.exit_code}): {result.stderr.strip()}")
    detected = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else "unknown"
    if detected not in ("docker", "nerdctl"):
        raise RuntimeError(
            "no supported container runtime on node: need docker or nerdctl (>= 2.x)"
        )
    return detected


@dataclass
class ApiCall:
    """A captured browser API call. Never stores cookies or authorization headers."""

    method: str
    path: str
    status: int | None = None
    body: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class ApiCapture:
    """Capture /api/* traffic generated by a Playwright page."""

    def __init__(self) -> None:
        self.calls: list[ApiCall] = []

    def attach(self, page: Any) -> None:
        self.calls.clear()
        pending: dict[int, ApiCall] = {}

        def on_request(request: Any) -> None:
            parsed = urlparse(request.url)
            if "/api/" not in parsed.path:
                return
            path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            call = ApiCall(request.method, path, None, request.post_data)
            pending[id(request)] = call
            self.calls.append(call)

        def on_response(response: Any) -> None:
            request = response.request
            call = pending.pop(id(request), None)
            if call is None:
                parsed = urlparse(response.url)
                if "/api/" in parsed.path:
                    call = ApiCall("", parsed.path, response.status)
                    self.calls.append(call)
                return
            call.status = response.status

        page.on("request", on_request)
        page.on("response", on_response)

    def snapshot(self) -> list[dict[str, Any]]:
        return [call.as_dict() for call in self.calls]

    def hit(self, path_fragment: str, status: int | None = None) -> bool:
        for call in self.calls:
            if path_fragment not in call.path:
                continue
            if status is not None:
                if call.status == status:
                    return True
            elif call.status is not None and 200 <= call.status < 400:
                return True
        return False
