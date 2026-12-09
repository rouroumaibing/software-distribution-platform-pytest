"""Business component admin: environment / config write paths + ephemeral account.

Design truth: ``docs/design/api/test_api_business_component_admin.md``;
scenario truth: ``docs/automation/business-scenario-plan.md`` §3.3-3.5 / §2 S3.

Endpoint truth (console api + hub handlers, verified 2026-12-09):
- environments: generic CRUD over ``/environments`` (POST create / GET detail /
  PUT update / DELETE), payload = ``models.Environment`` echo convention.
- configs: ``GET /components/:id/configs?environmentId=`` (filter param is
  ``environmentId`` — the design doc's earlier ``envFilter`` guess was wrong),
  ``PUT /components/:id/configs/:key`` upserts ``models.ComponentConfig`` JSON
  (``environmentId`` in body = env-scoped override row; absent = global row),
  ``DELETE /components/:id/configs/:key[?environmentId=]`` (no query = global
  row; with query = override row).
- directory user: ``POST /keycloak/users {username,email,initialPassword?}``
  -> ``{id, temporaryPassword, requiredActions}``; first login returns 400
  (UPDATE_PASSWORD) until ``POST /auth/password {username,oldPassword,newPassword}``.

P0 scope: environment CRUD, config dual-scope upsert, ephemeral account
fixture chain (create -> forced password change -> usable session -> hard
delete with 404 idempotency). Role-binding / artifact cases are P1/P2.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import requests

from common.clients import HubClient
from common.config_models import ApiConfig

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

TEMP_PASSWORD_MIN = 12  # hub CreateUser: < 12 chars rejected (keycloak_directory.go)


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


def _config_keys(hub_client: HubClient, comp_id: str, environment_id: str | None = None) -> list[str]:
    params: dict[str, Any] = {"page": 1, "pageSize": 100}
    if environment_id:
        params["environmentId"] = environment_id
    rows = hub_client.get(f"/components/{comp_id}/configs", params=params)
    return [r.get("key") for r in (rows.get("items") or [])]


# ------------------------------------------------------------ 资源夹具


@pytest.fixture(scope="module")
def admin_env_key() -> str:
    """本模块自造环境 key（与 smoke 链的 e2e-page-env 无关，重跑不冲突）。"""
    return _unique("biz-admin-env")


@pytest.fixture(scope="module")
def admin_env(
    hub_client: HubClient,
    e2e_component: dict,
    e2e_online_target_id: str,
    admin_env_key: str,
) -> Iterator[dict[str, Any]]:
    """组件管理用例专用的环境（复用共享链的 component 与 target）。"""
    env = hub_client.create("/environments", {
        "componentId": e2e_component["id"],
        "key": admin_env_key,
        "name": "组件管理契约环境",
        "envType": "dev",
        "targetId": e2e_online_target_id,
        "namespace": "biz-admin",
    })
    assert env.get("id"), "admin env create returned no data.id"
    try:
        yield env
    finally:
        try:
            hub_client.delete(f"/environments/{env['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] admin env delete tolerated failure: {exc}")


# ------------------------------------------------------------ ephemeral 账号夹具（§3.5）


def _login_probe(api_config: ApiConfig, username: str, password: str) -> requests.Response:
    """独立的登录请求（不复用全局 client 的会话与 cookie）。"""
    session = requests.Session()
    session.trust_env = False  # 与 HubClient 同语义：代理不参与 hub API 访问
    return session.post(
        api_config.api_base_url.rstrip("/") + "/auth/login",
        json={"username": username, "password": password},
        timeout=60.0,
        verify=api_config.verify_tls,
    )


@pytest.fixture(scope="module")
def autotest_user(
    hub_client: HubClient, api_config: ApiConfig
) -> Iterator[dict[str, Any]]:
    """ephemeral account：建号 -> 首登改密 -> 可用会话；finally 硬删除（404 幂等）。

    命名 autotest_<uuid8>、邮箱 @example.com（RFC 6761 保留测试域）；临时密码
    只在夹具内存流转，不落日志与代码。清理走 hub #37 的目录代理删除端点，
    级联清权限绑定与活动会话；404 视为目标态已达成（幂等成功）。
    """
    username = f"autotest_{uuid.uuid4().hex[:8]}"
    email = f"{username}@example.com"
    created = hub_client.create("/keycloak/users", {
        "username": username,
        "email": email,
        # 不传 initialPassword：hub 生成并只在本次响应返回一次性临时密码
    })
    user_id = created.get("id")
    temp_password = created.get("temporaryPassword") or ""
    assert user_id, f"directory user create returned no id: {created}"
    assert temp_password, (
        "directory user create returned no temporaryPassword "
        "(hub generates one when initialPassword omitted)"
    )
    assert len(temp_password) >= TEMP_PASSWORD_MIN
    required_actions = created.get("requiredActions") or []
    assert "UPDATE_PASSWORD" in required_actions, (
        f"fresh account missing UPDATE_PASSWORD required action: {required_actions}"
    )

    # 首登改密链：login 预期 400（UPDATE_PASSWORD）-> /auth/password -> login 200。
    first = _login_probe(api_config, username, temp_password)
    assert first.status_code != 200, (
        "fresh account accepted login without password change "
        "(UPDATE_PASSWORD gate did not fire)"
    )
    probe_session = requests.Session()
    probe_session.trust_env = False
    changed = probe_session.post(
        api_config.api_base_url.rstrip("/") + "/auth/password",
        json={
            "username": username,
            "oldPassword": temp_password,
            "newPassword": temp_password + "-changed!",
        },
        timeout=60.0,
        verify=api_config.verify_tls,
    )
    assert changed.status_code == 200, (
        f"POST /auth/password failed: HTTP {changed.status_code} "
        f"(body: {changed.text[:200]})"
    )
    final = _login_probe(api_config, username, temp_password + "-changed!")
    assert final.status_code == 200, (
        f"login after password change failed: HTTP {final.status_code}"
    )

    user_client = HubClient(api_config)
    user_client.login(username, temp_password + "-changed!")

    try:
        yield {
            "id": user_id,
            "username": username,
            "email": email,
            "password": temp_password + "-changed!",
            "client": user_client,
        }
    finally:
        resp = hub_client.request("DELETE", f"/keycloak/users/{user_id}")
        assert resp.status_code in (200, 204, 404), (
            f"ephemeral user cleanup failed: HTTP {resp.status_code} "
            f"(404 is tolerated as idempotent success)"
        )
        if resp.status_code == 404:
            print(f"[cleanup] user {username} already gone (idempotent)")


# ------------------------------------------------------------ 用例


@pytest.mark.mutating
def test_env_crud_binds_target_and_env_type(
    hub_client: HubClient,
    e2e_component: dict,
    e2e_online_target_id: str,
) -> None:
    """环境 CRUD：创建绑定 target -> 列表命中 -> 详情回显 -> 更新落盘 -> 删除后 404。"""
    env = hub_client.create("/environments", {
        "componentId": e2e_component["id"],
        "key": _unique("biz-admin-crud-env"),
        "name": "环境CRUD契约环境",
        "envType": "dev",
        "targetId": e2e_online_target_id,
        "namespace": "biz-admin-crud",
    })
    env_id = env.get("id")
    assert env_id, f"environment create returned no data.id: {env}"
    try:
        listed = hub_client.get(
            f"/components/{e2e_component['id']}/environments",
            params={"page": 1, "pageSize": 100},
        )
        items = listed.get("items") or []
        assert env_id in [i.get("id") for i in items], (
            f"created env {env_id} not listed under component "
            f"(got {[i.get('id') for i in items]})"
        )
        detail = hub_client.get(f"/environments/{env_id}")
        # 回显字段名按 create payload 的 echo 约定，首跑校【未运行验证】
        assert detail.get("envType") == "dev", (
            f"env detail envType={detail.get('envType')!r} != created 'dev' "
            f"(keys: {sorted(detail.keys())})"
        )
        assert detail.get("targetId") == e2e_online_target_id, (
            f"env detail targetId={detail.get('targetId')!r} != bound target"
        )
        updated = hub_client.update(f"/environments/{env_id}", {
            "componentId": e2e_component["id"],
            "key": detail.get("key"),
            "name": "环境CRUD契约环境-v2",
            "envType": "dev",
            "targetId": e2e_online_target_id,
            "namespace": "biz-admin-crud",
        })
        assert updated.get("id") == env_id, "environment update returned no/mismatched id"
        reread = hub_client.get(f"/environments/{env_id}")
        assert reread.get("name") == "环境CRUD契约环境-v2", (
            f"update not persisted: name={reread.get('name')!r}"
        )
    finally:
        hub_client.delete(f"/environments/{env_id}")
    after = hub_client.request("GET", f"/environments/{env_id}")
    assert after.status_code == 404, (
        f"deleted env still readable: HTTP {after.status_code} (expect 404)"
    )


@pytest.mark.mutating
def test_config_upsert_scoped_by_environment(
    hub_client: HubClient, e2e_component: dict, admin_env: dict
) -> None:
    """配置双作用域（全局默认 + 环境覆盖）：upsert / 过滤 / secret 不回显 / 删除。

    期望值来源：console ``component.ts``（listConfigs 的 environmentId 过滤、
    upsertConfig 的 PUT 到具体 key）+ hub ``config.go``（DELETE 带环境删覆盖行、
    不传删全局行）；两查询命中集合不同的分层断言不绑定具体合并语义【未运行验证】。
    """
    comp_id = e2e_component["id"]
    global_key = _unique("biz-admin-cfg")
    secret_key = _unique("biz-admin-secret")
    try:
        # 全局默认行
        upserted = hub_client.update(f"/components/{comp_id}/configs/{global_key}", {
            "value": "global-value",
            "isSecret": False,
            "description": "business admin config case",
        })
        assert upserted.get("key") == global_key, "global config upsert key mismatch"

        # 同 key 环境级覆盖行（environmentId 在 body：namespace overlay 语义）
        override = hub_client.update(f"/components/{comp_id}/configs/{global_key}", {
            "environmentId": admin_env["id"],
            "value": "env-override-value",
            "isSecret": False,
        })
        assert override.get("environmentId") == admin_env["id"], (
            f"override row environmentId={override.get('environmentId')!r} "
            f"!= {admin_env['id']}"
        )

        # 不带过滤：全局 + 覆盖行并存；带 environmentId 过滤：命中集合不同
        assert global_key in _config_keys(hub_client, comp_id), (
            "global row missing from unfiltered list"
        )
        assert global_key in _config_keys(hub_client, comp_id, admin_env["id"]), (
            "override row not visible under its environment filter"
        )

        # secret 行：只断言明文不回显（effect not mechanism），不假设脱敏串形态
        hub_client.update(f"/components/{comp_id}/configs/{secret_key}", {
            "value": "s3cret-plaintext-do-not-echo",
            "isSecret": True,
        })
        refreshed = hub_client.get(
            f"/components/{comp_id}/configs", params={"page": 1, "pageSize": 100}
        )
        secret_row = next(
            (r for r in (refreshed.get("items") or []) if r.get("key") == secret_key),
            None,
        )
        assert secret_row is not None, "secret row missing from config list"
        assert secret_row.get("isSecret") is True, "secret flag not persisted"
        assert secret_row.get("value") != "s3cret-plaintext-do-not-echo", (
            "secret plaintext echoed back in list (isSecret row leaks value)"
        )

        # 删除语义：带 environmentId 删覆盖行，不传删全局行
        hub_client.request("DELETE", f"/components/{comp_id}/configs/{global_key}", params={
            "environmentId": admin_env["id"],
        })
        assert global_key in _config_keys(hub_client, comp_id), (
            "global row wrongly removed by env-scoped delete"
        )
        hub_client.delete(f"/components/{comp_id}/configs/{global_key}")
        assert global_key not in _config_keys(hub_client, comp_id), (
            "global row survived unscoped delete"
        )
    finally:
        for key in (global_key, secret_key):
            try:
                hub_client.delete(f"/components/{comp_id}/configs/{key}")
            except RuntimeError as exc:
                print(f"[cleanup] config {key} delete tolerated failure: {exc}")


@pytest.mark.mutating
def test_autotest_account_first_login_requires_password_change(
    autotest_user: dict[str, Any],
) -> None:
    """ephemeral 账号链本身即验收环：强制改密门 -> 改密 -> 可用会话（夹具内已断言）。

    本用例确认夹具产出的会话真实可用（用该会话再调一次只读端点，闭环到
    hub 侧），并核对清理前的账号身份字段。
    """
    user = autotest_user
    assert user["username"].startswith("autotest_"), "ephemeral username prefix missing"
    assert user["email"].endswith("@example.com"), "ephemeral email domain not RFC 6761"
    whoami = user["client"].request(
        "GET", "/keycloak/users", params={"search": user["username"]}
    )
    assert whoami.status_code == 200, (
        f"ephemeral user session cannot read directory: HTTP {whoami.status_code}"
    )
