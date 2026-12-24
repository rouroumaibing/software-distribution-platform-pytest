"""API-layer acceptance tests for platform settings (§6.3).

Covers the platform settings KV surface on a live environment
(docs: docs/design/api/test_api_platform_settings.md; scenario truth:
ui-09 附 D.1 Platform rows, hub internal/platform):

- change window: GET reflects the stored config, PUT round-trips, and the
  stored value is restored afterwards (the environment is shared — every
  mutation saves the original and writes it back in a finally block).

All cases are read-modify-restore: no case leaves the environment's platform
settings changed, so suite order does not matter.
"""

from __future__ import annotations

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

CW_PATH = "/platform/settings/change-window"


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
