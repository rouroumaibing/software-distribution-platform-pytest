"""Business S4 / N6: six UI-F business flows via a real browser against the cloud console.

Design truth: ``docs/design/ui/test_ui_business_flows.md``;
criteria truth: ``common/criteria.py`` UI-F01..F06 (suite 'UI-F', 6 registered).

Judging model (CASE-DESIGN): the test only produces *observations*
(``text/url/apiCalls/flags/counts/meta``); ``common/contract_runner.ContractSuite``
is the single verdict point. Write operations must satisfy requestOk +
backendChanged + uiReflected (S/A/B classification via ``common/op_harness``).
Console URL/auth come from config (``common.web_base_url`` + ``api.user``/``api.password``).

Browser dependency: playwright is an OPTIONAL driver. When it (or a visible
console) is unavailable the whole module SKIPs with an environment reason —
missing precondition must skip, never fake-fail (reconciliation item 6).
Every runtime expectation below is therefore 【未运行验证】 until the first
cloud browser run.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.ui, pytest.mark.requires_cloud, pytest.mark.mutating]

# UI 隧道本地端口（与 api 层 8443 错开，两个隧道可同时存活；api 隧道见
# TestCase/ui/conftest.py 的 ui_api_tunnel）
UI_TUNNEL_LISTEN_PORT = 8444

FLOW_IDS = [
    "UI-F01",  # UI 建组件与对接环境后可见
    "UI-F02",  # 日常流水线编排/触发/监控/日志
    "UI-F03",  # 版本归档产出版本包进制品库
    "UI-F04",  # 转测消费制品库版本包
    "UI-F05",  # 审批门禁后发布多套环境
    "UI-F06",  # 失败→重试/重投/跳过→灰度回滚
]


def _unique(key: str) -> str:
    return f"{key}-{uuid.uuid4().hex[:8]}"


# ------------------------------------------------------------ 浏览器驱动（薄封装）


class ConsoleDriver:
    """playwright sync API 的最薄封装：登录 + 导航 + API 观测采集。

    只封装 UI-F 六场景需要的动作面（建组件/环境、编排、触发、监控、审批、
    灰度控制）；选择器一律 role/text 语义定位，不写 CSS 路径——
    选择器脆弱点是已知风险，失败时 evidence 带截图路径供排查。
    """

    def __init__(self, web_base_url: str, username: str, password: str) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=True)
        # 隧道形态下证书与本地端口不匹配（ERR_CERT_AUTHORITY_INVALID）；
        # 云上环境走的是私有 CA 签发的网关证书，浏览器端按私有 CA 校验，
        # 与 api 层 verify_tls=false 的裁定一致。
        self.page = self.browser.new_page(ignore_https_errors=True)
        self.base = web_base_url.rstrip("/")
        self.api_calls: list[str] = []
        self.page.on(
            "request",
            lambda req: self.api_calls.append(req.url) if "/api/" in req.url else None,
        )
        self.page.goto(f"{self.base}/user/login")
        self.page.get_by_placeholder("用户名").fill(username)
        self.page.get_by_placeholder("密码").fill(password)
        self.page.get_by_role("button", name="登录").click()
        self.page.wait_for_url("**/dashboard", timeout=30_000)

    def observe(self) -> dict[str, Any]:
        return {
            "url": self.page.url,
            "text": self.page.locator("body").inner_text(timeout=10_000),
            "apiCalls": list(self.api_calls),
            "flags": {},
        }

    def close(self) -> None:
        self.browser.close()
        self._pw.stop()


@pytest.fixture(scope="module")
def ui_suite(
    request: pytest.FixtureRequest,
    common_config: Any,
    api_config: Any,
    stable_evidence_dir: Path,
) -> Iterator[Any]:
    """UI-F 套件判定器 + 浏览器驱动；playwright/console 不可达 → 模块级 SKIP。

    配置取真源夹具：common_config.web_base_url（console 入口）+ api_config
    的 hub 登录凭据（CASE-DESIGN「环境前置」段）；证据落 stable_evidence_dir。

    隧道开关（#35）：与 api 层共用 ``SDP_E2E_API_TUNNEL=1``。本机无公网路径时
    console 443 直连被拒，经跳板机 SSH direct-tcpip 隧道（本地 8444 → 跳板机 →
    域名:443）访问；隧道不可达 SKIP（与 api 层语义一致）。域名取自
    ``common.web_base_url``，跳板机侧 hosts 解析，不写死任何 IP。
    """
    tunnel = None
    if os.environ.get("SDP_E2E_API_TUNNEL", "") == "1":
        from urllib.parse import urlparse

        from common.api_tunnel import ApiTunnel

        parsed = urlparse(common_config.web_base_url)
        if parsed.hostname:
            try:
                tunnel = ApiTunnel(
                    request.getfixturevalue("ssh_config"),
                    remote_host=parsed.hostname,
                    listen_port=UI_TUNNEL_LISTEN_PORT,
                    remote_port=443,
                )
                tunnel.start()
                common_config.web_base_url = (
                    f"{parsed.scheme}://{parsed.hostname}:{UI_TUNNEL_LISTEN_PORT}"
                )
                # hub API 的隧道不在这里建：根 conftest 的 hub_client 是 session 级，
                # 先于本模块级夹具实例化，那时再改 api_base_url 已来不及。API 隧道
                # 由 TestCase/ui/conftest.py 的 autouse session 夹具 ui_api_tunnel
                # 建立（本地 8443，与这里的 8444 错开，两条隧道可同时存活）。
            except Exception as exc:  # noqa: BLE001 - 隧道不可达属环境前置缺失
                if tunnel is not None:
                    tunnel.stop()
                pytest.skip(f"ui tunnel to jump host unavailable: {exc}")
    from common.contract_runner import ContractSuite

    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        pytest.skip("playwright not installed (UI driver dependency missing)")

    web_base_url = common_config.web_base_url
    username = api_config.user
    password = api_config.password
    if not password:
        # 口令兜底（2026-12-14）：SDP_E2E_PASS 未配置时经部署节点 SSH 读回
        # sdp-platform-secrets 的 admin-password；仍不可用则维持原 SKIP 语义。
        from common.platform_secrets import ADMIN_PASSWORD_KEY, fetch_secret_key

        executor = request.getfixturevalue("deploy_ssh_executor")
        password = (
            fetch_secret_key(executor, api_config.namespace, ADMIN_PASSWORD_KEY) or ""
        )
    if not username or not password:
        pytest.skip("hub credentials not configured (api.user/api.password)")
    suite = ContractSuite(
        "UI-F",
        FLOW_IDS,
        out_dir=Path(stable_evidence_dir) / f"ui-f-{int(time.time())}",
        stamp=str(int(time.time())),
    )
    try:
        driver = ConsoleDriver(web_base_url, username, password)
    except Exception as exc:  # noqa: BLE001 - console 不可达属环境前提缺失
        pytest.skip(f"console unreachable at {web_base_url}: {exc}")
    try:
        yield suite, driver
    finally:
        driver.close()
        suite.finish(meta={"flows": FLOW_IDS})
        if tunnel is not None:
            tunnel.stop()


def _record(suite: Any, case_id: str, name: str, observation: dict[str, Any]) -> None:
    entry = suite.run(case_id, name, observe=lambda: observation)
    assert entry.get("ok") or entry.get("knownGap"), (
        f"{case_id} verdict failed: {entry.get('verdict') or entry.get('error')}"
    )


# ------------------------------------------------------------ 六场景用例


def test_component_and_env_created_via_ui_become_visible(
    ui_suite: tuple, hub_client: Any
) -> None:
    """UI-F01：UI 建组件与对接环境后在树/列表可见可选。

    层级公理（console IA v4.4）：服务群 → 服务 → 组件。组件创建入口只在
    **服务节点被选中**后出现（右侧详情面板「＋ 添加组件」），没有页面级
    「新建组件」按钮——用户确认此设计正确，不是缺陷。因此：
      - 服务群 + 服务经 API 建（UI 的前置输入，非被测对象）；
      - 组件 + 环境经 UI 建（被测对象），断言 UI 可见性。
    环境创建是两步向导：Step1 名称/Key → Step2 kubeconfig 凭据(必填 select)
    + 命名空间(必填)。云上须已有 ≥1 条 type=kubeconfig 凭据，否则 SKIP
    （环境前置缺失）。
    """
    suite, driver = ui_suite
    page = driver.page
    suffix = uuid.uuid4().hex[:6]
    # ---- 前置：服务群 + 服务（层级公理，UI 建组件的前提）----
    org = hub_client.create(
        "/orgs",
        {
            "name": f"UI-F01组织{suffix}",
            "slug": f"ui-f01-{suffix}",
        },
    )
    grp = hub_client.create(
        "/service-groups",
        {"name": f"UI-F01服务群{suffix}", "orgId": org["id"]},
    )
    svc = hub_client.create(
        "/services",
        {
            "serviceGroupId": grp["id"],
            "key": f"ui-f01-svc-{suffix}",
            "name": f"UI-F01服务{suffix}",
        },
    )
    # 环境向导 Step2 的必填项：一条 kubeconfig 凭据（接入配置经 accessConfig 引用）。
    creds = (
        hub_client.get("/credentials", params={"page": 1, "pageSize": 100}).get("items")
        or []
    )
    kube_creds = [c for c in creds if c.get("type") == "kubeconfig"]
    if not kube_creds:
        pytest.skip("UI-F01 env wizard needs >=1 kubeconfig credential")

    comp_key = f"ui-f01-comp-{suffix}"
    comp_name = f"UI-F01组件{suffix}"
    env_name = f"UI-F01环境{suffix}"
    component_id = ""
    try:
        # 服务群是服务树的根（服务群 l0 → 服务 l1 → 组件 l2）；组织不在树里，
        # 只是服务群的归属字段。首个服务群加载后可能已自动展开选中，只在
        # 服务行尚未出现时才点 marker（再点已展开的 marker 会折叠）。
        page.goto(f"{driver.base}/service-tree")
        page.wait_for_load_state("networkidle", timeout=30_000)
        grp_row = page.locator(".tnode.l0", has_text=grp["name"])
        grp_row.wait_for(state="visible", timeout=15_000)
        svc_row = page.locator(".tnode.l1", has_text=svc["name"])
        try:
            svc_row.wait_for(state="visible", timeout=5_000)
        except Exception:  # noqa: BLE001 - 未自动展开则点 marker 展开
            grp_row.locator(".marker").click()
            svc_row.wait_for(state="visible", timeout=15_000)
        svc_row.wait_for(state="visible", timeout=15_000)
        svc_row.click()
        page.get_by_role("button", name="＋ 添加组件").click()
        modal = page.locator(".modal", has_text="添加组件")
        modal.get_by_placeholder("英文标识，如 user-api").fill(comp_key)
        modal.get_by_placeholder("如：用户服务 API").fill(comp_name)
        modal.get_by_placeholder("https://github.com/org/repo.git").fill(
            f"https://example.com/{comp_key}.git"
        )
        modal.get_by_role("button", name="创建").click()
        # 创建成功：toast + 组件行出现在服务下（createComponent 刷新该服务节点）
        page.get_by_text(f"组件「{comp_name}」已创建").wait_for(
            state="visible", timeout=15_000
        )
        comp_row = page.locator(".tnode.l2", has_text=comp_name)
        comp_row.wait_for(state="visible", timeout=15_000)
        component_visible = comp_row.is_visible()
        # ---- 进组件详情 → 环境 tab → 两步向导建环境 ----
        page.get_by_role("button", name="进入组件详情 →").click()
        page.wait_for_url("**/components/**", timeout=15_000)
        component_id = page.url.split("/components/")[1].split("/")[0]
        page.goto(f"{driver.base}/components/{component_id}/environments")
        page.wait_for_load_state("networkidle", timeout=30_000)
        page.get_by_role("button", name="＋ 新建环境").first.click()
        wiz = page.locator(".modal", has_text="新建环境")
        wiz.get_by_placeholder("如：生产环境").fill(env_name)
        # Key 由 blur 自动建议；显式填以避免大小写/连字符差异。
        wiz.get_by_placeholder("如 prod").fill(f"ui-f01-env-{suffix}")
        wiz.get_by_role("button", name="下一步").click()
        page.wait_for_timeout(500)
        # Step2：凭据是原生 select，按 value（UUID）选。
        wiz.locator("select").filter(
            has=page.locator("option", has_text=kube_creds[0]["name"])
        ).select_option(value=kube_creds[0]["id"])
        wiz.get_by_placeholder("如：user-center-prod").fill(f"ui-f01-ns-{suffix}")
        wiz.get_by_role("button", name="创建").click()
        page.get_by_text(f"环境「{env_name}」已创建").wait_for(
            state="visible", timeout=15_000
        )
        # 向导关闭后 onCreated 刷新列表并选中：左侧 EnvTree 出现环境名。
        page.locator(".env").get_by_text(env_name, exact=False).first.wait_for(
            state="visible", timeout=15_000
        )
        env_visible = (
            page.locator(".env").get_by_text(env_name, exact=False).first.is_visible()
        )
    finally:
        # 级联软删：组件 → 服务 → 服务群 → 组织（各级删除均不级联子资源，须自底向上）。
        for path in ([f"/components/{component_id}"] if component_id else []) + [
            f"/services/{svc['id']}",
            f"/service-groups/{grp['id']}",
            f"/orgs/{org['id']}",
        ]:
            try:
                hub_client.delete(path)
            except Exception as exc:  # noqa: BLE001 - 清理失败不掩盖断言结论
                print(f"[cleanup] {path} tolerated failure: {exc}")

    obs = driver.observe()
    obs["flags"] = {"componentVisible": component_visible, "envVisible": env_visible}
    obs["meta"] = {
        "componentId": component_id,
        "componentKey": comp_key,
        "envName": env_name,
    }
    _record(suite, "UI-F01", "组件与环境经 UI 创建后可见", obs)


# ---------------------------------------------------------------- F02–F04 共享前置
#
# 一条能真实跑成功的构建流水线：kind=build + 一个 Build 任务（busybox 产出
# 合法版本包，见 common/build_package.py）。F02 触发并等它 Succeeded，F03 看
# 制品 tab 出现版本包，F04 看触发对话框的版本 picker 消费它。三者共享同一棵
# 资源树（模块级），避免每条用例各建一棵、各跑一次 run。
RUN_TERMINAL_TIMEOUT = 180.0  # busybox Build run：派发 + 拉镜像 + postflight
RUN_POLL_INTERVAL = 5.0
TERMINAL_PHASES = ("Succeeded", "Failed", "Cancelled")
# F02 以运行参数 VERSION 注入的制品版本号（hub runVersion 取它作制品版本）
ARTIFACT_VERSION = "1.0.0"
ARTIFACT_UPLOAD_NAME = f"ui-f-{ARTIFACT_VERSION}.tar.gz"
ARTIFACT_UPLOAD_BODY = b"ui-f-artifact-payload-" + uuid.uuid4().hex.encode()


@pytest.fixture(scope="module")
def ui_f_tree(ui_suite: tuple, hub_client: Any) -> Iterator[dict[str, Any]]:
    """F02–F06 的资源树：org → service group → service → component → build pipeline →
    Build task，外加两个 kubeconfig 环境（触发对话框 / 多选扇出）。

    全部经 API 建（UI 的前置输入）；被测的是 UI 侧的触发/监控/制品/picker。
    凭据前置在任何创建之前检查：skip 时没有任何资源需要清理。
    finally 逆序清理；run 未终态时组织级联删除可能 409，容忍（与 api 层一致）。
    """
    from common.build_package import build_package_args

    creds = (
        hub_client.get("/credentials", params={"page": 1, "pageSize": 100}).get("items")
        or []
    )
    kube_cred = next((c for c in creds if c.get("type") == "kubeconfig"), None)
    if kube_cred is None:
        pytest.skip("UI-F trigger dialog needs >=1 kubeconfig credential")

    suffix = uuid.uuid4().hex[:6]
    org = hub_client.create(
        "/orgs", {"name": f"UI-F组织{suffix}", "slug": f"ui-f-{suffix}"}
    )
    grp = hub_client.create(
        "/service-groups", {"name": f"UI-F服务群{suffix}", "orgId": org["id"]}
    )
    svc = hub_client.create(
        "/services",
        {
            "serviceGroupId": grp["id"],
            "key": f"ui-f-svc-{suffix}",
            "name": f"UI-F服务{suffix}",
        },
    )
    comp = hub_client.create(
        "/components",
        {
            "serviceId": svc["id"],
            "key": f"ui-f-comp-{suffix}",
            "name": f"UI-F组件{suffix}",
            "repoUrl": f"https://example.com/ui-f-{suffix}.git",
            "defaultBranch": "main",
        },
    )
    pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": comp["id"],
            "name": f"UI-F构建流水线{suffix}",
            "kind": "build",
        },
    )
    stage = hub_client.create(
        f"/pipelines/{pipe['id']}/stages", {"name": "build-stage", "sequence": 1}
    )
    task = hub_client.create(
        f"/stages/{stage['id']}/tasks",
        {
            "name": "echo-build",
            "type": "Build",
            "image": "busybox",
            "command": ["sh"],
            "args": build_package_args(f"ui-f-{suffix}"),
            "displayOrder": 1,
        },
    )
    # 两个 kubeconfig 环境：F02–F04 的触发对话框默认勾选第一个类型匹配环境，
    # F05 多选扇出需要 ≥2 个。凭据复用部署脚本注册的 kind-local-kubeconfig。
    envs = []
    for tag in ("a", "b"):
        envs.append(
            hub_client.create(
                "/environments",
                {
                    "componentId": comp["id"],
                    "key": f"ui-f-env-{tag}-{suffix}",
                    "name": f"UI-F环境{tag.upper()}{suffix}",
                    "type": "test",
                    "access": "kubeconfig",
                    "accessConfig": {
                        "kubeSource": "ref",
                        "kubeCredRef": kube_cred["id"],
                    },
                    "namespace": f"ui-f-{tag}",
                },
            )
        )
    yield {
        "org": org,
        "service": svc,
        "component": comp,
        "pipeline": pipe,
        "stage": stage,
        "task": task,
        "envs": envs,
        "suffix": suffix,
        "marker": f"ui-f-{suffix}",
    }
    for path in (
        *(f"/environments/{e['id']}" for e in envs),
        f"/tasks/{task['id']}",
        f"/stages/{stage['id']}",
        f"/pipelines/{pipe['id']}",
        f"/components/{comp['id']}",
        f"/services/{svc['id']}",
        f"/service-groups/{grp['id']}",
        f"/orgs/{org['id']}",
    ):
        try:
            hub_client.delete(path)
        except Exception as exc:  # noqa: BLE001 - 清理失败不掩盖断言结论
            print(f"[cleanup] {path} tolerated failure: {exc}")


def _open_component_tab(driver: ConsoleDriver, component_id: str, tab: str) -> None:
    """组件详情 tab 直链（IA v4.4：/components/:id/<tab>），不依赖树导航。"""
    page = driver.page
    page.goto(f"{driver.base}/components/{component_id}/{tab}")
    page.wait_for_load_state("networkidle", timeout=30_000)


def _open_trigger_dialog(page, pipeline_name: str) -> None:
    """流水线 tab → 目标行的「运行」（exact）→ 触发运行对话框。

    ``get_by_role("link", name="运行")`` **必须** exact=True 或 scope 到表格行：
    子串匹配会命中侧栏「运行中心」导航并跳走（探针实测，pytest#36）。
    """
    row = page.locator("table tbody tr", has_text=pipeline_name)
    row.wait_for(state="visible", timeout=15_000)
    row.get_by_role("link", name="运行", exact=True).click()
    page.locator(".modal", has_text="触发运行").wait_for(
        state="visible", timeout=10_000
    )


def _wait_run_terminal(
    hub_client: Any, run_id: str, timeout: float = RUN_TERMINAL_TIMEOUT
) -> str:
    deadline = time.monotonic() + timeout
    phase = ""
    while time.monotonic() < deadline:
        phase = hub_client.get(f"/runs/{run_id}").get("phase", "")
        if phase in TERMINAL_PHASES:
            return phase
        time.sleep(RUN_POLL_INTERVAL)
    return phase


# ---------------------------------------------------------------- F02–F06


def test_pipeline_run_reaches_succeeded_and_log_visible(
    ui_suite: tuple, ui_f_tree: dict, hub_client: Any
) -> None:
    """UI-F02：编排/触发/监控/日志，阶段卡全绿（knownGap 判据）。

    流水线与任务经 API 编排（编排本身是 PipelineEditorView 的职责，不在本用例），
    被测的是 UI 侧：触发对话框 → 监控页阶段卡变绿 → 任务日志可见。
    Build 流水线没有「部署测试环境」语义，``deployed`` 与 ``stageGreen``
    同值上报（criterion 已标 knownGap；真实部署断言归 ssh 层 rollout 用例）。
    """
    suite, driver = ui_suite
    page = driver.page
    tree = ui_f_tree
    _open_component_tab(driver, tree["component"]["id"], "pipelines")
    _open_trigger_dialog(page, tree["pipeline"]["name"])
    # 目标 checkbox 默认勾选第一个匹配目标。注入 VERSION 运行参数：hub 的
    # runVersion() 以它作制品版本号（缺省回落 run-<id8>），F03 的制品 tab
    # 要显示 SemVer 形态版本就靠它。
    page.get_by_role("button", name="＋ 添加参数").click()
    page.locator(".modal .kv-row input").nth(0).fill("VERSION")
    page.locator(".modal .kv-row input").nth(1).fill(ARTIFACT_VERSION)
    page.get_by_role("button", name="▶ 触发").click()
    # 触发成功 → toast → 跳转监控页（onTriggered → /pipelines/:pid/runs/:runId）
    page.wait_for_url("**/runs/**", timeout=20_000)
    run_id = page.url.rstrip("/").split("/")[-1]
    # 监控页每 3s 自动刷新；阶段卡「Succeeded」即绿。以 API 轮询为准、UI 文本为观测。
    phase = _wait_run_terminal(hub_client, run_id)
    page.wait_for_timeout(4_000)  # 让 UI 的 3s 轮询追上终态
    body = page.locator("body").inner_text()
    stage_green = phase == "Succeeded" and "Succeeded" in body
    log_visible = False
    if stage_green:
        # 点 DAG 节点 → 右侧任务详情 + 日志区
        page.locator(".node.succ").first.click()
        page.wait_for_timeout(2_000)
        log_body = page.locator("body").inner_text()
        log_visible = tree["marker"] in log_body or "echo" in log_body
    obs = driver.observe()
    obs["flags"] = {
        "stageGreen": stage_green,
        "deployed": stage_green,
        "logVisible": log_visible,
    }
    obs["meta"] = {"runId": run_id, "phase": phase}
    _record(suite, "UI-F02", "日常流水线编排触发监控日志", obs)
    # F03 以本 run 的身份上传版本包（制品归属 run → pipeline → component 服务端解析）
    tree["run_id"] = run_id
    tree["run_phase"] = phase


def test_build_output_version_package_lands_in_artifact_library(
    ui_suite: tuple, ui_f_tree: dict, hub_client: Any
) -> None:
    """UI-F03：构建产出版本包进入制品库可复用。

    制品登记链（hub 契约）：Build 任务 Succeeded → hub ``registerProducedArtifacts``
    按 task 模板的 ``produces`` 解析 key → 登记行。**runner 收集 ``produces``
    路径并调用上传端点那一半是已登记产品缺口 N9**（TestCase/api/
    test_api_business_build_archive.py 模块头；2026-12-09 审计）。本用例与
    API 层 S1 同口径：直接驱动 runner 本应调用的 ``PUT /runs/:id/artifacts/:name``
    验证 **UI 侧制品库展示**，不为 N9 背书——N9 闭环时本用例无需改动。

    依赖 F02 的 run 已 Succeeded（文件内顺序执行；run 未成功则上传端点拒绝，
    如实判定不过）。
    """
    suite, driver = ui_suite
    page = driver.page
    tree = ui_f_tree
    run_id = tree.get("run_id") or ""
    if not run_id or tree.get("run_phase") != "Succeeded":
        pytest.skip("UI-F03 needs the F02 build run Succeeded (run it first in-file)")
    uploaded = hub_client.request(
        "PUT",
        f"/runs/{run_id}/artifacts/{ARTIFACT_UPLOAD_NAME}",
        data=ARTIFACT_UPLOAD_BODY,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, (
        f"artifact upload (runner leg, N9) failed: HTTP {uploaded.status_code} "
        f"(body: {uploaded.text[:200]})"
    )
    arts = (
        hub_client.get(
            "/artifacts",
            params={
                "componentId": tree["component"]["id"],
                "page": 1,
                "pageSize": 50,
            },
        ).get("items")
        or []
    )
    _open_component_tab(driver, tree["component"]["id"], "artifacts")
    page.wait_for_timeout(1_000)
    body = page.locator("body").inner_text()
    artifact_available = "该组件下暂无制品" not in body and len(arts) > 0
    version_visible = bool(re.search(r"\d+\.\d+\.\d+", body))
    obs = driver.observe()
    obs["flags"] = {
        "versionBranch": version_visible,
        "archived": artifact_available,
        "artifactAvailable": artifact_available,
    }
    obs["meta"] = {"artifactCount": len(arts), "runId": run_id}
    _record(suite, "UI-F03", "版本归档进入制品库", obs)


def test_trigger_dialog_version_picker_consumes_artifact_library_version(
    ui_suite: tuple, ui_f_tree: dict
) -> None:
    """UI-F04：触发弹窗版本 picker 消费制品库版本包（B-20 最小版）。

    picker 只在组件已有制品时渲染（``artifactVersions.length`` 条件）——即依赖
    F03 已产出制品。选版本 → 填入 VERSION 参数行 → 触发 → toast「已触发运行」。
    """
    suite, driver = ui_suite
    page = driver.page
    tree = ui_f_tree
    _open_component_tab(driver, tree["component"]["id"], "pipelines")
    _open_trigger_dialog(page, tree["pipeline"]["name"])
    # 版本 picker：.ver-row 下的 select。它在 artifactApi.list 异步返回后才渲染
    # （对话框先开、picker 后到），给一个有界等待而不是立即 count()。
    picker = page.locator(".modal .ver-row select")
    try:
        picker.first.wait_for(state="visible", timeout=10_000)
        picker_visible = True
    except Exception:  # noqa: BLE001 - 探测不到即 False，不伪造
        picker_visible = False
    version_consumed = False
    released_to_test = False
    if picker_visible:
        opts = picker.locator("option")
        version = None
        for i in range(opts.count()):
            v = opts.nth(i).inner_text().strip()
            if re.fullmatch(r"\d+\.\d+\.\d+", v):
                version = v
                break
        if version:
            picker.select_option(label=version)
            # applyVersion 把版本填进名为 VERSION 的参数行。Vue v-model 只更新
            # DOM property 不更新 value attribute，用 input_value() 逐行读。
            page.wait_for_timeout(500)
            rows = page.locator(".modal .kv-row")
            version_consumed = False
            for i in range(rows.count()):
                inputs = rows.nth(i).locator("input")
                if (
                    inputs.count() >= 2
                    and inputs.nth(0).input_value().strip() == "VERSION"
                    and inputs.nth(1).input_value().strip() == version
                ):
                    version_consumed = True
                    break
            if version_consumed:
                page.get_by_role("button", name="▶ 触发").click()
                try:
                    page.get_by_text("已触发运行").first.wait_for(
                        state="visible", timeout=10_000
                    )
                    released_to_test = True
                except Exception:  # noqa: BLE001 - 探测不到即 False，不伪造
                    released_to_test = False
    else:
        page.get_by_role("button", name="取消").click()
    obs = driver.observe()
    obs["flags"] = {
        "versionConsumed": version_consumed,
        "releasedToTest": released_to_test,
    }
    _record(suite, "UI-F04", "转测消费制品库版本包", obs)


def test_prod_release_multi_env_selection_fans_out_multiple_runs(
    ui_suite: tuple, ui_f_tree: dict, hub_client: Any
) -> None:
    """UI-F05：生产流水线审批门禁 + 多环境勾选发布（N1 新 UI 的 UI 级验收）。

    多环境扇出的 UI 前置是 **组件下 ≥2 个类型匹配的环境**（checkbox 多选），
    由 ui_f_tree 建好；凭据缺失时 fixture 已 SKIP。判据本身（approvalGate +
    multiEnvReleased）不含 knownGap，环境不足时不得记 PASS。
    """
    suite, driver = ui_suite
    page = driver.page
    tree = ui_f_tree
    if len(tree["envs"]) < 2:
        pytest.skip(
            f"UI-F05 multi-env fan-out needs >=2 environments, have {len(tree['envs'])}"
        )
    _open_component_tab(driver, tree["component"]["id"], "pipelines")
    _open_trigger_dialog(page, tree["pipeline"]["name"])
    # 环境 checkbox 列表随 environmentApi.list 异步到达；有界等待后再数。
    checkboxes = page.locator(".modal .target-check")
    try:
        checkboxes.first.wait_for(state="visible", timeout=10_000)
    except Exception:  # noqa: BLE001, S110 - 无环境即 0 个，下方按 <2 处理
        pass
    multi_select_ui = checkboxes.count() >= 2
    approval_gate = False
    if multi_select_ui:
        for i in range(2):
            checkboxes.nth(i).check()
        page.get_by_role("button", name="▶ 触发").click()
        # N1 契约：多目标 → toast「已扇出触发 N 条运行」；B-11 生产强审批会以
        # 409 + reasons 留在对话框里——两种都是「门禁/扇出生效」的 UI 观测。
        page.wait_for_timeout(2_000)
        approval_gate = (
            page.get_by_text("已扇出触发", exact=False).first.is_visible()
            or page.get_by_text("已触发运行").first.is_visible()
            or page.locator(".modal .refusal").count() > 0
        )
    else:
        page.get_by_role("button", name="取消").click()
    obs = driver.observe()
    obs["flags"] = {
        "approvalGate": approval_gate,
        "multiEnvReleased": multi_select_ui and approval_gate,
    }
    _record(suite, "UI-F05", "审批门禁后发布多套环境", obs)


def test_failed_run_exposes_retry_and_rollback_entries(
    ui_suite: tuple, ui_f_tree: dict, hub_client: Any
) -> None:
    """UI-F06：失败→重试/重投/Skipped 传播→恢复（knownGap 判据，红/绿双跑）。

    前置自造：在共享树上再建一条**必失败**的任务（``exit 1``），经 API 触发并
    等 Failed——不依赖环境里残留的 Failed 运行（重装后会清空）。
    重试入口在**运行监控页**（不在组件运行 tab）：Failed 运行有「↻ 重新投递」
    （运行级，复用同名 CR 换发令牌）。从运行中心筛 Failed 行进入监控页，点击
    重投并观测 toast；灰度回滚入口在 /releases/:id（仅 Release 运行有），
    共享树无 Release 运行时如实记探测不到（criterion knownGap，不伪造通过）。
    """
    suite, driver = ui_suite
    page = driver.page
    tree = ui_f_tree
    # ---- 自造 Failed 运行：新流水线 + exit 1 任务 ----
    fail_pipe = hub_client.create(
        "/pipelines",
        {
            "componentId": tree["component"]["id"],
            "name": f"UI-F失败流水线{tree['suffix']}",
            "kind": "build",
        },
    )
    fail_stage = hub_client.create(
        f"/pipelines/{fail_pipe['id']}/stages", {"name": "fail-stage", "sequence": 1}
    )
    fail_task = hub_client.create(
        f"/stages/{fail_stage['id']}/tasks",
        {
            "name": "always-fails",
            "type": "Build",
            "image": "busybox",
            "command": ["sh"],
            "args": ["-c", "echo ui-f06-fail && exit 1"],
            "displayOrder": 1,
        },
    )
    try:
        runs = hub_client.create(
            f"/pipelines/{fail_pipe['id']}/runs",
            {"environmentId": tree["envs"][0]["id"]},
        )
        runs = runs if isinstance(runs, list) else (runs or [])
        assert runs, "failed-run trigger returned empty run list"
        fail_run_id = runs[0]["id"]
        phase = _wait_run_terminal(hub_client, fail_run_id)
        assert phase == "Failed", f"expected Failed, got {phase}"
        # ---- UI：运行中心 → 筛失败 → 监控页 → 重新投递 ----
        page.goto(f"{driver.base}/runs")
        page.wait_for_load_state("networkidle", timeout=30_000)
        page.get_by_role("button", name="失败").click()
        page.wait_for_timeout(1_500)
        failed_rows = page.locator("table tbody tr", has_text="Failed")
        assert failed_rows.count() > 0, (
            "run center shows no Failed row after the failing run"
        )
        failed_rows.first.get_by_text("监控 →").click()
        page.wait_for_url("**/runs/**", timeout=15_000)
        page.wait_for_load_state("networkidle", timeout=30_000)
        page.wait_for_timeout(1_000)
        body = page.locator("body").inner_text()
        failure_injected = "Failed" in body
        redispatch = page.get_by_role("button", name="↻ 重新投递")
        retried = False
        if redispatch.count() and redispatch.first.is_visible():
            redispatch.first.click()
            # 成功 toast「已重新投递」；失败 toast「重新投递失败」——只认前者
            try:
                page.get_by_text("已重新投递").wait_for(state="visible", timeout=10_000)
                retried = True
                # 重投复用同名 CR 换发令牌，run 回到 Running 再跑一遍（仍会
                # Failed）；等它到终态再清理，否则流水线删除可能 409（活跃运行）。
                _wait_run_terminal(hub_client, fail_run_id)
            except Exception:  # noqa: BLE001 - 探测不到即 False，不伪造
                retried = False
    finally:
        for path in (
            f"/tasks/{fail_task['id']}",
            f"/stages/{fail_stage['id']}",
            f"/pipelines/{fail_pipe['id']}",
        ):
            try:
                hub_client.delete(path)
            except Exception as exc:  # noqa: BLE001 - 清理失败不掩盖断言结论
                print(f"[cleanup] {path} tolerated failure: {exc}")
    # 灰度回滚入口：仅 Release 运行有 /releases/:id 详情页（⤴ 晋升 / ↩ 回滚）。
    # 组件发布 tab 无记录 → 本维度探测不到 → knownGap 判定。
    rolled_back = False
    page.goto(f"{driver.base}/runs?view=releases")
    page.wait_for_load_state("networkidle", timeout=30_000)
    page.wait_for_timeout(1_500)
    rel_rows = page.locator("table tbody tr")
    if rel_rows.count() > 0:
        rel_rows.first.get_by_text("监控 →").click()
        page.wait_for_url("**/releases/**", timeout=15_000)
        page.wait_for_load_state("networkidle", timeout=30_000)
        page.wait_for_timeout(1_000)
        rolled_back = page.get_by_role("button", name="↩ 回滚").count() > 0
    obs = driver.observe()
    obs["flags"] = {
        "failureInjected": failure_injected,
        "retried": retried,
        "rolledBack": rolled_back,
    }
    _record(suite, "UI-F06", "失败分支可重试重投不卡死", obs)
