#!/usr/bin/env python3
"""测试用例命名 lint gate（CASE-DESIGN §命名约定的机械执行）。

只报告、不改文件。规则分三级：
- 硬失败（exit 1）：非 ASCII / 非 snake_case token、双下划线、长度 >72、
  同名内 `and` 出现 >=2 次（多断言信号，应拆分或参数化）、命中模糊词黑名单。
- 警告（exit 0）：长度 >50（CASE-DESIGN「50 即信号」）、函数名以模块特征段
  为前缀（与文件名重复）、结尾 token 不含动词词表动词。
- 基线豁免：scripts/check_test_naming/test_naming_baseline.txt 登记的存量硬违规逐条放行，
  供烧名进度跟踪；文件不存在视为空基线（新仓直接全严）。

用法：
  python3 scripts/check_test_naming/check_test_naming.py              # 全量检查
  python3 scripts/check_test_naming/check_test_naming.py --emit-baseline
      # 把当前全部硬违规打印成基线行（供人工审核后写入 baseline 文件）
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TEST_ROOT = REPO_ROOT / "TestCase"
BASELINE_PATH = Path(__file__).resolve().parent / "test_naming_baseline.txt"

# 模糊词黑名单（token 级精确匹配，不做子串）：名字出现即判空洞。
VAGUE_TOKENS = {
    "green", "works", "ok", "okay", "good", "correct", "correctly",
    "proper", "properly", "fine", "simple", "basic", "stuff", "thing",
    "things", "right", "nice", "valid_ok",
}

# CASE-DESIGN §动词词表 + 常见预期动词的结尾探测（警告级，不失败）。
VERB_SUFFIXES = (
    "connects", "creates", "loads", "persists", "pushes", "converges",
    "raises", "rejects", "fails", "refuses", "falls_back_to", "retries",
    "skips", "succeed", "succeeds", "succeeded", "returns", "reaches",
    "becomes", "become", "lands", "consumes", "exposes", "offers",
    "waits", "resumes", "recovers", "propagates", "restores", "cancels",
    "starts", "joins", "ready", "drifts", "changed", "changes",
    "visible", "blocked", "rejected", "accepted", "empty", "present",
    "active", "terminal", "deleted", "registered", "fired", "evaluated",
    "scraped", "ingests", "releases", "marks", "marked", "marked_failed",
    "takeover", "redirect", "occupancy", "advances", "drains", "fills",
    "detects", "reports", "prints", "writes", "cleans", "checks",
    "identical", "restored", "upgraded", "reconciles", "gates",
)

HARD_MAX_LEN = 72
WARN_MAX_LEN = 50
SNAKE_RE = re.compile(r"^test_[a-z0-9_]+$")


def load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    return {
        line.strip()
        for line in BASELINE_PATH.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def iter_test_functions(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text())
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            out.append((node.name, node.lineno))
    return out


def check_name(name: str) -> tuple[list[str], list[str]]:
    """返回 (硬违规, 警告)。"""
    hard: list[str] = []
    warn: list[str] = []
    if not SNAKE_RE.match(name):
        hard.append("not-snake-case-ascii")
        return hard, warn  # 形态不合法时其余规则不可解析
    if "__" in name:
        hard.append("double-underscore")
    if len(name) > HARD_MAX_LEN:
        hard.append(f"length>{HARD_MAX_LEN}")
    elif len(name) > WARN_MAX_LEN:
        warn.append(f"length>{WARN_MAX_LEN}-signal")
    if len(re.findall(r"_and_|_and$|^and_", name)) >= 2:
        hard.append("and-count>=2-split-or-parametrize")
    tokens = set(name.split("_"))
    vague = sorted(tokens & VAGUE_TOKENS)
    if vague:
        hard.append(f"vague-token:{','.join(vague)}")
    if not any(name.endswith(v) or f"_{v}_" in name for v in VERB_SUFFIXES):
        warn.append("no-verb-from-whitelist")
    return hard, warn


def module_prefix_redundancy(path: Path, name: str) -> str | None:
    """函数名是否以「去层前缀后的模块特征段」开头（与文件名重复，警告级）。

    层前缀 = 文件名首段（test_ssh_ / test_api_ / test_ui_）之后的部分；
    全链路场景模块（如 test_ssh_deploy_sdp.py 的 test_deploy_sdp_database_*）
    属 CASE-DESIGN 允许形态，因此仅警告不失败。
    """
    stem = path.stem  # e.g. test_ssh_deploy_sdp
    parts = stem.split("_", 1)
    distinctive = parts[1] if len(parts) > 1 else stem  # deploy_sdp
    return distinctive if name.startswith(f"test_{distinctive}") else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--emit-baseline", action="store_true",
        help="打印当前全部硬违规为基线行，供人工审核后写入 baseline",
    )
    args = parser.parse_args()

    if not TEST_ROOT.is_dir():
        print(f"TestCase/ not found at {TEST_ROOT}", file=sys.stderr)
        return 2

    baseline = load_baseline()
    hard_rows: list[str] = []
    warn_rows: list[tuple[str, str]] = []

    for path in sorted(TEST_ROOT.rglob("test_*.py")):
        for name, lineno in iter_test_functions(path):
            rel = path.relative_to(REPO_ROOT)
            key = f"{rel}::{name}"
            hard, warn = check_name(name)
            redundancy = module_prefix_redundancy(path, name)
            if redundancy:
                warn.append(f"prefix-redundant:{redundancy}")
            if hard:
                if args.emit_baseline:
                    hard_rows.append(key)
                elif key not in baseline:
                    hard_rows.append(f"{key}  [{'; '.join(hard)}]")
            for w in warn:
                warn_rows.append((key, w))

    if args.emit_baseline:
        for row in hard_rows:
            print(row)
        print(f"# total hard violations: {len(hard_rows)}", file=sys.stderr)
        return 0

    if hard_rows:
        print(f"HARD VIOLATIONS ({len(hard_rows)}; "
              f"exempted {len(baseline)} baseline rows):")
        for row in hard_rows:
            print(f"  {row}")
    if warn_rows:
        print(f"\nWARNINGS ({len(warn_rows)}, non-blocking):")
        for key, w in warn_rows:
            print(f"  {key}  [{w}]")
    if not hard_rows:
        print("naming lint OK")
    return 1 if hard_rows else 0


if __name__ == "__main__":
    sys.exit(main())
