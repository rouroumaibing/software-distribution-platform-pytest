"""Probe: retry cancel on stuck Running runs to observe pod-routing distribution.

Hypothesis: multi-replica hub + Envoy round-robin -> runner WS lives on one
pod; cancel POST landing on the other pod returns 500 'no runner connected'.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import os
import time
from urllib.parse import urlparse

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders

from common.api_tunnel import ApiTunnel
from common.clients import HubClient
from common.config_models import ApiConfig, SshConfig

load_env_file(ROOT / ".env")
env = os.environ
api_doc = yaml.safe_load(substitute_placeholders(
    (ROOT / "config.yaml").read_text(), env))["default"]["api"]
ssh_doc = yaml.safe_load(substitute_placeholders(
    (ROOT / "config.yaml").read_text(), env))["default"]["ssh"]
api_cfg = ApiConfig.model_validate(api_doc)
ssh_cfg = SshConfig.model_validate(ssh_doc)
parsed = urlparse(api_cfg.api_base_url)
remote_host = parsed.hostname or ""

tunnel = ApiTunnel(ssh_config=ssh_cfg, remote_host=remote_host)
tunnel.start()
api_cfg.api_base_url = f"{parsed.scheme}://{remote_host}:8443{parsed.path.rstrip('/')}"
try:
    c = HubClient(api_cfg)
    c.login()
    runs = c.get("/runs", params={"page": 1, "pageSize": 20})
    items = runs.get("items") or []
    stuck = [r for r in items if r.get("phase") == "Running"][:2]
    for run in stuck:
        rid = run["id"]
        codes = []
        for _ in range(6):
            resp = c.request("POST", f"/runs/{rid}/cancel")
            codes.append(resp.status_code)
            if resp.status_code == 200:
                break
            time.sleep(2)
        print(f"run {rid[:8]} cancel attempts: {codes}")
finally:
    tunnel.stop()
