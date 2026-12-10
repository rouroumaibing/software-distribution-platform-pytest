#!/usr/bin/env python3
"""SDP 性能基线度量（PERFORMANCE-100X §5 / M-1 M-2 M-4）。

用法（pytest 仓根目录）：
    python3 scripts/performance/baseline.py --pipeline-id <uuid> --targets <uuid,uuid,...> \
        [--runs 5] [--output tmp/evidence/performance]

产出：tmp/evidence/performance/baseline-<env>-<时间戳>.json
  - M-1 触发→运行启动延迟：trigger 响应 → run.tasks 首个 startTime 的毫秒差（P50/P95）
  - M-2 感知延迟代理：trigger → progress SSE 首个事件到达的毫秒差
  - M-4 扇出：同批 N target 并发触发的各 run 启动延迟分布 + 全批启动完成时间

M-3（冷/热构建）与 M-5（Job Created→Running）不在 HTTP 域：
  - M-3 用 scripts/performance/build-bench.sh（构建分段计时）
  - M-5 用 kubectl（见本目录 README §M-5）

依赖：requests、PyYAML（pytest 仓既有依赖）；认证走 config.yaml api 段
（密码 ${VAR} 占位经 .env 注入，与 pytest 用例同源）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import urllib3

PROJECT_ROOT = Path(__file__).resolve().parents[2]
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def load_config(root: Path) -> dict[str, Any]:
    """读 config.yaml + .env 注入（${VAR} / ${VAR:-default}），最小复刻 testkit 语义。"""
    env: dict[str, str] = {}
    env_file = root / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()

    def _subst(value: str) -> str:
        return _ENV_PLACEHOLDER.sub(
            lambda m: env.get(m.group(1), m.group(2) if m.group(2) is not None else ""),
            value,
        )

    import yaml

    raw = yaml.safe_load((root / "config.yaml").read_text())
    # 深度替换 ${VAR} 占位（占位只出现在字符串叶子，整树走一遍足够）
    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, str):
            return _subst(node)
        return node

    return _walk(raw)


class HubSession:
    def __init__(self, api_base: str, user: str, password: str, verify_tls: bool) -> None:
        self.base = api_base.rstrip("/")
        self.verify = verify_tls
        self.http = requests.Session()
        self.http.verify = verify_tls
        # hub 契约（AUTH-ARCHITECTURE §2）：POST /api/v1/auth/login 发 sdp_sess
        # 会话 cookie，不是 Bearer token。auth 关闭的部署（Keycloak 未挂）没有
        # /auth 路由——404 视为无认证形态，直连继续，退化只影响鉴权不影响度量。
        resp = self.http.post(
            f"{self.base}/auth/login",
            json={"username": user, "password": password},
            timeout=30,
        )
        if resp.status_code == 404:
            print("auth disabled (no /auth route); proceeding unauthenticated", file=sys.stderr)
        else:
            resp.raise_for_status()
            sess = resp.cookies.get("sdp_sess")
            if not sess:
                raise RuntimeError("hub login succeeded but no sdp_sess cookie")
            self.http.cookies.set("sdp_sess", sess)

    def trigger(self, pipeline_id: str, target_ids: list[str]) -> list[dict[str, Any]]:
        resp = self.http.post(
            f"{self.base}/pipelines/{pipeline_id}/runs",
            json={"targetIds": target_ids},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()["data"]

    def run(self, run_id: str) -> dict[str, Any]:
        resp = self.http.get(f"{self.base}/runs/{run_id}", timeout=30)
        resp.raise_for_status()
        return resp.json()["data"]

    def progress_stream_first_event(self, run_id: str, timeout_s: float) -> float | None:
        """SSE 感知延迟代理：连接 progress/stream，返回首个事件到达耗时（秒）。"""
        start = time.monotonic()
        try:
            resp = self.http.get(
                f"{self.base}/runs/{run_id}/progress/stream",
                stream=True,
                timeout=timeout_s,
            )
            resp.raise_for_status()
            for line in resp.iter_lines(decode_unicode=True):
                if line and (line.startswith(("event:", "data:"))):
                    return time.monotonic() - start
        except requests.RequestException:
            return None
        return None

    def tasks(self, run_id: str) -> list[dict[str, Any]]:
        resp = self.http.get(f"{self.base}/runs/{run_id}/tasks", timeout=30)
        resp.raise_for_status()
        return resp.json()["data"] or []

    def wait_run_started(self, run_id: str, timeout_s: float, interval_s: float) -> float | None:
        """轮询 run 直到任意 task 有 startTime；返回 trigger 已由调用方计时。

        任务明细走 /runs/{id}/tasks：/runs/{id} 摘要不回 tasks 数组，用它是
        一直采不到 startTime 的根因。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                tasks = self.tasks(run_id)
            except requests.RequestException:
                time.sleep(interval_s)
                continue
            started = [t.get("startTime") for t in tasks if t.get("startTime")]
            if started:
                return time.monotonic()
            if tasks:
                phases = [t.get("phase") or "" for t in tasks]
                if all(p in ("Failed", "Cancelled") for p in phases):
                    return None
            time.sleep(interval_s)
        return None


