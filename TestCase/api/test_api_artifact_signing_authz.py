"""Artifact signing authorization (#28 runner-auth 收口): upload-url / storage-url.

Design truth: ``shared/runner-auth.md`` §4（授权矩阵）+ hub
``internal/artifact/handler/artifact.go`` / ``internal/artifact/service/artifact.go``
（#28 working tree，含 authorizeKey / resolveRunScope / ListAll 全局桥）。

Endpoint truth (verified against hub working tree 2026-12-15):
- ``POST /artifacts/upload-url`` body ``{"key": str, "runId": uuid?}`` →
  200 ``{data: {url, expiresInSeconds}}``（默认 900s，``ARTIFACT_STORE_URL_EXPIRY``；
  桥接路径额外带 ``deprecated``/``errorCode``/``message`` 弃用信号，#29-W）；
- ``POST /artifacts/storage-url`` 同矩阵签 GET URL；
- 授权谓词：runId 有效 → key ∈ 该 run 声明集（resolved produces ∪ consumes）；
  无 runId → key ∈ 全体任务模板声明集（``${PARAM}`` 占位符按段通配匹配，
  每段 ``[^/]+``）；都不匹配 → service 层 403-coded APIError
  ``ERR.11403005``（module 11 + HTTP 403 + seq 5）。
- **传输层状态码注意**：handler 把 authorizeKey 失败经
  ``common.Fail(c, http.StatusBadRequest, err)`` 返回 —— 即服务层语义是 403
  （errorCode 的中间三段），HTTP 传输层当前是 400。用例按
  ``status in (400, 403)`` 断言并钉住 errorCode，handler 改投真 403 时仍然绿。
- runId 非法字符串 → ``uuid.Parse`` 失败 → 400（无 errorCode）；
  runId 是合法 UUID 但 run 不存在 → DeclaredKeys 报错 → 同 ERR.11403005 桶
  （400/403 传输层，非 500）。
- 正例声明集来源：本文件 module fixture 自建 pipeline + stage + task 模板，
  task create 绑定整个 ``PipelineTaskTemplate``（含 ``produces`` jsonb 列，
  migrations/0001），不经种子数据 —— 仓内种子 SQL 只建表不插 produces 行。

环境前提：requires_cloud + hub_client 登录；hub 未配置制品存储时正例签发
503（storage.ErrNotConfigured）→ 用例显式 SKIP 而非假失败。
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from common.clients import HubClient

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

# 403-coded authorize 拒绝的稳定 errorCode（KindArtifact module=11 + 403 + seq 5）
AUTHZ_ERROR_CODE = "ERR.11403005"

# 桥接路径弃用信号（#29-W）：签发成功 200 响应体的自描述 errorCode
# （KindArtifact module=11 + HTTP 200 桶 + seq 1）
DEPRECATED_SIGNING_ERROR_CODE = "ERR.11200001"

# 越权 key：随机中段保证不可能命中任何已声明模板的 ${PARAM} 段通配
UNAUTHORIZED_KEY = (
    f"components/pytest-unauthorized-{uuid.uuid4().hex[:8]}/should-403/leak.tar.gz"
)

# 正例声明集：module 级自建任务模板的 produces 声明（${VERSION} 段通配）
SIGNING_NS = uuid.uuid4().hex[:8]
DECLARED_KEY_PATTERN = (
    f"components/e2e-signing-{SIGNING_NS}/" + "${VERSION}/authorized-artifact.tar.gz"
)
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


# ------------------------------------------------------------ 资源夹具


@pytest.fixture(scope="module")
def signing_pipeline(hub_client: HubClient, e2e_component: dict) -> Iterator[dict]:
    """#28 专用声明流水线（kind=build）；与共享链 e2e_pipeline 互不干扰。"""
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": e2e_component["id"],
            "name": f"E2E制品签发声明流水线{int(time.time())}",
            "kind": "build",
        },
    )
    assert pipe.get("id"), "signing pipeline create returned no data.id"
    try:
        yield pipe
    finally:
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] signing pipeline delete tolerated failure: {exc}")


@pytest.fixture(scope="module")
def signing_declared_task(
    hub_client: HubClient, signing_pipeline: dict
) -> Iterator[dict[str, Any]]:
    """stage + 带 produces 声明的任务模板：全局桥声明集因此包含本 key 模式。

    task create 绑定整个 PipelineTaskTemplate，``produces`` 直接落 jsonb 列；
    全局桥每次签发实时 ListAll 扫描（无缓存），模板存在即生效。
    """
    stage = hub_client.create(
        f"/pipelines/{signing_pipeline['id']}/stages",
        {"name": "signing-stage", "sequence": 1},
    )
    assert stage.get("id"), "signing stage create returned no data.id"
    task = hub_client.create(
        f"/stages/{stage['id']}/tasks",
        {
            "name": "signing-declare",
            "type": "Build",
            "image": "busybox",
            "command": ["echo"],
            "args": ["signing-declare"],
            "displayOrder": 1,
            "produces": [DECLARED_KEY_PATTERN],
        },
    )
    assert task.get("id"), "signing task create returned no data.id"
    try:
        yield {"task": task, "stage": stage}
    finally:
        for path in (f"/tasks/{task['id']}", f"/stages/{stage['id']}"):
            try:
                hub_client.delete(path)
            except RuntimeError as exc:
                print(f"[cleanup] {path} delete tolerated failure: {exc}")


# ------------------------------------------------------------ 用例


