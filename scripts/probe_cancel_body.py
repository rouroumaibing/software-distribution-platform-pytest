"""Probe: POST /runs/{id}/cancel on a leftover Running run; print status + body."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
from testkit.config.loader import load_env_file, substitute_placeholders

from common.api_tunnel import ApiTunnel
from common.clients import HubClient
from common.config_models import ApiConfig, SshConfig

load_env_file(ROOT / ".env")
api_doc = yaml.safe_load(substitute_placeholders(
    (ROOT / "config.yaml").read_text(), __import__("os").environ))["default"]["api"]
ssh_doc = yaml.safe_load(substitute_placeholders(
    (ROOT / "config.yaml").read_text(), __import__("os").environ))["default"]["ssh"]
api_cfg = ApiConfig.model_validate(api_doc)
ssh_cfg = SshConfig.model_validate(ssh_doc)
from urllib.parse import urlparse

parsed = urlparse(api_cfg.api_base_url)
remote_host = parsed.hostname or ""

tunnel = ApiTunnel(ssh_config=ssh_cfg, remote_host=remote_host)
tunnel.start()
api_cfg.api_base_url = (
    f"{parsed.scheme}://{remote_host}:8443{parsed.path.rstrip('/')}"
)
try:
    c = HubClient(api_cfg)
    c.login()
    runs = c.get("/runs", params={"page": 1, "pageSize": 20})
    items = runs.get("items") or []
    running = [r for r in items if r.get("phase") == "Running"]
    print("running runs:", [(r["id"], r.get("pipelineId")) for r in running])
    if not running:
        print("no Running run to probe")
        sys.exit(0)
    rid = running[0]["id"]
    resp = c.request("POST", f"/runs/{rid}/cancel")
    print("cancel status:", resp.status_code)
    print("cancel body:", resp.text[:600])
finally:
    tunnel.stop()
