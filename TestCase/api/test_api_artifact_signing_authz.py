"""Artifact signing authorization (#28/#29 runner-auth 收口): upload-url / storage-url.

Design truth: ``shared/runner-auth.md`` §4（授权矩阵）+ hub
``internal/artifact/handler/artifact.go`` / ``internal/artifact/service/artifact.go``
（#29-D：全局声明集桥已移除，签发必须携带 run 身份）。

Endpoint truth (verified against hub working tree 2026-12-15):
- ``POST /artifacts/upload-url`` body ``{"key": str, "runId": uuid}`` →
  200 ``{data: {url, expiresInSeconds}}``（默认 900s，``ARTIFACT_STORE_URL_EXPIRY``）；
- ``POST /artifacts/storage-url`` 同矩阵签 GET URL；
- 授权谓词（fail-closed）：必须携带 run 身份（per-run token 或 runId），
  key ∈ 该 run 声明集（resolved produces ∪ consumes）。无 run 身份 →
  403 ``ERR.11403006``（module 11 + HTTP 403 + seq 6），带迁移指引 reasons；
  key 越权 / run 不存在 → 403 ``ERR.11403005``（seq 5）。
- runId 非法字符串 → ``uuid.Parse`` 失败 → 400（无 errorCode）。
- 用户 JWT / 无身份的旧调用方 → 403，引导走 ``GET /artifacts/:id/download``。

环境前提：requires_cloud + hub_client 登录。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

# 403-coded authorize 拒绝的稳定 errorCode（KindArtifact module=11 + 403）
AUTHZ_ERROR_CODE = "ERR.11403005"        # seq 5: key 越权 / run 不存在
NO_RUN_IDENTITY_ERROR_CODE = "ERR.11403006"  # seq 6: 无 run 身份（#29-D 桥移除）

# runId 非法/未知用例使用的占位 key（不依赖任何模板声明）
SIGNING_NS = uuid.uuid4().hex[:8]
DECLARED_KEY_CONCRETE = (
    f"components/e2e-signing-{SIGNING_NS}/v0.0.1-e2e/authorized-artifact.tar.gz"
)

# expiresInSeconds 契约：默认 900s（runner-auth.md「15 分钟 PUT URL」），
# 可被 ARTIFACT_STORE_URL_EXPIRY 覆盖 —— 只钉上限合理性，不钉死 900。
EXPIRY_UPPER_BOUND = 3600


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


def _signing_post(hub_client: HubClient, path: str, payload: dict[str, Any]) -> Any:
    return hub_client.request("POST", path, json=payload)


# ------------------------------------------------------------ 用例


@pytest.mark.mutating
def test_upload_url_with_unknown_run_uuid_is_rejected(
    hub_client: HubClient,
) -> None:
    """runId 合法但 run 不存在：DeclaredKeys 报错 → 403-coded 拒签（seq 5）。

    run-scoped 分支不区分 run 不存在与 key 未声明，二者共用 ERR.11403005。
    """
    response = _signing_post(
        hub_client,
        "/artifacts/upload-url",
        {"key": DECLARED_KEY_CONCRETE, "runId": str(uuid.uuid4())},
    )
    assert response.status_code == 403, (
        f"unknown run UUID must be rejected with 403, got HTTP {response.status_code}"
    )
    assert response.json().get("errorCode") == AUTHZ_ERROR_CODE, (
        f"run-scoped rejection must carry {AUTHZ_ERROR_CODE}: {response.text[:200]}"
    )


@pytest.mark.mutating
def test_upload_url_with_malformed_run_id_is_400(
    hub_client: HubClient,
) -> None:
    """runId 非法字符串：uuid.Parse 失败 → 400（resolveRunScope 直拒）。"""
    response = _signing_post(
        hub_client,
        "/artifacts/upload-url",
        {"key": DECLARED_KEY_CONCRETE, "runId": "not-a-uuid"},
    )
    assert response.status_code == 400, (
        f"malformed runId must be 400, got HTTP {response.status_code} "
        f"(body: {response.text[:200]})"
    )


@pytest.mark.mutating
def test_upload_url_without_run_identity_is_403(
    hub_client: HubClient,
) -> None:
    """#29-D 桥移除：无 runId 的 upload-url 签发一律 403（不再回退全局声明集）。

    即便 key 看起来像已声明产物，无运行身份即拒绝；响应带自描述 errorCode
    ``ERR.11403006`` + 迁移指引 reasons（per-run token / download 端点）。
    """
    response = _signing_post(
        hub_client, "/artifacts/upload-url", {"key": DECLARED_KEY_CONCRETE}
    )
    assert response.status_code == 403, (
        f"signing without run identity must be 403, got HTTP {response.status_code} "
        f"(body: {response.text[:200]})"
    )
    body = response.json()
    assert body.get("errorCode") == NO_RUN_IDENTITY_ERROR_CODE, (
        f"errorCode must be {NO_RUN_IDENTITY_ERROR_CODE}: {body}"
    )
    reasons = body.get("reasons") or []
    assert reasons and any("SDP_RUN_TOKEN" in r or "download" in r for r in reasons), (
        f"403 must carry migration guidance: {body}"
    )


@pytest.mark.mutating
def test_storage_url_without_run_identity_is_403(
    hub_client: HubClient,
) -> None:
    """对称面：storage-url 无 runId 同样 403 + 自描述错误码。"""
    response = _signing_post(
        hub_client, "/artifacts/storage-url", {"key": DECLARED_KEY_CONCRETE}
    )
    assert response.status_code == 403, (
        f"storage-url without run identity must be 403, got HTTP {response.status_code} "
        f"(body: {response.text[:200]})"
    )
    body = response.json()
    assert body.get("errorCode") == NO_RUN_IDENTITY_ERROR_CODE, (
        f"errorCode must be {NO_RUN_IDENTITY_ERROR_CODE}: {body}"
    )