@pytest.mark.mutating
def test_upload_url_rejects_key_outside_every_declared_set(
    hub_client: HubClient,
) -> None:
    """runner-auth.md §4：key 不在任何声明集 → 拒绝签发（403 语义）。

    传输层现状：handler 把 403-coded APIError 经 Bad Request 返回（400）；
    断言钉住 (400, 403) 双态与稳定 errorCode ERR.11403005，handler 改投
    真 403 时无需改用例。
    """
    response = _signing_post(
        hub_client, "/artifacts/upload-url", {"key": UNAUTHORIZED_KEY}
    )
    assert response.status_code in (400, 403), (
        f"undeclared key must be rejected with 400/403, got "
        f"HTTP {response.status_code} (body: {response.text[:200]})"
    )
    payload = response.json() or {}
    assert payload.get("errorCode") == AUTHZ_ERROR_CODE, (
        f"authorize rejection missing stable errorCode {AUTHZ_ERROR_CODE}: {payload}"
    )


@pytest.mark.mutating
def test_storage_url_rejects_key_outside_every_declared_set(
    hub_client: HubClient,
) -> None:
    """storage-url 与 upload-url 同矩阵（§4）：越权 key 签 GET URL 同样拒绝。"""
    response = _signing_post(
        hub_client, "/artifacts/storage-url", {"key": UNAUTHORIZED_KEY}
    )
    assert response.status_code in (400, 403), (
        f"storage-url undeclared key must be rejected with 400/403, got "
        f"HTTP {response.status_code} (body: {response.text[:200]})"
    )
    payload = response.json() or {}
    assert payload.get("errorCode") == AUTHZ_ERROR_CODE, (
        f"storage-url authorize rejection missing {AUTHZ_ERROR_CODE}: {payload}"
    )


@pytest.mark.mutating
def test_upload_url_with_unknown_run_uuid_is_rejected(
    hub_client: HubClient,
) -> None:
    """runId 是合法 UUID 但 run 不存在：DeclaredKeys 报错 → 拒签（非 200 非 500）。

    brief 预期为 403/404；实现把 run 缺失也归并进 403-coded 拒签桶
    （authorizeKey 不区分 run 不存在与 key 未声明），传输层 400。
    """
    response = _signing_post(
        hub_client,
        "/artifacts/upload-url",
        {"key": DECLARED_KEY_CONCRETE, "runId": str(uuid.uuid4())},
    )
    assert response.status_code not in (200, 500), (
        f"unknown run UUID must not sign (got HTTP {response.status_code}, "
        f"body: {response.text[:200]})"
    )
    assert response.status_code in (400, 403, 404), (
        f"unknown run UUID must surface as 400/403/404, got HTTP {response.status_code}"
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
def test_upload_url_signs_declared_key_with_expiry(
    hub_client: HubClient,
    signing_declared_task: dict[str, Any],
) -> None:
    """正例（legacy 桥，无 runId）：key 匹配自建模板 produces 声明 → 200 签发。

    声明 ``components/e2e-signing-<ns>/${VERSION}/authorized-artifact.tar.gz``
    按 ${PARAM} 段通配命中具体版本段。响应契约：``{url, expiresInSeconds}``
    （默认 900s）+ 桥接弃用信号（``deprecated``/``errorCode``/``message``，
    runner-auth.md §4，#29-W）。hub 未配置制品存储 → 503，属环境前提缺失 → SKIP。
    """
    response = _signing_post(
        hub_client, "/artifacts/upload-url", {"key": DECLARED_KEY_CONCRETE}
    )
    if response.status_code == 503:
        pytest.skip("artifact store not configured on hub (storage.ErrNotConfigured)")
    assert response.status_code == 200, (
        f"declared key must sign, got HTTP {response.status_code} "
        f"(body: {response.text[:200]})"
    )
    data = response.json().get("data") or {}
    assert data.get("url"), f"signing response missing url: {data}"
    expires = data.get("expiresInSeconds")
    assert isinstance(expires, int) and 0 < expires <= EXPIRY_UPPER_BOUND, (
        f"expiresInSeconds={expires!r} not a sane positive int "
        f"(contract: default 900s, cap {EXPIRY_UPPER_BOUND})"
    )
    # 桥接路径（无 runId）必须带响应级弃用信号（runner-auth.md §4，#29-W）。
    assert data.get("deprecated") is True, (
        f"bridge signing response missing deprecation signal: {data}"
    )
    assert data.get("errorCode") == DEPRECATED_SIGNING_ERROR_CODE, (
        f"deprecation errorCode must be {DEPRECATED_SIGNING_ERROR_CODE}: {data}"
    )
    assert data.get("message"), f"deprecation migration message missing: {data}"


@pytest.mark.mutating
def test_storage_url_signs_declared_key_with_expiry(
    hub_client: HubClient,
    signing_declared_task: dict[str, Any],
) -> None:
    """正例对称面：storage-url 对已声明 key 签 GET URL，契约同 upload-url。"""
    response = _signing_post(
        hub_client, "/artifacts/storage-url", {"key": DECLARED_KEY_CONCRETE}
    )
    if response.status_code == 503:
        pytest.skip("artifact store not configured on hub (storage.ErrNotConfigured)")
    assert response.status_code == 200, (
        f"storage-url declared key must sign, got HTTP {response.status_code} "
        f"(body: {response.text[:200]})"
    )
    data = response.json().get("data") or {}
    assert data.get("url"), f"storage-url signing response missing url: {data}"
    expires = data.get("expiresInSeconds")
    assert isinstance(expires, int) and 0 < expires <= EXPIRY_UPPER_BOUND, (
        f"expiresInSeconds={expires!r} not a sane positive int"
    )
    assert data.get("deprecated") is True, (
        f"bridge signing response missing deprecation signal: {data}"
    )
    assert data.get("errorCode") == DEPRECATED_SIGNING_ERROR_CODE, (
        f"deprecation errorCode must be {DEPRECATED_SIGNING_ERROR_CODE}: {data}"
    )
    assert data.get("message"), f"deprecation migration message missing: {data}"