def _pctl(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round(q * (len(ordered) - 1)))
    return ordered[idx]


def measure_m1_m2_m4(
    hub: HubSession,
    pipeline_id: str,
    targets: list[str],
    runs: int,
    wait_timeout: float,
    interval: float,
) -> dict[str, Any]:
    m1: list[float] = []  # 触发→启动 (ms)
    m2: list[float] = []  # 触发→SSE 首事件 (ms)
    m4: dict[str, Any] = {"batch_size": len(targets), "batches": []}

    for _ in range(runs):
        t0 = time.monotonic()
        created = hub.trigger(pipeline_id, targets)
        m4_start = time.monotonic()
        batch_started: list[float | None] = []
        for row in created:
            hub.progress_stream_first_event(row["id"], wait_timeout)
            m2.append((time.monotonic() - t0) * 1000)
            started = hub.wait_run_started(row["id"], wait_timeout, interval)
            batch_started.append((time.monotonic() - m4_start) * 1000 if started else None)
            if started:
                m1.append((started - t0) * 1000)
        m4["batches"].append(
            {
                "runs": len(created),
                "start_spread_ms": [v for v in batch_started if v is not None],
                "all_started": all(v is not None for v in batch_started),
            }
        )
    return {
        "M1_trigger_to_started_ms": {
            "samples": m1,
            "p50": _pctl(m1, 0.5),
            "p95": _pctl(m1, 0.95),
        },
        "M2_trigger_to_sse_first_event_ms": {
            "samples": m2,
            "p50": _pctl(m2, 0.5),
            "p95": _pctl(m2, 0.95),
        },
        "M4_fanout": m4,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="SDP performance baseline (M-1/M-2/M-4)")
    parser.add_argument("--pipeline-id", required=True)
    parser.add_argument("--targets", required=True, help="逗号分隔的 target UUID（M-4 扇出批）")
    parser.add_argument("--runs", type=int, default=5, help="触发轮数（默认 5）")
    parser.add_argument("--wait-timeout", type=float, default=120.0)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--output", default="tmp/evidence/performance")
    args = parser.parse_args()

    config = load_config(PROJECT_ROOT)["default"]
    api = config["api"]
    hub = HubSession(
        api["api_base_url"], api["user"], api["password"], api.get("verify_tls", False)
    )
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    result = measure_m1_m2_m4(
        hub,
        args.pipeline_id,
        targets,
        args.runs,
        args.wait_timeout,
        args.interval,
    )

    out_dir = PROJECT_ROOT / args.output
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = out_dir / f"baseline-{stamp}.json"
    payload = {
        "measuredAt": stamp,
        "pipelineId": args.pipeline_id,
        "targets": targets,
        "runs": args.runs,
        **result,
    }
    out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    print(f"baseline written: {out_file}")
    print(json.dumps({k: v for k, v in result.items() if k != "M4_fanout"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
