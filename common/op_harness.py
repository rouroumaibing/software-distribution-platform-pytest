"""Three-segment operation criterion: request, backend state, UI reflection."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

KINDS = {"S", "A", "B"}


@dataclass
class OperationEvidence:
    """Observed facts for one UI operation. ``ok`` is computed, never supplied."""

    case_id: str
    name: str
    kind: str = "S"
    request_ok: bool = False
    backend_changed: bool = False
    ui_reflected: bool = True
    js_errors: list[str] = field(default_factory=list)
    before: Any = None
    after: Any = None
    request: Any = None
    note: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown operation kind: {self.kind}")

    @property
    def ok(self) -> bool:
        return evaluate_operation(
            self.kind,
            self.request_ok,
            self.backend_changed,
            self.ui_reflected,
            self.js_errors,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.case_id,
            "name": self.name,
            "kind": self.kind,
            "segments": {
                "requestOk": self.request_ok,
                "backendChanged": self.backend_changed,
                "uiReflected": self.ui_reflected,
            },
            "ok": self.ok,
            "jsErrors": list(self.js_errors),
            "before": self.before,
            "after": self.after,
            "request": self.request,
            "note": self.note,
        }


def evaluate_operation(
    kind: str,
    request_ok: bool,
    backend_changed: bool,
    ui_reflected: bool = True,
    js_errors: Iterable[str] = (),
) -> bool:
    """Apply the S/A/B classification from UI-OPERATION-LOGIC-VERIFICATION.

    S: synchronous write. A: synchronous record plus asynchronous execution.
    B: broker-only; UI or database changes must never be used as proof.
    """
    errors = list(js_errors)
    if kind == "B":
        return bool(request_ok) and not errors
    if kind in {"S", "A"}:
        return bool(request_ok and backend_changed and ui_reflected) and not errors
    raise ValueError(f"unknown operation kind: {kind}")


def assert_operation(evidence: OperationEvidence) -> None:
    segments = evidence.as_dict()["segments"]
    assert evidence.ok, (
        f"{evidence.case_id} failed: kind={evidence.kind} "
        f"requestOk={segments['requestOk']} "
        f"backendChanged={segments['backendChanged']} "
        f"uiReflected={segments['uiReflected']} "
        f"jsErrors={len(evidence.js_errors)}"
    )
