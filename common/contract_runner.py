"""Single verdict gate for UI contracts.

Test code only produces observations. Any dict carrying an ``ok``/``spec``/verdict
field is rejected before it can reach the contract layer.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .criteria import CRITERIA, assert_contract, assert_coverage, verdict
from .evidence_gate import CriteriaBinding

FORBIDDEN_RESULT_KEYS = {"ok", "spec", "target", "positive", "forbidden", "reason"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def assert_observation(
    case_id: str, observation: Any, extra: dict[str, Any] | None = None
) -> None:
    """Reject observation payloads that try to smuggle in a verdict."""
    for label, payload in (("observation", observation), ("extra", extra)):
        if isinstance(payload, dict):
            for key in FORBIDDEN_RESULT_KEYS & payload.keys():
                raise ValueError(f"{case_id}: {label} contains verdict field {key}")


class ContractSuite:
    """Runtime counterpart of console/scripts/contract-runner.mjs::createSuite."""

    def __init__(
        self,
        suite: str,
        case_ids: list[str],
        out_dir: Path,
        stamp: str,
        base: str = "",
        auth: dict[str, Any] | None = None,
        log_file: str | None = None,
    ) -> None:
        self.suite = suite
        self.case_ids = list(case_ids)
        self.out_dir = Path(out_dir)
        self.stamp = stamp
        self.base = base
        self.auth = auth or {}
        self.log_file = log_file or f"{suite}.log"
        self.log: list[str] = []
        self.results: list[dict[str, Any]] = []
        self.coverage = assert_coverage()
        assert_contract(self.case_ids)

        registered = [
            case_id
            for case_id, criterion in CRITERIA.items()
            if criterion.get("suite") == suite and not criterion.get("artifact")
        ]
        missing = [case_id for case_id in registered if case_id not in self.case_ids]
        unknown = [case_id for case_id in self.case_ids if case_id not in registered]
        if missing:
            raise ValueError(f"{suite}: undeclared contract cases {missing}")
        if unknown:
            raise ValueError(f"{suite}: non-suite cases declared {unknown}")

    def say(self, message: str) -> None:
        line = f"[{_now()}] {message}"
        self.log.append(line)

    def _record(self, entry: dict[str, Any]) -> None:
        self.results.append(entry)
        if entry.get("skipped"):
            tag = "SKIP"
        elif entry.get("knownGap"):
            tag = "KNOWN-GAP"
        else:
            tag = "PASS" if entry.get("ok") else "FAIL"
        self.say(f"  {tag} {entry['id']} {entry.get('name', '')}")

    def run(
        self,
        case_id: str,
        name: str,
        observe: Callable[[], dict[str, Any]],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if case_id not in self.case_ids and not (
            CRITERIA.get(case_id, {}).get("artifact")
            and CRITERIA[case_id].get("suite") == self.suite
        ):
            raise ValueError(f"{self.suite}: {case_id} is not a declared case")
        assert_observation(case_id, extra)
        started = datetime.now(timezone.utc)
        try:
            raw = observe() or {}
            assert_observation(case_id, raw)
            result = verdict(case_id, raw)
            known_gap = bool(result["knownGap"]) and not result["ok"]
            entry = {
                "id": case_id,
                "name": name,
                "suite": self.suite,
                "ok": result["ok"],
                "skipped": False,
                "knownGap": known_gap,
                "ms": int((datetime.now(timezone.utc) - started).total_seconds() * 1000),
                "verdict": result,
                "observation": {
                    "url": raw.get("url"),
                    "injected": raw.get("injected"),
                    "text": str(raw.get("text") or "")[:600],
                    "apiCalls": (raw.get("apiCalls") or [])[:60],
                    "flags": raw.get("flags"),
                    "counts": raw.get("counts"),
                    "meta": raw.get("meta"),
                },
                "screenshot": raw.get("screenshot") or (extra or {}).get("screenshot"),
                **(extra or {}),
            }
            entry["ok"] = result["ok"]
        except Exception as exc:  # noqa: BLE001 - observation errors are evidence too
            entry = {
                "id": case_id,
                "name": name,
                "suite": self.suite,
                "ok": False,
                "skipped": False,
                "knownGap": False,
                "ms": int((datetime.now(timezone.utc) - started).total_seconds() * 1000),
                "error": str(exc),
            }
        self._record(entry)
        return entry

    def skip(self, case_id: str, name: str, reason: str) -> dict[str, Any]:
        entry = {
            "id": case_id,
            "name": name,
            "suite": self.suite,
            "ok": None,
            "skipped": True,
            "knownGap": False,
            "reason": reason,
            "ms": 0,
        }
        self._record(entry)
        return entry

    def finish(self, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "stamp": self.stamp,
            "suite": self.suite,
            "base": self.base,
            "auth": {**self.auth, "cookie": "redacted"} if self.auth else {},
            "criteria": "common/criteria.py",
            "criteria_binding": CriteriaBinding.capture(
                Path(__file__).with_name("criteria.py"), Path(__file__).parent.parent
            ).as_dict(),
            "runner": "common/contract_runner.py",
            "coverage": self.coverage,
            "declared": self.case_ids,
            "total": len(self.results),
            "passed": sum(1 for r in self.results if r["ok"]),
            "failed": sum(
                1
                for r in self.results
                if not r["ok"] and not r["skipped"] and not r["knownGap"]
            ),
            "skipped": sum(1 for r in self.results if r["skipped"]),
            "knownGaps": sum(1 for r in self.results if r["knownGap"]),
            "results": self.results,
            **(meta or {}),
        }
        (self.out_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        (self.out_dir / self.log_file).write_text("\n".join(self.log) + "\n", encoding="utf-8")
        self.say(
            f"{self.suite}: {manifest['passed']}/{manifest['total']} PASS, "
            f"failed={manifest['failed']}, skipped={manifest['skipped']}, "
            f"known-gap={manifest['knownGaps']}"
        )
        return manifest


def create_suite(**kwargs: Any) -> ContractSuite:
    """Compatibility alias for createSuite in the JavaScript runner."""
    return ContractSuite(**kwargs)
