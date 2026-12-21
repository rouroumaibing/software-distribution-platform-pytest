"""组件环境配置（每环境一份 values 文档）契约：hub #74。

覆盖 ``/components/:id/env-configs/:envId`` 的 save → get → versions → diff
全链、同值去重（jsonb 语义比对，sqlite 测不出、只能钉真栈）、secretRefs
落库、unknown key 拒绝（400 + ``ERR.05400004``）。

去重是本文件的核心：hub 曾用字节串比对 jsonb 列，PG 回读重排键序并加
空格后永不命中，同一 body 连存产出多个空版本。这里在真栈上把它钉死。
"""

from __future__ import annotations

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

UNKNOWN_KEY_ERROR_CODE = "ERR.05400004"


def _base(component_id: str, env_id: str) -> str:
    return f"/components/{component_id}/env-configs/{env_id}"


@pytest.mark.mutating
def test_save_get_versions_diff_round_trip(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """save 返回生效视图；versions 列出该版；diff 对同版 identical=true。"""
    cid, eid = e2e_component["id"], e2e_environment["id"]
    body = {"overrides": {"replicaCount": 2, "image": {"tag": "e2e-1"}}}

    saved = hub_client.update(_base(cid, eid), body)
    version = saved.get("version")
    assert isinstance(version, int) and version >= 1, f"save must return a version: {saved}"
    assert saved.get("overrides") == body["overrides"], (
        f"overrides echoed back: {saved.get('overrides')}"
    )

    got = hub_client.get(_base(cid, eid))
    assert got.get("version") == version, (got.get("version"), version)
    assert got.get("merged", {}).get("replicaCount") == 2, got.get("merged")

    versions = hub_client.get(f"{_base(cid, eid)}/versions")
    rows = versions if isinstance(versions, list) else (versions.get("items") or [])
    assert any(r.get("version") == version for r in rows), [r.get("version") for r in rows]
    top = rows[-1] if rows else {}
    for field in ("overrides", "baseChartValues", "secretRefs"):
        assert field in top, f"versions rows must carry {field} (console drawer reads it)"

    diff = hub_client.get(f"{_base(cid, eid)}/diff", params={"from": version, "to": version})
    assert diff.get("identical") is True, diff
    assert diff.get("keys") in ([], None), diff.get("keys")
    assert set(diff.get("summary", {})) == {"added", "removed", "modified"}


@pytest.mark.mutating
def test_same_body_does_not_create_a_new_version(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """同一 overrides 连存两次 → 版本不变；变更 → +1。jsonb 语义去重。"""
    cid, eid = e2e_component["id"], e2e_environment["id"]
    before = hub_client.get(_base(cid, eid))
    v0 = int(before.get("version") or 0)

    body = {"overrides": {"image": {"tag": "dedup-probe"}, "replicaCount": 3}}
    first = hub_client.update(_base(cid, eid), body)
    second = hub_client.update(_base(cid, eid), body)
    assert first.get("version") == second.get("version"), (
        f"identical body must be a no-op: v{first.get('version')} -> v{second.get('version')}"
    )
    assert first.get("version") == v0 + 1, (first.get("version"), v0)

    changed = hub_client.update(_base(cid, eid), {"overrides": {"image": {"tag": "dedup-probe"}, "replicaCount": 4}})
    assert changed.get("version") == first.get("version") + 1, (
        f"a real change must bump the version: {changed.get('version')} after {first.get('version')}"
    )

    diff = hub_client.get(
        f"{_base(cid, eid)}/diff",
        params={"from": first.get("version"), "to": changed.get("version")},
    )
    assert diff.get("identical") is False
    keys = {k.get("key"): k for k in diff.get("keys") or []}
    assert "replicaCount" in keys, keys
    # wire 字段名是 from / to（hub Go 字段 FromValue/ToValue 的 json tag）。
    assert keys["replicaCount"].get("from") == "3", keys["replicaCount"]
    assert keys["replicaCount"].get("to") == "4", keys["replicaCount"]


@pytest.mark.mutating
def test_secret_refs_persist_without_plaintext(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """secretRefs 随版本落库；生效视图只回引用，不回明文。

    连同 overrides 一起变更是为了避开同值去重：只改 secretRefs、overrides
    与上一版相同时，hub 判定为同文档（secretRefs 参与去重比对），不会新建版本。
    """
    cid, eid = e2e_component["id"], e2e_environment["id"]
    ref = {"db.password": {"ref": "cred-e2e", "secret": "db-creds", "key": "password"}}
    saved = hub_client.update(
        _base(cid, eid), {"overrides": {"replicaCount": 7}, "secretRefs": ref}
    )

    assert saved.get("secretRefs") == ref, saved.get("secretRefs")
    assert "password" not in str(saved.get("merged")), "secret values must not be merged into the values document"
    versions = hub_client.get(f"{_base(cid, eid)}/versions")
    rows = versions if isinstance(versions, list) else (versions.get("items") or [])
    by_version = {r.get("version"): r for r in rows}
    assert (by_version.get(saved.get("version"), {}).get("secretRefs") or {}) == ref, (
        saved.get("version"),
        by_version.get(saved.get("version"), {}).get("secretRefs"),
    )


@pytest.mark.mutating
def test_unknown_key_is_rejected_once_chart_exists(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """白名单以组件当前 chart 默认值为基准。

    组件从未 Build 时 chart 为空，hub 跳过白名单（没有基准可判「未知」），
    任何键都放行——这是首次 Build 前能保存配置的前提。有 chart 之后，
    不在 values.yaml 中的键 → 400 + ``ERR.05400004``，且不落新版本。
    本用例在真栈上只能覆盖前半段（造 chart 需要一次真实 Build run，
    由 #74 的 Build 冒烟负责）；后半段由 hub 单测
    ``TestSave_RejectsUnknownKeysWithReasons`` 钉死。
    """
    cid, eid = e2e_component["id"], e2e_environment["id"]
    chart = hub_client.get(f"/components/{cid}/chart-values")
    if not (chart.get("values") or {}):
        response = hub_client.request(
            "PUT", _base(cid, eid), json={"overrides": {"__not_in_chart__": {"x": 1}}}
        )
        assert response.status_code == 200, (
            f"no chart yet: keys must be accepted, got {response.status_code}: {response.text}"
        )
        return

    before = hub_client.get(_base(cid, eid))
    v0 = int(before.get("version") or 0)
    response = hub_client.request(
        "PUT", _base(cid, eid), json={"overrides": {"__not_in_chart__": {"x": 1}}}
    )
    assert response.status_code == 400, (
        f"want 400 for unknown key, got {response.status_code}: {response.text}"
    )
    body = response.json()
    assert str(body.get("errorCode", "")) == UNKNOWN_KEY_ERROR_CODE, body
    after = hub_client.get(_base(cid, eid))
    assert int(after.get("version") or 0) == v0, "rejected save must not create a version"


@pytest.mark.mutating
def test_missing_version_is_404(
    hub_client: HubClient, e2e_component: dict, e2e_environment: dict
) -> None:
    """单版端点对不存在的版本返回 404（抽屉依赖它区分「无此版」与空文档）。"""
    cid, eid = e2e_component["id"], e2e_environment["id"]
    response = hub_client.request("GET", f"{_base(cid, eid)}/versions/999999")
    assert response.status_code == 404, (response.status_code, response.text)
