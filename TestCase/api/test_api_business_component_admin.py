"""Business component admin: environment / config write paths + ephemeral account.

Design truth: ``docs/design/api/test_api_business_component_admin.md``.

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

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import requests
from testkit.utils.wait import WaitTimeout

from common.clients import HubClient
from common.config_models import ApiConfig

pytestmark = [pytest.mark.api, pytest.mark.requires_cloud]

TEMP_PASSWORD_MIN = 12  # hub CreateUser: < 12 chars rejected (keycloak_directory.go)


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


def _config_keys(
    hub_client: HubClient, comp_id: str, environment_id: str | None = None
) -> list[str]:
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
    env = hub_client.create(
        "/environments",
        {
            "componentId": e2e_component["id"],
            "key": admin_env_key,
            "name": "组件管理契约环境",
            "type": "test",
            "access": "kubeconfig",
            "targetId": e2e_online_target_id,
            "namespace": "biz-admin",
        },
    )
    assert env.get("id"), "admin env create returned no data.id"
    try:
        yield env
    finally:
        try:
            hub_client.delete(f"/environments/{env['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] admin env delete tolerated failure: {exc}")


# ------------------------------------------------------------ ephemeral 账号夹具（§3.5）


def _login_probe(
    api_config: ApiConfig, username: str, password: str
) -> requests.Response:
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
    created = hub_client.create(
        "/keycloak/users",
        {
            "username": username,
            "email": email,
            # 不传 initialPassword：hub 生成并只在本次响应返回一次性临时密码
        },
    )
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
    env = hub_client.create(
        "/environments",
        {
            "componentId": e2e_component["id"],
            "key": _unique("biz-admin-crud-env"),
            "name": "环境CRUD契约环境",
            "type": "test",
            "access": "kubeconfig",
            "targetId": e2e_online_target_id,
            "namespace": "biz-admin-crud",
        },
    )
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
        assert detail.get("type") == "test", (
            f"env detail type={detail.get('type')!r} != created 'test' "
            f"(keys: {sorted(detail.keys())})"
        )
        assert detail.get("targetId") == e2e_online_target_id, (
            f"env detail targetId={detail.get('targetId')!r} != bound target"
        )
        updated = hub_client.update(
            f"/environments/{env_id}",
            {
                "componentId": e2e_component["id"],
                "key": detail.get("key"),
                "name": "环境CRUD契约环境-v2",
                "type": "test",
                "access": "kubeconfig",
                "targetId": e2e_online_target_id,
                "namespace": "biz-admin-crud",
            },
        )
        assert updated.get("id") == env_id, (
            "environment update returned no/mismatched id"
        )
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
        upserted = hub_client.update(
            f"/components/{comp_id}/configs/{global_key}",
            {
                "value": "global-value",
                "isSecret": False,
                "description": "business admin config case",
            },
        )
        assert upserted.get("key") == global_key, "global config upsert key mismatch"

        # 同 key 环境级覆盖行（environmentId 在 body：namespace overlay 语义）
        override = hub_client.update(
            f"/components/{comp_id}/configs/{global_key}",
            {
                "environmentId": admin_env["id"],
                "value": "env-override-value",
                "isSecret": False,
            },
        )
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
        hub_client.update(
            f"/components/{comp_id}/configs/{secret_key}",
            {
                "value": "s3cret-plaintext-do-not-echo",
                "isSecret": True,
            },
        )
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
        hub_client.request(
            "DELETE",
            f"/components/{comp_id}/configs/{global_key}",
            params={
                "environmentId": admin_env["id"],
            },
        )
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
    # 目录列表是 user:manage（平台管理）域：普通用户被 L1 守卫拒绝（403）才是
    # 正确契约——2026-12-09 云上探针证实（未绑定用户 GET /keycloak/users 403）。
    whoami = user["client"].request(
        "GET", "/keycloak/users", params={"search": user["username"]}
    )
    assert whoami.status_code == 403, (
        f"directory list should be admin-gated for a plain user: HTTP "
        f"{whoami.status_code} (body: {whoami.text[:150]})"
    )


# ------------------------------------------------------------ S3 权限用例（P2）
# 契约真源（2026-12-09 核实）：
# - decision 端点 POST /pipelines/:id/runs/:runId/tasks/:taskName/decision 的
#   权限门在中间件（hub cmd/hub/main.go: wrap(..., permmodels.ActionApprovalApprove,
#   ...)）—— 无 approval:approve 的调用方收到 403，到不了 handler。
# - 内置角色动作集（hub internal/permission/service/bootstrap.go）：仅
#   component-approver / component-admin 持有 approval:approve；component-viewer
#   只读四动作、component-editor 含 pipeline:trigger 但无审批权。
# - capabilities = GET /components/:id/capabilities，返回「当前主体」有效动作集
#   （console capabilities.ts：解析复用强制中间件 ResolveComponentActions）。
# - 自审语义已反转（plans/INITIATED-BY-ME-2026-12-09.md §4.4 用户拍板）：平台
#   管理员/组件管理员/组件审批人**可以**审批自己发起的运行（原拦截分支改为审计
#   留痕 requested_by_sub == approver）。旧规划用例「自审被拒」作废，改验
#   「权限门 + 自审放行」。
APPROVER_ROLE_NAME = "component-approver"

# Approval run 轮询节奏（与 conftest/S1 文件同值；本模块文件内定义）
RUN_TERMINAL_TIMEOUT = 150.0
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES_SET = {"Succeeded", "Failed", "Cancelled"}


def _builtin_role_id(hub_client: HubClient, name: str) -> str:
    roles = hub_client.get("/component-roles")
    items = roles.get("items") if isinstance(roles, dict) else roles
    for r in items or []:
        if r.get("name") == name:
            assert r.get("id"), f"builtin role {name} row missing id: {r}"
            return r["id"]
    raise AssertionError(
        f"builtin component role {name!r} not found in /component-roles "
        f"(got {[r.get('name') for r in (items or [])]}) — bootstrap seeding missing?"
    )


def _bind_user(
    hub_client: HubClient, comp_id: str, role_id: str, subject_id: str
) -> str:
    binding = hub_client.create(
        f"/components/{comp_id}/role-bindings",
        {
            "subjectType": "user",
            "subjectId": subject_id,
            "componentRoleId": role_id,
        },
    )
    assert binding.get("id"), f"role-binding create returned no id: {binding}"
    return binding["id"]


def _unbind_all_for_subject(
    hub_client: HubClient, comp_id: str, subject_id: str
) -> None:
    """幂等清理该主体在本组件的全部绑定（用例间乱序执行也成立）。"""
    bindings = hub_client.get(f"/components/{comp_id}/role-bindings")
    items = bindings.get("items") if isinstance(bindings, dict) else bindings
    for b in items or []:
        if b.get("subjectId") == subject_id and b.get("id"):
            hub_client.delete(f"/role-bindings/{b['id']}")


def _capabilities(hub_client: HubClient, comp_id: str) -> list[str]:
    caps = hub_client.get(f"/components/{comp_id}/capabilities")
    return caps.get("actions") or []


@pytest.mark.mutating
def test_component_role_binding_create_and_remove_changes_capabilities(
    hub_client: HubClient,
    e2e_component: dict,
    autotest_user: dict[str, Any],
) -> None:
    """能力集反查（铁律 4：绑定 API 2xx ≠ 授权生效）：绑 approver 后该用户
    capabilities 出现 approval:approve，解绑后消失。

    期望值来源：bootstrap.go 内置 component-approver 动作集
    (component:read/pipeline:read/approval:approve/artifact:read)；
    subjectId 用 KC id（= token sub），不是用户名。
    """
    comp_id = e2e_component["id"]
    role_id = _builtin_role_id(hub_client, APPROVER_ROLE_NAME)
    user = autotest_user
    _unbind_all_for_subject(hub_client, comp_id, user["id"])  # 基线归零（幂等）

    # capabilities 是 autotest_user 自己的会话查询的（subject = 该用户 token）
    # capabilities 端点本身要求 component:read（ResourceComponent 门）——未绑定
    # 用户连端点都进不去（403），这正是「绑定 API 2xx ≠ 授权生效」的反向印证。
    # 2026-12-09 云上探针证实：未绑定 GET capabilities 403。
    before_user = user["client"].request("GET", f"/components/{comp_id}/capabilities")
    assert before_user.status_code == 403, (
        f"unbound user capabilities read should be gated (403): "
        f"HTTP {before_user.status_code}"
    )

    binding_id = _bind_user(hub_client, comp_id, role_id, user["id"])
    try:
        caps = user["client"].request("GET", f"/components/{comp_id}/capabilities")
        assert caps.status_code == 200, (
            f"bound user capabilities read failed: HTTP {caps.status_code}"
        )
        actions = (caps.json().get("data") or {}).get("actions") or []
        assert "approval:approve" in actions, (
            f"bound approver capabilities missing approval:approve: {actions}"
        )
        assert "component:read" in actions, (
            f"bound approver capabilities missing component:read: {actions}"
        )
    finally:
        hub_client.delete(f"/role-bindings/{binding_id}")

    after_caps = user["client"].request("GET", f"/components/{comp_id}/capabilities")
    assert after_caps.status_code == 403, (
        f"capabilities read should be re-gated after unbind: HTTP {after_caps.status_code} "
        f"(body: {after_caps.text[:150]})"
    )


@pytest.mark.mutating
def test_component_access_denied_for_unbound_user(
    hub_client: HubClient,
    e2e_component: dict,
    autotest_user: dict[str, Any],
) -> None:
    """未绑定主体：受控写操作被权限中间件拒绝（403），写动作不在能力集。

    期望值来源：hub 权限模型（组件动作默认拒绝，绑定授予）；写端点选
    config upsert（component-editor 级动作 config:update，viewer/无绑定均无）。
    精确拒绝码 403 按中间件 fail 语义【未运行验证】。
    """
    comp_id = e2e_component["id"]
    user = autotest_user
    _unbind_all_for_subject(hub_client, comp_id, user["id"])  # 确保无绑定（幂等）

    denied = user["client"].request(
        "PUT",
        f"/components/{comp_id}/configs/{_unique('biz-deny-cfg')}",
        json={"value": "should-be-denied", "isSecret": False},
    )
    assert denied.status_code == 403, (
        f"unbound user config write not denied as expected: HTTP {denied.status_code} "
        f"(body: {denied.text[:200]})"
    )

    caps = user["client"].request("GET", f"/components/{comp_id}/capabilities")
    actions = (caps.json().get("data") or {}).get("actions") or []
    assert "config:update" not in actions, (
        f"unbound user capabilities still grant config:update: {actions}"
    )


@pytest.mark.mutating
def test_approval_decision_gate_and_self_review_allowed(
    hub_client: HubClient,
    e2e_component: dict,
    e2e_online_target_id: str,
    autotest_user: dict[str, Any],
) -> None:
    """审批门 + 自审放行（§4.4 反转语义）：
    ① 无 approval:approve 的用户 decision → 403（中间件拒绝）；
    ② 触发者本人（平台管理员，§4.4 豁免范围）decision 自己的 run → 200 且
       run 离开 WaitingApproval。
    runner 不在线（run 停在 Pending/Running）属环境前提缺失 → SKIP。
    """
    comp_id = e2e_component["id"]

    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": comp_id,
            "name": f"E2E审批门流水线{int(time.time())}",
            "kind": "release",
        },
    )
    assert pipe.get("id"), "approval pipeline create returned no data.id"
    stage = task = run_id = None
    try:
        stage = hub_client.create(
            f"/pipelines/{pipe['id']}/stages",
            {
                "name": "approval-stage",
                "sequence": 1,
            },
        )
        assert stage.get("id"), "approval stage create returned no data.id"
        task = hub_client.create(
            f"/stages/{stage['id']}/tasks",
            {
                "name": "gate",
                "type": "Approval",
                "displayOrder": 1,
            },
        )
        assert task.get("id"), f"approval task create returned no data.id: {task}"

        page = hub_client.create(f"/pipelines/{pipe['id']}/runs", {})
        runs = page if isinstance(page, list) else (page or [])
        assert runs, "approval trigger returned empty run list"
        run_id = runs[0].get("id")
        assert run_id, f"run list item missing id: {runs[0]}"

        # 轮询到 WaitingApproval（或终态兜底）：decision 路径只在 WaitingApproval 可走
        from testkit.utils.wait import WaitHelper

        def _waiting() -> bool:
            phase = hub_client.get(f"/runs/{run_id}").get("phase")
            return phase == "WaitingApproval" or phase in TERMINAL_PHASES_SET

        try:
            WaitHelper(
                timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL
            ).until_true(_waiting)
        except WaitTimeout:
            phase_now = hub_client.get(f"/runs/{run_id}").get("phase")
            pytest.skip(
                f"runner did not advance approval run to WaitingApproval within "
                f"{RUN_TERMINAL_TIMEOUT}s (phase={phase_now}) — dispatch precondition missing"
            )
        phase_now = hub_client.get(f"/runs/{run_id}").get("phase")
        if phase_now in TERMINAL_PHASES_SET:
            pytest.skip(
                f"approval run reached terminal {phase_now} without WaitingApproval "
                "— runner advanced past gate, decision path untestable here"
            )

        # ① 无审批权用户 decision → 403（中间件 ActionApprovalApprove 门）
        denied = autotest_user["client"].request(
            "POST",
            f"/pipelines/{pipe['id']}/runs/{run_id}/tasks/gate/decision",
            json={"approved": True},
        )
        assert denied.status_code == 403, (
            f"decision without approval:approve not denied: HTTP {denied.status_code} "
            f"(body: {denied.text[:200]})"
        )

        # ② 触发者本人（hub_client 登录的 bootstrap 管理员）自审 → 放行（§4.4）
        allowed = hub_client.request(
            "POST",
            f"/pipelines/{pipe['id']}/runs/{run_id}/tasks/gate/decision",
            json={"approved": True, "reason": "e2e self-review allowed by §4.4"},
        )
        assert allowed.status_code == 200, (
            f"self-review decision rejected (§4.4 reversal not deployed?): "
            f"HTTP {allowed.status_code} (body: {allowed.text[:200]})"
        )

        def _left_waiting() -> bool:
            phase = hub_client.get(f"/runs/{run_id}").get("phase")
            return phase != "WaitingApproval"

        WaitHelper(timeout=RUN_TERMINAL_TIMEOUT, interval=RUN_POLL_INTERVAL).until_true(
            _left_waiting
        )
        final_phase = hub_client.get(f"/runs/{run_id}").get("phase")
        assert final_phase != "WaitingApproval", (
            f"run stuck in WaitingApproval after approval: {final_phase}"
        )
    finally:
        for path in (
            f"/tasks/{task['id']}" if task else None,
            f"/stages/{stage['id']}" if stage else None,
        ):
            if path:
                try:
                    hub_client.delete(path)
                except RuntimeError as exc:
                    print(f"[cleanup] {path} delete tolerated failure: {exc}")
        # run 随 pipeline 删除级联；pipeline 若因 run 未终态删不掉则容忍（与共享链同语义）
        try:
            hub_client.delete(f"/pipelines/{pipe['id']}")
        except RuntimeError as exc:
            print(f"[cleanup] approval pipeline delete tolerated failure: {exc}")
