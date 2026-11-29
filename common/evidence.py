"""Evidence bundle writer: screenshots, manifests and logs with sha256 metadata."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass
class EvidenceWriter:
    root: Path
    stamp: str = field(default_factory=_stamp)

    def __post_init__(self) -> None:
        self.dir = Path(self.root) / self.stamp
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "screenshots").mkdir(parents=True, exist_ok=True)

    def write_json(self, name: str, payload: Any) -> Path:
        path = self.dir / name
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return path

    def write_text(self, name: str, content: str) -> Path:
        path = self.dir / name
        path.write_text(content, encoding="utf-8")
        return path

    def screenshot(
        self,
        page: Any,
        name: str,
        *,
        baseline: dict[str, Any] | None = None,
        stable: bool = False,
    ) -> dict[str, Any]:
        """Capture a screenshot and return its evidence metadata.

        ``baseline`` 传入 visual_baseline.DiffResult.as_fields() 时补全
        基线引用与 diff 指标；未比对时两者保持 None，不可冒充已判卷。
        """
        kwargs: dict[str, Any] = {"full_page": True}
        if stable:
            kwargs.update(animations="disabled", caret="hide")
        raw = page.screenshot(**kwargs)
        path = self.dir / "screenshots" / f"{name}.png"
        path.write_bytes(raw)
        meta: dict[str, Any] = {
            "path": str(path),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "scene": name,
            "referenceSha256": None,
            "confirmedBy": None,
            "diffMetric": None,
        }
        if baseline:
            meta.update(
                {
                    "referenceSha256": baseline.get("referenceSha256"),
                    "diffMetric": baseline.get("diffMetric"),
                }
            )
        return meta
