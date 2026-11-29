"""轻量变异探针：验证测试命题能否捕获代码变异（不追求 mutation score）。

设计依据（Google TSE 2022，DOI 10.1109/TSE.2021.3107634）：
- 全量 mutation 不可行（85% mutant unproductive）；
- 只对**改动行**报告 finding，不为 trivial-equivalent mutant 写 change-detector 测试；
- 输出 finding 清单供评审，不做分数硬门禁（避免"虐杀"）。

探针本身是测试工具，不是被审产物；变异只在临时副本执行，不改源码。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

# 保守变异算子：只翻转让语义反转的符号/常量，避免等价 mutant 噪音。
# 符号不用 \b（= 非单词字符），改用前后非同类符号的负向断言。
MUTATIONS: tuple[tuple[str, str], ...] = (
    (r"(?<![=!<>])==(?!=)", "!="),
    (r"!=(?!=)", "=="),
    (r"\band\b", "or"),
    (r"\bor\b", "and"),
    (r"\bTrue\b", "False"),
    (r"\bFalse\b", "True"),
)


@dataclass
class Mutant:
    source: str
    line: int
    original: str
    replacement: str
    killed: bool = False


def generate_mutants(source: str, target_lines: set[int] | None = None) -> list[Mutant]:
    """为指定行（改动行）生成变异；未指定则全文件（仅用于自测）。"""
    mutants: list[Mutant] = []
    for lineno, text in enumerate(source.splitlines(), start=1):
        if target_lines is not None and lineno not in target_lines:
            continue
        for pattern, replacement in MUTATIONS:
            matches = list(re.finditer(pattern, text))
            if not matches:
                continue
            for match in matches[:2]:  # 每行每算子最多 2 个，控成本
                mutants.append(
                    Mutant(
                        source=text.strip(),
                        line=lineno,
                        original=match.group(0),
                        replacement=replacement.strip(),
                    )
                )
    return mutants


def write_findings_report(
    mutants: list[Mutant], out_dir: Path, *, module: str
) -> Path:
    """finding 报告：列出存活变异，供人判断是否需补测试；不是 PASS/FAIL 门禁。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    survivors = [m for m in mutants if not m.killed]
    payload = {
        "module": module,
        "generated": len(mutants),
        "killed": sum(1 for m in mutants if m.killed),
        "survived": len(survivors),
        "note": "findings for review, not a mutation-score gate",
        "survivors": [asdict(m) for m in survivors],
    }
    path = out_dir / "mutation-findings.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def changed_lines_from_diff(diff_text: str) -> set[int]:
    """从 unified diff 提取新增行号；无 diff 时返回空集（不做全量）。"""
    lines: set[int] = set()
    current = 0
    for line in diff_text.splitlines():
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            current = int(match.group(1)) if match else 0
        elif line.startswith("+") and not line.startswith("+++"):
            lines.add(current)
            current += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        elif current:
            current += 1
    return lines
