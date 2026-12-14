"""Authorized fix: reset sdp-realm admin password to SDP_E2E_PASS (truth source).

根因（2026-12-09 探针确认）：realm 已存在 → helm 更新 realm CM 后 --import-realm
skip，realm Secret 里渲染的 adminPassword 从未导入 KC。本脚本用 master 管理员 token 把
admin 密码重置回真源值（对齐「部署与 E2E 永不漂移」裁定，2026-12-09 用户授权）。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders

ROOT = Path(__file__).resolve().parents[1]

load_env_file(ROOT / ".env")
from testkit.ssh.executor import SSHExecutor

from common.config_models import SshConfig

FIX = """set -e
KC=https://www.sdpworkflow.com/keycloak
TOKEN=$(curl -sk --max-time 10 -X POST "$KC/realms/master/protocol/openid-connect/token" \\
  -d grant_type=password -d client_id=admin-cli \\
  -d username=admin -d password='sdp@12345' | python3 -c "import sys,json;print(json.load(sys.stdin).get('access_token',''))")
[ -n "$TOKEN" ] || { echo "MASTER-TOKEN-FAIL"; exit 1; }
UID_ADM=$(curl -sk -H "Authorization: Bearer $TOKEN" \\
  "$KC/admin/realms/sdp/users?username=admin&exact=true" | python3 -c "import sys,json;u=json.load(sys.stdin);print(u[0]['id'] if u else '')")
[ -n "$UID_ADM" ] || { echo "ADMIN-USER-NOT-FOUND"; exit 1; }
curl -sk -o /dev/null -w 'reset: %{http_code}\\n' -X PUT \\
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
  -d '{"type":"password","temporary":false,"value":"__PW__"}' \\
  "$KC/admin/realms/sdp/users/$UID_ADM/reset-password"
curl -sk -o /dev/null -w 'clear-bruteforce: %{http_code}\\n' -X PUT \\
  -H "Authorization: Bearer $TOKEN" \\
  "$KC/admin/realms/sdp/attack-detection/brute-force/users/$UID_ADM"
VERIFY=$(curl -sk --max-time 10 -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \\
  -d '{"username":"admin","password":"__PW__"}' https://www.sdpworkflow.com/api/v1/auth/login)
echo "verify-login: $VERIFY"
"""

doc = yaml.safe_load(
    substitute_placeholders((ROOT / "config.yaml").read_text(), os.environ)
)
cfg = SshConfig.model_validate(doc["default"]["ssh"])
host, port = cfg.target
ex = SSHExecutor(host=host, port=port, username=cfg.username or None,
                 password=cfg.password or None, timeout=cfg.timeout)
ex.connect()
pw = os.environ["SDP_E2E_PASS"]
script = FIX.replace("__PW__", pw)
tmp = Path(tempfile.mkstemp(suffix=".sh")[1])
tmp.write_text(script)
ex.scp_via_jump(str(tmp), "/tmp/kc-fix-pw.sh")
r = ex.execute("bash /tmp/kc-fix-pw.sh; rc=$?; rm -f /tmp/kc-fix-pw.sh; exit $rc", timeout=90)
print(r.stdout)
print(r.stderr[-300:] if r.stderr else "")
ex.close()
if "verify-login: 200" not in r.stdout:
    raise SystemExit("FIX FAILED: login verification did not return 200")
print("FIX OK")
