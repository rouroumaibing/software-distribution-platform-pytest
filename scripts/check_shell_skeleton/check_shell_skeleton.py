#!/usr/bin/env python3
"""Shell 脚本骨架 lint gate（scripts/ 下带 flag 解析的运维脚本）。

只报告、不改文件。背景：仓内 13 个运维脚本各自复制了一份
``while [[ $# -gt 0 ]]; case $1 in --flag) VAR=...`` 解析骨架，但没有任何东西
保证它们同构——下次有人加 ``--help`` 或改错误处理就会漂移。它们是逐文件
scp 到远端的部署制品（12/13 有上传契约），抽 ``source`` 共享库会把每个
上传点变成契约变更，因此改为把不变量钉成 gate。

硬失败（exit 1）：
- S1 顶层 ``set -`` 必须同时含 ``e`` 和 ``u``（``pipefail`` 不强制：部分脚本
  有意依赖「管道只看最后一项」的宽松语义做降级，见 backup.sh resolve_pod）。
- S2 必须定义 ``usage()``。
- S3 参数解析循环（``while [[ $# -gt 0 ]]``）的 ``case`` 必须同时含
  ``--help|-h`` 分支和 ``*)`` 兜底分支。
- S4 flag 取值必须用 ``${2:?…}``（缺值即友好报错），不允许裸 ``"$2"``
  （``set -u`` 下只会得到一句 unbound variable，不指向哪个 flag）。
- S5 ``command -v X`` 依赖检查的失败输出必须到 ``>&2``。

告警（exit 0）：``set -x`` 进仓（调试输出会泄漏到生产日志）。

适用范围：scripts/ 下所有含 ``while [[ $# -gt 0 ]]`` 解析循环的 .sh，
``_common.sh`` 等被 source 的库不在其列。

用法：
    python3 scripts/check_shell_skeleton/check_shell_skeleton.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_ROOT = REPO_ROOT / "scripts"

PARSE_LOOP_RE = re.compile(r"^\s*while \[\[ \$# -gt 0 \]\]", re.MULTILINE)
SET_RE = re.compile(r"^set -([a-z]+)(?:\s+pipefail)?\s*$", re.MULTILINE)
USAGE_RE = re.compile(r"^usage\(\)\s*\{", re.MULTILINE)
# Matches `-h|--help)`, `--help|-h)`, `--help)` and `-h)` case branches.
HELP_RE = re.compile(r"^\s+(?:-h(?:\|--help)?|--help(?:\|-h)?)\)", re.MULTILINE)
CATCHALL_RE = re.compile(r"^\s+\*\)", re.MULTILINE)
BARE_VALUE_RE = re.compile(
    r'^([ \t]+--[a-z0-9-]+\))[ \t]+[A-Za-z_][A-Za-z0-9_]*="\$2"', re.MULTILINE
)
# Multi-line variant: `--flag)\n    VAR="$2"\n    shift`
BARE_VALUE_MULTILINE_RE = re.compile(
    r'^([ \t]+--[a-z0-9-]+\)[ \t]*\n[ \t]+[A-Za-z_][A-Za-z0-9_]*="\$2")', re.MULTILINE
)
CMDV_RE = re.compile(r"command -v [^\n|]+(\|\|[^;\n]*)", re.MULTILINE)


def find_targets() -> list[Path]:
    return sorted(
        p
        for p in SCRIPTS_ROOT.rglob("*.sh")
        if not p.name.startswith("_")
        and PARSE_LOOP_RE.search(p.read_text(encoding="utf-8"))
    )


def check_script(path: Path) -> tuple[list[str], list[str]]:
    rel = path.relative_to(REPO_ROOT)
    text = path.read_text(encoding="utf-8")
    hard: list[str] = []
    warn: list[str] = []

    m = SET_RE.search(text)
    if not m:
        hard.append(f"{rel}: S1 no top-level `set -` line")
    else:
        flags = m.group(1)
        if "e" not in flags:
            hard.append(f"{rel}: S1 `set -{flags}` lacks -e")
        if "u" not in flags:
            hard.append(f"{rel}: S1 `set -{flags}` lacks -u")
        if "x" in flags:
            warn.append(f"{rel}: W1 `set -x` committed (debug trace leaks to logs)")

    if not USAGE_RE.search(text):
        hard.append(f"{rel}: S2 no `usage()` function")

    if not HELP_RE.search(text):
        hard.append(f"{rel}: S3 parser has no `--help|-h)` branch")
    if not CATCHALL_RE.search(text):
        hard.append(f"{rel}: S3 parser has no `*)` catch-all branch")

    for bm in BARE_VALUE_RE.finditer(text):
        lineno = text.count("\n", 0, bm.start()) + 1
        hard.append(
            f'{rel}:{lineno}: S4 {bm.group(1).strip()} reads bare "$2"; use `${{2:?--flag 缺值}}`'
        )
    for bm in BARE_VALUE_MULTILINE_RE.finditer(text):
        lineno = text.count("\n", 0, bm.start()) + 1
        flag = bm.group(1).split(")")[0].strip()
        hard.append(
            f'{rel}:{lineno}: S4 {flag}) reads bare "$2" (multi-line form); '
            f'use `{flag}) VAR="${{2:?{flag} 缺值}}"; shift 2 ;;`'
        )

    for cm in CMDV_RE.finditer(text):
        clause = cm.group(1)
        # Only a dependency check (the `||` branch exits) is in scope; probes like
        # `command -v x >/dev/null && ...` or `if command -v x` are not checks.
        if "exit" not in clause:
            continue
        if ">&2" not in clause:
            lineno = text.count("\n", 0, cm.start()) + 1
            hard.append(
                f"{rel}:{lineno}: S5 `command -v` failure message not redirected to >&2"
            )

    return hard, warn


def main() -> int:
    targets = find_targets()
    if not targets:
        print(
            f"no shell scripts with a flag parser under {SCRIPTS_ROOT}", file=sys.stderr
        )
        return 0

    hard_all: list[str] = []
    warn_all: list[str] = []
    for path in targets:
        hard, warn = check_script(path)
        hard_all.extend(hard)
        warn_all.extend(warn)

    print(f"shell skeleton lint: {len(targets)} scripts with a flag parser")
    if warn_all:
        print(f"\nWARNINGS ({len(warn_all)}, non-blocking):")
        for w in warn_all:
            print(f"  {w}")
    if hard_all:
        print(f"\nHARD VIOLATIONS ({len(hard_all)}):")
        for h in hard_all:
            print(f"  {h}")
        return 1
    print("shell skeleton lint OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
