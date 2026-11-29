"""Flaky 治理静态门：检出"用睡眠/重跑掩盖不确定性"的写法。

依据（Google Testing Blog 2021 / Luo 2014 / Meta ASE'24）：
- 禁止任意 sleep、wait_for_timeout 作为同步手段（应等具体信号）；
- 禁止 rerun-to-green（掩盖 race，且 flaky 常是真 bug 信号）；
- 误报需书面理由（allowlist 带 reason），不允许静默豁免。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

FORBIDDEN_PATTERNS: tuple[tuple[str, str], ...] = (
    ("time.sleep(", "fixed sleep"),
    ("wait_for_timeout(", "fixed timeout wait"),
    ("pytest.mark.flaky", "flaky rerun marker"),
    ("rerunfailures", "rerun plugin"),
    ("--reruns", "rerun flag"),
)
ALLOW_MARKER = "flaky-guard-allow:"


@dataclass
class FlakyFinding:
    path: str
    line: int
    pattern: str
    text: str


def scan_paths(paths: list[Path], allowlist: dict[str, str] | None = None) -> list[FlakyFinding]:
    """扫描测试路径；allowlist 是 path:line -> 书面理由，缺理由不豁免。"""
    allowlist = allowlist or {}
    findings: list[FlakyFinding] = []
    for path in paths:
        if not path.exists():
            continue
        for lineno, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = text.strip()
            if stripped.startswith("#"):
                continue  # 注释里的说明不算用法
            key = f"{path}:{lineno}"
            if allowlist.get(key):
                continue
            # 行内显式理由豁免：必须带文字，空理由不生效。
            if ALLOW_MARKER in text and text.split(ALLOW_MARKER, 1)[1].strip():
                continue
            for token, label in FORBIDDEN_PATTERNS:
                if token in text:
                    findings.append(
                        FlakyFinding(str(path), lineno, label, stripped[:120])
                    )
    return findings


def report(findings: list[FlakyFinding]) -> dict[str, Any]:
    """只产出事实，不含 verdict；判定交给测试断言。"""
    return {
        "findings": [
            {"path": f.path, "line": f.line, "pattern": f.pattern, "text": f.text}
            for f in findings
        ],
        "count": len(findings),
    }
