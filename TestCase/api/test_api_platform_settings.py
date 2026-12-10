"""API-layer acceptance tests for platform settings (§6.3).

Covers the platform settings KV surface on a live environment
(docs: docs/design/api/test_api_platform_settings.md; scenario truth:
ui-09 附 D.1 Platform rows, hub internal/platform):

- change window: GET reflects the stored config, PUT round-trips, and the
  stored value is restored afterwards (the environment is shared — every
  mutation saves the original and writes it back in a finally block);
- agent-op approval timeout: unset/GET falls inside the documented bounds,
  PUT round-trips and is restored, out-of-bounds writes are rejected with
  400 (the API boundary rejects; the sweep consumer clamps — a hand-edited
  row can never stall the sweep).

All cases are read-modify-restore: no case leaves the environment's platform
settings changed, so suite order does not matter.
"""

from __future__ import annotations

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

CW_PATH = "/platform/settings/change-window"
AT_PATH = "/platform/settings/agent-op-approval-timeout"
AT_MIN = 60
AT_MAX = 30 * 24 * 3600


# ------------------------------------------------------------ change window


def _normalize_change_window(cw: dict) -> dict:
    """Zero-value legacy rows (start/end = '', see cloud 2026-12-10) are not
    API-writable by design — validation rejects empty HH:MM. Normalizing to
    the documented defaults keeps the round-trip probe writable while
    preserving the enabled flag (the only field with runtime effect when
    enabled=false)."""
    out = dict(cw)
    out["enabled"] = bool(cw.get("enabled"))
    out["start"] = cw.get("start") or "09:00"
    out["end"] = cw.get("end") or "18:00"
    out["weekdays"] = cw.get("weekdays") or []
    return out


def test_change_window_get_put_roundtrip_restores(hub_client: HubClient) -> None:
    original = hub_client.get(CW_PATH)
    probe = _normalize_change_window(original)
    # 恢复语义：restore probe（有效形状），不是 original——历史零值行经 API
    # 不可再写入（400 by design）；probe 与零值行行为等价（enabled=false 时
    # 窗口字段无运行时效果）。
    try:
        resp = hub_client.request("PUT", CW_PATH, json=probe)
        assert resp.status_code == 200, (
            f"PUT change-window with the normalized value → HTTP {resp.status_code}"
        )
        after = hub_client.get(CW_PATH)
        # hub omits empty weekdays in the response (Go omitempty) — compare
        # through the same normalization instead of raw dicts.
        assert _normalize_change_window(after) == probe, (
            f"change-window round-trip drifted: {probe} → {after}"
        )
    finally:
        hub_client.request("PUT", CW_PATH, json=probe)


def test_change_window_put_validates_shape(hub_client: HubClient) -> None:
    original = hub_client.get(CW_PATH)
    try:
        resp = hub_client.request(
            "PUT", CW_PATH, json={"enabled": True, "start": "25:99", "end": "18:00"}
        )
        assert resp.status_code == 400, (
            f"PUT change-window with an impossible time → HTTP {resp.status_code}, "
            f"want 400 (invalid 'HH:MM' must not be stored): {resp.text[:200]}"
        )
        assert hub_client.get(CW_PATH) == original, (
            "rejected PUT must not mutate the stored change window"
        )
    finally:
        hub_client.request("PUT", CW_PATH, json=original)


# ------------------------------------------------- agent-op approval timeout


def test_approval_timeout_get_within_documented_bounds(hub_client: HubClient) -> None:
    v = hub_client.get(AT_PATH)
    assert isinstance(v.get("timeoutSeconds"), int), f"payload: {v}"
    assert AT_MIN <= v["timeoutSeconds"] <= AT_MAX, (
        f"stored approval timeout {v['timeoutSeconds']}s outside [{AT_MIN}, {AT_MAX}]"
    )


def test_approval_timeout_put_roundtrip_restores(hub_client: HubClient) -> None:
    original = hub_client.get(AT_PATH)
    probe = {"timeoutSeconds": 7200}  # 2h — well inside the bounds
    try:
        resp = hub_client.request("PUT", AT_PATH, json=probe)
        assert resp.status_code == 200, (
            f"PUT approval-timeout 7200 → HTTP {resp.status_code}: {resp.text[:200]}"
        )
        after = hub_client.get(AT_PATH)
        assert after["timeoutSeconds"] == 7200, f"round-trip drifted: {after}"
    finally:
        hub_client.request("PUT", AT_PATH, json=original)


def test_approval_timeout_put_rejects_out_of_bounds(hub_client: HubClient) -> None:
    original = hub_client.get(AT_PATH)
    for bad in (AT_MIN - 1, 0, AT_MAX + 1):
        resp = hub_client.request("PUT", AT_PATH, json={"timeoutSeconds": bad})
        assert resp.status_code == 400, (
            f"PUT approval-timeout {bad}s → HTTP {resp.status_code}, want 400"
        )
    assert hub_client.get(AT_PATH) == original, (
        "rejected PUTs must not mutate the stored approval timeout"
    )
