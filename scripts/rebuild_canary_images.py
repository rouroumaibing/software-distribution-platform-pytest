"""Rebuild nginx-canary v0.0.1/v0.0.2 on the node and push to the current tenant project.

背景（2026-12-09 实证）：SWR 凭据刷新后租户变更（旧 HST3WRQ3RB… → 新
HST3WVNNDO…），旧项目 sdp-20261022 下镜像 404 不可达；节点本地缓存已清。
本脚本用仓内构建源（example/nginx-canary）在节点现建两版本镜像并推到
config 真源项目 sdp-2026（今日 stock 阶段已验证可写）。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders
from testkit.ssh.executor import SSHExecutor

from common.config_models import SshConfig

load_env_file(ROOT / ".env")
doc = yaml.safe_load(
    substitute_placeholders((ROOT / "config.yaml").read_text(), os.environ)
)["default"]["common"]
REGISTRY = doc["registry_addr"]
PROJECT = doc["registry_project"]
REPO = f"{REGISTRY}/{PROJECT}/nginx-canary"

INDEX_TEMPLATE = (
    ROOT.parent
    / "software-distribution-platform-example"
    / "nginx-canary"
    / "build"
    / "nginx-canary"
    / "images"
    / "index.html"
).read_text()

BUILD_SCRIPT = """set -e
REPO=__REPO__
mkdir -p /tmp/canary-build/v0.0.1 /tmp/canary-build/v0.0.2
command -v nerdctl >/dev/null || { echo "nerdctl missing"; exit 1; }
pgrep -x buildkitd >/dev/null || (
  nohup buildkitd --containerd-worker=true --addr tcp://127.0.0.1:1234 \\
    >/var/log/buildkitd.log 2>&1 & sleep 5 )
export BUILDKIT_HOST=tcp://127.0.0.1:1234
for v in v0.0.1 v0.0.2; do
  cp /tmp/canary-build/Dockerfile /tmp/canary-build/$v/Dockerfile
  sed "s/__APP_VERSION__/$v/" /tmp/canary-build/index.tpl > /tmp/canary-build/$v/index.html
  echo "== build $REPO:$v =="
  nerdctl build -t $REPO:$v /tmp/canary-build/$v
  echo "== push $REPO:$v =="
  nerdctl push $REPO:$v
done
echo BUILD-PUSH-OK
"""

cfg = SshConfig.model_validate(
    yaml.safe_load(
        substitute_placeholders((ROOT / "config.yaml").read_text(), os.environ)
    )["default"]["ssh"]
)
host, port = cfg.target
ex = SSHExecutor(
    host=host, port=port,
    username=cfg.username or None, password=cfg.password or None,
    timeout=cfg.timeout,
)
ex.connect()

ex.execute("rm -rf /tmp/canary-build && mkdir -p /tmp/canary-build", timeout=30)
ex.scp_via_jump(
    str(ROOT.parent
        / "software-distribution-platform-example"
        / "nginx-canary"
        / "build"
        / "nginx-canary"
        / "images"
        / "Dockerfile"),
    "/tmp/canary-build/Dockerfile",
)
tmp_tpl = Path(tempfile.mkstemp(suffix=".html")[1])
tmp_tpl.write_text(INDEX_TEMPLATE)
ex.scp_via_jump(str(tmp_tpl), "/tmp/canary-build/index.tpl")
tmp_sh = Path(tempfile.mkstemp(suffix=".sh")[1])
tmp_sh.write_text(BUILD_SCRIPT.replace("__REPO__", REPO))
ex.scp_via_jump(str(tmp_sh), "/tmp/canary-build/build-push.sh")

r = ex.execute("bash /tmp/canary-build/build-push.sh", timeout=900)
print(r.stdout[-2500:])
if r.stderr.strip():
    print("[stderr]", r.stderr.strip()[-800:])
ex.close()
if "BUILD-PUSH-OK" not in r.stdout:
    raise SystemExit("BUILD/PUSH FAILED")
print("OK: images live at", REPO)
