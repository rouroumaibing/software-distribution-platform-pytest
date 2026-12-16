"""Read-back helpers for the platform secret (sdp-platform-secrets).

部署用例（TestCase/ssh/test_ssh_deploy_sdp.py::ensure_platform_secret）在部署节点
随机生成平台 Secret 并持久化进集群（升级继承、生成 key 永不覆写）；api/ui
用例的口令兜底 = 经 SSH 在部署节点上 kubectl 读回 key 值。只读；值不落
evidence、不进配置文件。
"""

from __future__ import annotations

from testkit.ssh.executor import SSHExecutor

from common.config_models import SshConfig

PLATFORM_SECRET_NAME = "sdp-platform-secrets"
ADMIN_PASSWORD_KEY = "admin-password"


def fetch_secret_key(
    executor: SSHExecutor, namespace: str, key: str, timeout: float = 10.0
) -> str | None:
    """经既有 SSH 连接读回平台 Secret 的一个 key；不可用返回 None（不抛）。

    任一环节不可用（Secret 不存在 / key 缺失 / 节点无 kubectl）返回 None——
    调用方保持既有空凭据语义（skip / login 报错），不新增失败模式。
    """
    # 单层 heredoc 直连 python3（两层嵌套 heredoc 经 bash -c/paramiko exec 会把
    # 内层结束符泄漏进脚本——macOS bash 3.2 实测；与部署用例 ensure 同型约定）。
    script = (
        "import base64, json, subprocess\n"
        f"NS = {namespace!r}\n"
        f"NAME = {PLATFORM_SECRET_NAME!r}\n"
        f"KEY = {key!r}\n"
        "try:\n"
        "    out = subprocess.check_output(\n"
        "        ['kubectl', '-n', NS, 'get', 'secret', NAME, '-o', 'json'],\n"
        "        text=True,\n"
        "    )\n"
        "    data = json.loads(out).get('data', {})\n"
        "    print(base64.b64decode(data[KEY]).decode())\n"
        "except Exception:\n"
        "    print('')\n"
    )
    try:
        result = executor.execute(
            f"python3 - <<'PSREAD'\n{script}PSREAD\n", timeout=timeout
        )
    except Exception:  # noqa: BLE001 - 连接/执行层故障按「不可用」收敛
        return None
    lines = result.stdout.strip().splitlines() if result.stdout.strip() else []
    return lines[-1] if lines and lines[-1] else None


def fetch_admin_password(
    ssh_config: SshConfig, namespace: str, timeout: float = 10.0
) -> str | None:
    """自建一次性 SSH 连接读回 admin-password；SSH 未配置/不可达同样返回 None。"""
    try:
        host, port = ssh_config.target
    except ValueError:
        return None
    executor = SSHExecutor(
        host=host,
        port=port,
        username=ssh_config.username or None,
        password=ssh_config.password or None,
        timeout=ssh_config.timeout,
    )
    try:
        executor.connect()
        return fetch_secret_key(executor, namespace, ADMIN_PASSWORD_KEY, timeout)
    except Exception:  # noqa: BLE001 - 连接层故障按「不可用」收敛
        return None
    finally:
        executor.close()
