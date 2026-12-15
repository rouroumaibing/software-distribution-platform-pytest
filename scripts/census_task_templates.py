#!/usr/bin/env python3
"""任务模板脚本存量普查（runner-auth #29 S 步）。

只读遍历 GET /pipelines → /pipelines/:id/stages → /stages/:id/tasks，扫描模板
command / args / scriptArgs / scriptPath 四字段中全部字符串项，统计三类信号：

- 共享 token 残留：SDP_HUB_TOKEN（迁移对象）
- 已迁移信号：SDP_RUN_TOKEN / SDP_RUN_ID（runId 化程度）
- 签发端点调用形态：upload-url / storage-url（走桥调用点）

命中即打印 模板标识 + 字段 + 片段；末尾汇总计数。退出码：命中 >0 为 1，便于 CI 门。
用法：
    .venv/bin/python scripts/census_task_templates.py [--json]
环境：复用 config.yaml + TESTKIT_ENV + SDP_E2E_PASS（未配置时经 SSH 读回
sdp-platform-secrets admin-password，与 conftest hub_client 同一兜底链）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from testkit.config.loader import ConfigRegistry

from common.clients import HubClient
from common.config_models import ApiConfig, CommonConfig, SshConfig
from common.platform_secrets import fetch_admin_password

CONFIG_PATH = PROJECT_ROOT / "config.yaml"

PATTERNS = {
    "shared_token": re.compile(r"SDP_HUB_TOKEN"),
    "run_token": re.compile(r"SDP_RUN_TOKEN"),
    "run_id": re.compile(r"SDP_RUN_ID"),
    "upload_url": re.compile(r"upload-url"),
    "storage_url": re.compile(r"storage-url"),
}

# 模板的脚本载体字段：三个 JSON 数组（逐字符串项扫）+ 一个路径标量。
ARRAY_FIELDS = ("command", "args", "scriptArgs")
SCALAR_FIELDS = ("scriptPath",)


def load_password(api_config: ApiConfig) -> None:
    """与 conftest hub_client 相同的口令兜底链。"""
    if api_config.password:
        return
    fallback = ConfigRegistry(CONFIG_PATH, env="default")
    fallback.register(["ssh"], SshConfig, fixture_name="ssh_config")
    ssh_config = fallback.get("ssh_config")
    api_config.password = fetch_admin_password(ssh_config, api_config.namespace) or ""


def iter_strings(value: object) -> list[tuple[str, str]]:
    """(字段名, 字符串) 对，覆盖 JSON 数组与标量两种载体。"""
    out: list[tuple[str, str]] = []
    for field in ARRAY_FIELDS:
        items = value.get(field) if isinstance(value, dict) else None
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    out.append((field, item))
                elif isinstance(item, dict):
                    # 允许 {"name":..., "value":...} 形态的参数项
                    for k, v in item.items():
                        if isinstance(v, str):
                            out.append((f"{field}.{k}", v))
    for field in SCALAR_FIELDS:
        v = value.get(field) if isinstance(value, dict) else None
        if isinstance(v, str):
            out.append((field, v))
    return out


def scan_template(template: dict) -> dict:
    hits: dict[str, list[dict]] = {}
    for field, text in iter_strings(template):
        for name, pattern in PATTERNS.items():
            if pattern.search(text):
                hits.setdefault(name, []).append(
                    {"field": field, "snippet": text[:200]}
                )
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args()

    registry = ConfigRegistry(
        CONFIG_PATH, env=os.environ.get("TESTKIT_ENV") or "default"
    )
    registry.register(["api"], ApiConfig, fixture_name="api_config")
    registry.register(["common"], CommonConfig, fixture_name="common_config")
    api_config = registry.get("api_config")
    load_password(api_config)

    client = HubClient(api_config)
    client.login()

    pipelines = client.get("/pipelines") or []
    if isinstance(pipelines, dict):  # 分页包装兼容
        pipelines = pipelines.get("items") or pipelines.get("list") or []

    report: list[dict] = []
    counters = {name: 0 for name in PATTERNS}
    templates_total = 0

    for pipeline in pipelines:
        pid = pipeline.get("id")
        pname = pipeline.get("name", "?")
        stages = client.get(f"/pipelines/{pid}/stages") or []
        if isinstance(stages, dict):
            stages = stages.get("items") or stages.get("list") or []
        for stage in stages:
            sid = stage.get("id")
            templates = client.get(f"/stages/{sid}/tasks") or []
            if isinstance(templates, dict):
                templates = templates.get("items") or templates.get("list") or []
            for template in templates:
                templates_total += 1
                hits = scan_template(template)
                if not hits:
                    continue
                hit_names = sorted(hits)
                for name in hit_names:
                    counters[name] += 1
                report.append(
                    {
                        "pipeline": pname,
                        "pipelineId": str(pid),
                        "stage": stage.get("name", "?"),
                        "template": template.get("name", "?"),
                        "templateId": str(template.get("id", "?")),
                        "hits": hit_names,
                        "details": hits,
                    }
                )

    summary = {
        "pipelines": len(pipelines),
        "templates": templates_total,
        "templates_with_hits": len(report),
        "counters": counters,
        "verdict": (
            "快线（残留少）"
            if counters["shared_token"] <= 10
            else "慢线（残留多/需观测）"
        ),
        "entries": report,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"pipelines={summary['pipelines']} templates={templates_total} "
            f"templates_with_hits={len(report)}"
        )
        for name, count in counters.items():
            print(f"  {name}: {count}")
        print(f"verdict: {summary['verdict']}")
        for entry in report:
            print(
                f"\n[{entry['pipeline']}/{entry['stage']}] {entry['template']} "
                f"(id={entry['templateId']}) hits={entry['hits']}"
            )
            for name, items in entry["details"].items():
                for item in items:
                    print(f"  - {name} @ {item['field']}: {item['snippet']!r}")
    return 1 if counters["shared_token"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
