"""Read-only diagnosis: hub pod logs around cancel/rerun 500 responses."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders
from testkit.ssh.executor import SSHExecutor

from common.config_models import SshConfig

load_env_file(Path(__file__).resolve().parents[1] / ".env")
ROOT = Path(__file__).resolve().parents[1]
doc = yaml.safe_load(substitute_placeholders(
    (ROOT / "config.yaml").read_text(), os.environ))["default"]["ssh"]
cfg = SshConfig.model_validate(doc)
host, port = cfg.target
ex = SSHExecutor(host=host, port=port, username=cfg.username or None,
                 password=cfg.password or None, timeout=cfg.timeout)
ex.connect()

# hub pod 名 + 最近日志里的 cancel/rerun 错误行
r = ex.execute(
    "HUBPOD=$(kubectl get pods -n sdp-workflow -o name | grep '^pod/hub-' | head -1 | cut -d/ -f2); "
    "echo pod=$HUBPOD; "
    "kubectl logs -n sdp-workflow $HUBPOD --tail=400 2>&1 | "
    "grep -iE 'cancel|rerun|error|panic' | tail -30",
    timeout=60,
)
print(r.stdout[-3000:] if r.stdout else "(no output)")
print("STDERR:", (r.stderr or "")[-500:])
ex.close()
