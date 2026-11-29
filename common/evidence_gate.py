"""判据绑定：证据必须指向**当时的判据文件哈希**，而非仅写路径。

借鉴 in-toto attestation 的 ``subject[*].digest`` 纯哈希匹配与 SLSA provenance：
先出证据、后改判据（或产物）会让 digest 不匹配，这正是要防的攻击。
``ContractSuite.finish`` 只写 ``"criteria": "common/criteria.py"`` 路径不足以证明
证据对应哪版判据——本模块补上哈希与用例数绑定。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .criteria import CRITERIA, SUITES, assert_coverage


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@dataclass
class CriteriaBinding:
    """判据绑定快照；写入证据 manifest，验证时重算比对。"""

    path: str
    sha256: str
    case_count: int
    suites: dict[str, int]

    @classmethod
    def capture(cls, criteria_path: Path, relative_to: Path) -> CriteriaBinding:
        try:
            relative = str(Path(criteria_path).resolve().relative_to(Path(relative_to).resolve()))
        except ValueError:
            relative = str(Path(criteria_path))
        return cls(
            path=relative,
            sha256=sha256_file(criteria_path),
            case_count=len([c for c in CRITERIA.values() if not c.get("artifact")]),
            suites=dict(SUITES),
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_binding(manifest: dict[str, Any], criteria_root: Path) -> dict[str, Any]:
    """重算判据哈希并对照 manifest；返回可落盘的核验事实（不含 verdict）。"""
    binding = manifest.get("criteria_binding") or {}
    path = binding.get("path") or manifest.get("criteria")
    if not path:
        return {"verified": False, "reason": "no criteria binding in manifest"}
    target = Path(criteria_root) / path
    if not target.exists():
        return {"verified": False, "reason": f"criteria file missing: {path}"}
    actual = sha256_file(target)
    expected = binding.get("sha256")
    coverage = assert_coverage()
    return {
        "verified": bool(expected and actual == expected),
        "path": path,
        "expectedSha256": expected,
        "actualSha256": actual,
        "expectedCaseCount": binding.get("case_count"),
        "actualCaseCount": coverage["total"],
        "caseCountMatch": binding.get("case_count") == coverage["total"],
    }


def write_binding_receipt(
    manifest: dict[str, Any], criteria_root: Path, out_dir: Path
) -> Path:
    """把核验结果写进证据目录，供人审与外部检查器独立读取。"""
    receipt = verify_binding(manifest, criteria_root)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "criteria-binding.json"
    path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path
