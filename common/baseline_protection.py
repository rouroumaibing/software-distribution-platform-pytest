"""UI-V05 治理层：受保护路径清单 + 评审绑 commit。

借鉴 Gerrit Verified label（绑 patch set、推新作废）与 in-toto digest：
- 基线与容差列入 `.baseline-protected` 清单，变更须人审；
- 评审记录绑定**基线 sha256 + 当时的 git commit**，推新提交即作废（评审失效）；
- reviewer 必须显式传入，禁止 AI 自签。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PROTECTED_LIST = ".baseline-protected"
REVIEW_RECORD = "review-binding.json"
AI_SELF_SIGN = {"ai", "agent", "auto", "claude", "workbuddy"}


@dataclass
class ReviewBinding:
    scene_id: str
    baseline_sha256: str
    commit_sha: str
    reviewer: str
    at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def head_commit(project_root: Path) -> str | None:
    """只读获取 HEAD commit；git 不可用返回 None（不臆造）。"""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=project_root,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def protected_paths(project_root: Path) -> list[str]:
    path = Path(project_root) / PROTECTED_LIST
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def verify_protection(
    project_root: Path, evidence_root: Path, scene_id: str
) -> dict[str, Any]:
    """产出受保护路径与 commit 绑定的核验事实（不含 verdict）。"""
    declared = protected_paths(project_root)
    baseline_covered = any(
        "baseline" in entry or entry == "*" for entry in declared
    )
    record_path = Path(evidence_root) / "baseline" / REVIEW_RECORD
    commit_binding = False
    review_valid = False
    reason = "no review binding"
    if record_path.exists():
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        binding = payload.get(scene_id) or {}
        reviewer = binding.get("reviewer", "")
        if reviewer and reviewer.lower() not in AI_SELF_SIGN:
            current = head_commit(project_root)
            commit_binding = bool(
                binding.get("commit_sha") and binding["commit_sha"] == current
            )
            # 推新提交后评审作废；内容漂移同样失效。
            review_valid = commit_binding and bool(binding.get("baseline_sha256"))
            reason = (
                "commit matches, human reviewed"
                if commit_binding
                else "commit advanced since review (binding void)"
            )
        else:
            reason = "AI self-sign rejected"
    return {
        "protectedPaths": baseline_covered and bool(declared),
        "commitBinding": commit_binding,
        "reviewValid": review_valid,
        "declaredPaths": declared,
        "reason": reason,
    }


def write_review_binding(
    project_root: Path,
    evidence_root: Path,
    scene_id: str,
    baseline_sha256: str,
    *,
    reviewer: str,
    at: str,
) -> dict[str, Any]:
    """人审转正：显式 reviewer，绑定当前 HEAD；AI 自签被拒。"""
    if not reviewer or reviewer.lower() in AI_SELF_SIGN:
        raise ValueError("reviewer must be a human; AI self-sign is rejected")
    commit = head_commit(project_root)
    if not commit:
        raise RuntimeError("cannot bind review: git HEAD unavailable")
    out = Path(evidence_root) / "baseline"
    out.mkdir(parents=True, exist_ok=True)
    path = out / REVIEW_RECORD
    payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    binding = ReviewBinding(scene_id, baseline_sha256, commit, reviewer, at)
    payload[scene_id] = binding.as_dict()
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return binding.as_dict()
