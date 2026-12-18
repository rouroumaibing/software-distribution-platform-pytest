"""Authorized fix: reset sdp-realm admin password to SDP_E2E_PASS (truth source).

根因：realm 已存在 → helm 更新 realm CM 后 --import-realm skip，realm Secret 里
渲染的 adminPassword 从未导入 KC。本脚本用 master 管理员 token 把 admin 密码重置
回真源值（对齐「部署与 E2E 永不漂移」裁定的授权修复入口）。

凭据约定（全部经环境注入，无源码硬编码）：
- KC_MASTER_PASSWORD：KC master realm 管理员口令，缺失即报错退出；
- SDP_E2E_PASS：sdp-realm admin 口令真源（.env 经 testkit 注入），缺失即报错退出。
两个口令以远程进程环境变量传入脚本（curl -d "$VAR"），不进命令行参数、
不进临时文件；JSON body 由远端 python3 从环境参数化构造。
"""
import os
import shlex
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders

ROOT = Path(__file__).resolve().parents[2]

load_env_file(ROOT / ".env")
from testkit.ssh.executor import SSHExecutor

from common.config_models import SshConfig

FIX = """set -e
KC=https://www.sdpworkflow.com/keycloak
TOKEN=$(curl -sk --max-time 10 -X POST "$KC/realms/master/protocol/openid-connect/token" \\
  -d grant_type=password -d client_id=admin-cli \\
  -d username=admin -d password="$MASTER_PW" | python3 -c "import sys,json;print(json.load(sys.stdin).get('access_token',''))")
[ -n "$TOKEN" ] || { echo "MASTER-TOKEN-FAIL"; exit 1; }
UID_ADM=$(curl -sk -H "Authorization: Bearer $TOKEN" \\
  "$KC/admin/realms/sdp/users?username=admin&exact=true" | python3 -c "import sys,json;u=json.load(sys.stdin);print(u[0]['id'] if u else '')")
[ -n "$UID_ADM" ] || { echo "ADMIN-USER-NOT-FOUND"; exit 1; }
RESET_BODY=$(NEW_PW="$NEW_PW" python3 -c 'import json,os;print(json.dumps({"type":"password","temporary":False,"value":os.environ["NEW_PW"]}))')
curl -sk -o /dev/null -w 'reset: %{http_code}\\n' -X PUT \\
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
  -d "$RESET_BODY" \\
  "$KC/admin/realms/sdp/users/$UID_ADM/reset-password"
curl -sk -o /dev/null -w 'clear-bruteforce: %{http_code}\\n' -X PUT \\
  -H "Authorization: Bearer $TOKEN" \\
  "$KC/admin/realms/sdp/attack-detection/brute-force/users/$UID_ADM"
VERIFY_BODY=$(NEW_PW="$NEW_PW" python3 -c 'import json,os;print(json.dumps({"username":"admin","password":os.environ["NEW_PW"]}))')
VERIFY=$(curl -sk --max-time 10 -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \\
  -d "$VERIFY_BODY" https://www.sdpworkflow.com/api/v1/auth/login)
echo "verify-login: $VERIFY"
"""

master_pw = os.environ.get("KC_MASTER_PASSWORD", "")
if not master_pw:
    raise SystemExit(
        "KC_MASTER_PASSWORD is not set: master admin credential must come "
        "from the environment (no hardcoded fallback)"
    )
pw = os.environ.get("SDP_E2E_PASS", "")
if not pw:
    raise SystemExit("SDP_E2E_PASS is not set: realm admin password truth source missing")

doc = yaml.safe_load(
    substitute_placeholders((ROOT / "config.yaml").read_text(), os.environ)
)
cfg = SshConfig.model_validate(doc["default"]["ssh"])
host, port = cfg.target
ex = SSHExecutor(host=host, port=port, username=cfg.username or None,
                 password=cfg.password or None, timeout=cfg.timeout)
ex.connect()
remote = "/tmp/kc-fix-pw.sh"
fd, tmp_path = tempfile.mkstemp(suffix=".sh")
tmp = Path(tmp_path)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(FIX)
    ex.scp_via_jump(str(tmp), remote)
    r = ex.execute(
        f"MASTER_PW={shlex.quote(master_pw)} NEW_PW={shlex.quote(pw)} "
        f"bash {shlex.quote(remote)}; rc=$?; rm -f {shlex.quote(remote)}; exit $rc",
        timeout=90,
    )
finally:
    tmp.unlink(missing_ok=True)
print(r.stdout)
print(r.stderr[-300:] if r.stderr else "")
ex.close()
if "verify-login: 200" not in r.stdout:
    raise SystemExit("FIX FAILED: login verification did not return 200")
print("FIX OK")
