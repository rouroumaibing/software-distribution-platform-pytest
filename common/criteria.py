"""UI acceptance criteria, ported from console/scripts/criteria.mjs.

The JavaScript file remains the upstream contract for the 38 UI cases. This module
is the Python-side single source of truth for verdicts; evidence producers must not
compute ``ok`` themselves. The only deliberate divergence is the UI-04 spec pointer,
which now references the file that actually exists in the docs repository.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

SPEC = {'fiveStates': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md',
 'ui05': 'software-distribution-platform-docs/console/features/ui-05-page-layouts.md',
 'ui08': 'software-distribution-platform-docs/console/features/ui-08-testing-acceptance.md',
 'ui04': 'software-distribution-platform-docs/console/features/ui-04-task-flows.md',
 'plan': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md'}

CRITERIA = {'UI-B01': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B01',
            'target': '全部顶层与组件子路由可达、DOM 非空、每页至少一个成功 API、无未捕获 JS 异常',
            'positive': [{'kind': 'flag', 'name': 'routeReached'},
                         {'kind': 'flag', 'name': 'apiPresent'},
                         {'kind': 'flag', 'name': 'noJsError'}]},
 'UI-B02': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B02',
            'target': '⌘K 打开搜索浮层，输入后命中目标组件并可直达',
            'positive': [{'kind': 'flag', 'name': 'paletteOpened'},
                         {'kind': 'text', 'value': 'gateway'},
                         {'kind': 'flag', 'name': 'navigated'}]},
 'UI-B03': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B03',
            'target': '服务树按层懒加载，展开才发下一层请求，虚拟滚动窗口索引连续',
            'positive': [{'kind': 'flag', 'name': 'lazyLoaded'},
                         {'kind': 'flag', 'name': 'windowScrolled'}],
            'knownGap': True},
 'UI-B04': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B04',
            'target': '运行中心状态筛选与分页真实生效，两视图可切',
            'positive': [{'kind': 'flag', 'name': 'viewSwitched'},
                         {'kind': 'flag', 'name': 'filterApplied'},
                         {'kind': 'flag', 'name': 'pageTwo'}]},
 'UI-B05': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B05',
            'target': '深链五子情形：发布视图分页、裸链归一、返回一次、两条旧链重定向',
            'positive': [{'kind': 'flag', 'name': 'deepLinkRelease'},
                         {'kind': 'flag', 'name': 'normalizeRuns'},
                         {'kind': 'flag', 'name': 'backOnce'},
                         {'kind': 'flag', 'name': 'legacyReleases'},
                         {'kind': 'flag', 'name': 'legacyPipelines'}]},
 'UI-B06': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B06',
            'target': '组件详情 11 个 Tab 全部可切换且 URL 同步',
            'positive': [{'kind': 'flag', 'name': 'allTabsReached'},
                         {'kind': 'count', 'name': 'tabs', 'value': 11}]},
 'UI-B07': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B07 / '
                    'software-distribution-platform-docs/console/features/ui-04-pipeline-modes.md '
                    '§6.1 D1',
            'target': '流水线 UI 新建/改名/删除，409 verdict 原样渲染',
            'positive': [{'kind': 'flag', 'name': 'created'},
                         {'kind': 'flag', 'name': 'renamed'},
                         {'kind': 'flag', 'name': 'deleteConfirmed'},
                         {'kind': 'flag', 'name': 'verdictRendered'}]},
 'UI-B08': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B08',
            'target': '总览待办卡深链到对应视图且筛选真实生效',
            'positive': [{'kind': 'flag', 'name': 'cardDeepLink'},
                         {'kind': 'flag', 'name': 'filterEffective'}]},
 'UI-B09': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B09',
            'target': '灰度发布 pause / promote / rollback 三动作均发真实请求并推进状态',
            'positive': [{'kind': 'flag', 'name': 'paused'},
                         {'kind': 'flag', 'name': 'promoted'},
                         {'kind': 'flag', 'name': 'rolledBack'}]},
 'UI-B10': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B10',
            'target': '运行监控审批弹窗可填意见并提交，阶段状态更新',
            'positive': [{'kind': 'flag', 'name': 'dialogOpened'},
                         {'kind': 'flag', 'name': 'decisionSent'},
                         {'kind': 'flag', 'name': 'stageUpdated'}]},
 'UI-B11': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B11',
            'target': 'Modal/Drawer/HighRiskConfirm/TriggerRunDialog 四态可循环且 DOM 无残留',
            'positive': [{'kind': 'flag', 'name': 'reopenedClean'},
                         {'kind': 'count', 'name': 'components', 'value': 4}]},
 'UI-B12': {'suite': 'UI-B',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§三 UI-B12',
            'target': '双主题与灰阶切换后图标形状可辨、文字对比度达标',
            'positive': [{'kind': 'flag', 'name': 'themeToggled'},
                         {'kind': 'flag', 'name': 'grayToggled'},
                         {'kind': 'flag', 'name': 'contrastOk'}]},
 'UI-S00': {'suite': 'UI-S',
            'artifact': True,
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§四 UI-S00 / '
                    'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§2',
            'target': '16 组视图的四态 + 无权限态均有可执行触发方式，截图与用例一一映射',
            'positive': [{'kind': 'flag', 'name': 'mappingComplete'},
                         {'kind': 'count', 'name': 'views', 'value': 16}]},
 'UI-S01': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§1 加载态',
            'target': '首次请求期间呈现加载中，成功后消失',
            'positive': [{'kind': 'flag', 'name': 'sawLoading'}],
            'precondition': 'injected'},
 'UI-S02': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§1 空态',
            'target': '200 且数据为空时呈现空态文案与引导动作',
            'positive': [{'kind': 'text', 'value': '暂无运行记录'}],
            'precondition': 'injected'},
 'UI-S03': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§1 错误态 + '
                    'software-distribution-platform-docs/console/features/ui-05-page-layouts.md '
                    '§7.9「不伪装成无用户」',
            'target': 'API 500 时呈现错误摘要与重试入口，不回落为空态',
            'positive': [{'kind': 'text', 'value': '加载失败'}, {'kind': 'text', 'value': '重试'}],
            'forbidden': [{'kind': 'text', 'value': '暂无运行记录'},
                          {'kind': 'text', 'value': 'injected 500'}],
            'precondition': 'injected'},
 'UI-S04': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§1 成功态',
            'target': '正常响应下数据渲染行数与响应条数一致，徽章枚举符合契约',
            'positive': [{'kind': 'flag', 'name': 'rowsMatchApi'},
                         {'kind': 'flag', 'name': 'badgesConform'}]},
 'UI-S05': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/ui-05-page-layouts.md '
                    '§7.9「API 403 → §8.2 错误态：操作被拒绝，请申请…」',
            'target': 'API 403 时就地呈现拒绝原因与申请引导，不全局跳页、不暴露原始错误体',
            'positive': [{'kind': 'text', 'value': '操作被拒绝'}, {'kind': 'text', 'value': '申请'}],
            'forbidden': [{'kind': 'text', 'value': 'insufficient permission'},
                          {'kind': 'url', 'value': '/forbidden'}],
            'precondition': 'injected'},
 'UI-S06': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§3 403 三策略',
            'target': '隐藏与可点后拦截两种已实现策略各有正向证据',
            'positive': [{'kind': 'flag', 'name': 'hiddenStrategy'},
                         {'kind': 'flag', 'name': 'interceptStrategy'}]},
 'UI-S07': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§3.2 权限判定顺序',
            'target': '无权限用户不发列表请求，有权限用户发请求',
            'positive': [{'kind': 'flag', 'name': 'noListRequestForbidden'},
                         {'kind': 'flag', 'name': 'listRequestAllowed'}]},
 'UI-S08': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/ui-05-page-layouts.md '
                    '§制品库错误态',
            'target': '制品库拉取失败呈现错误态与重试',
            'positive': [{'kind': 'text', 'value': '加载失败'}, {'kind': 'text', 'value': '重试'}],
            'precondition': 'injected',
            'knownGap': True},
 'UI-S09': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/ui-05-page-layouts.md '
                    '§日志区 / '
                    'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§4',
            'target': '日志区面板渲染且空态文案呈现',
            'positive': [{'kind': 'flag', 'name': 'logPanelPresent'},
                         {'kind': 'flag', 'name': 'logEmpty'}]},
 'UI-S10': {'suite': 'UI-S',
            'spec': 'software-distribution-platform-docs/console/features/CONSOLE-FRONTEND-FIVES-STATES-2026-10-11.md '
                    '§1.1 灰阶可辨',
            'target': '灰阶开关可逆，五态图标形状可辨',
            'positive': [{'kind': 'flag', 'name': 'grayToggled'},
                         {'kind': 'flag', 'name': 'shapesDistinct'}]},
 'UI-V01': {'suite': 'UI-V',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§五 UI-V01',
            'target': '每基线记录场景/视口/驱动/稳定时刻/sha256，首版由人确认',
            'positive': [{'kind': 'field', 'name': 'baselinePresent', 'value': True},
                         {'kind': 'field', 'name': 'confirmedBy', 'notValue': None}],
            'knownGap': True},
 'UI-V02': {'suite': 'UI-V',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§五 UI-V02',
            'target': '比对产出 actual_sha256 与机器可判 diff_metric，超阈值 fail',
            'positive': [{'kind': 'field', 'name': 'diffMetricPresent', 'value': True},
                         {'kind': 'field', 'name': 'verdictMachineDecidable', 'value': True}]},
 'UI-V03': {'suite': 'UI-V',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§五 UI-V03',
            'target': '漂移有归因、决策与人审记录，禁止把更新基线当修测试',
            'positive': [{'kind': 'field', 'name': 'causeRecorded', 'value': True},
                         {'kind': 'field', 'name': 'reviewer', 'notValue': None}],
            'knownGap': True},
 'UI-V04': {'suite': 'UI-V',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§五 UI-V04',
            'target': '每步截图带 sha256 / 基线引用 / 场景 id / 比对指标',
            'positive': [{'kind': 'flag', 'name': 'screenshotFieldsComplete'}]},
 'UI-V05': {'suite': 'UI-V',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§五 UI-V05',
            'target': '基线与容差受 protected_paths 保护，评审绑 commit',
            'positive': [{'kind': 'field', 'name': 'protectedPaths', 'value': True},
                         {'kind': 'field', 'name': 'commitBinding', 'value': True}],
            'knownGap': True},
 'UI-F01': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F01',
            'target': 'UI 建组件与对接环境后在树/列表可见可选',
            'positive': [{'kind': 'flag', 'name': 'componentVisible'},
                         {'kind': 'flag', 'name': 'envVisible'}]},
 'UI-F02': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F02',
            'target': '日常流水线编排/触发/监控/日志，阶段卡全绿并部署测试环境',
            'positive': [{'kind': 'flag', 'name': 'stageGreen'},
                         {'kind': 'flag', 'name': 'deployed'},
                         {'kind': 'flag', 'name': 'logVisible'}],
            'knownGap': True},
 'UI-F03': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F03',
            'target': '版本归档流水线产出版本包并进入制品库可复用',
            'positive': [{'kind': 'flag', 'name': 'versionBranch'},
                         {'kind': 'flag', 'name': 'archived'},
                         {'kind': 'flag', 'name': 'artifactAvailable'}]},
 'UI-F04': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F04',
            'target': '转测流水线消费制品库版本包并发布到转测环境',
            'positive': [{'kind': 'flag', 'name': 'versionConsumed'},
                         {'kind': 'flag', 'name': 'releasedToTest'}]},
 'UI-F05': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F05',
            'target': '生产流水线经审批门禁后发布到多套环境',
            'positive': [{'kind': 'flag', 'name': 'approvalGate'},
                         {'kind': 'flag', 'name': 'multiEnvReleased'}]},
 'UI-F06': {'suite': 'UI-F',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§六 UI-F06 / '
                    'software-distribution-platform-docs/console/features/ui-04-pipeline-modes.md '
                    '§6.2',
            'target': '异常分支可重试/重投/阶段跳过/灰度回滚，不卡死',
            'positive': [{'kind': 'flag', 'name': 'failureInjected'},
                         {'kind': 'flag', 'name': 'retried'},
                         {'kind': 'flag', 'name': 'rolledBack'}],
            'knownGap': True},
 'UI-P01': {'suite': 'UI-P',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§七 UI-P01',
            'target': '非 admin 打开 /admin/* 统一跳 forbidden 且不渲染管理内容',
            'positive': [{'kind': 'url', 'value': '/forbidden'},
                         {'kind': 'flag', 'name': 'adminContentHidden'}]},
 'UI-P02': {'suite': 'UI-P',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§七 UI-P02',
            'target': '非 orgAdmins 跳 forbidden，组织管理员进入且卡片渲染',
            'positive': [{'kind': 'flag', 'name': 'forbiddenForNonAdmin'},
                         {'kind': 'flag', 'name': 'enteredForOrgAdmin'}],
            'knownGap': True},
 'UI-P03': {'suite': 'UI-P',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§七 UI-P03',
            'target': '清 session 后跳登录并带 redirect，登录后回跳原路径',
            'positive': [{'kind': 'url', 'value': '/user/login'},
                         {'kind': 'url', 'value': 'redirect'},
                         {'kind': 'flag', 'name': 'redirectBack'}]},
 'UI-P04': {'suite': 'UI-P',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§七 UI-P04',
            'target': '密码登录、首登改密、登出与 SSO 回调均可建立会话且不泄露凭据',
            'positive': [{'kind': 'flag', 'name': 'passwordLogin'},
                         {'kind': 'flag', 'name': 'firstLoginChange'},
                         {'kind': 'flag', 'name': 'ssoCallback'}]},
 'UI-P05': {'suite': 'UI-P',
            'spec': 'software-distribution-platform-docs/plans/console-ui-verification-testcases.md '
                    '§七 UI-P05 / E1',
            'target': '认证旁路结果显式标注 authBypassed 且与真实认证分册留存',
            'positive': [{'kind': 'flag', 'name': 'authBypassed'},
                         {'kind': 'flag', 'name': 'manifestSeparated'}]}}

SUITES = {'UI-B': 12, 'UI-S': 10, 'UI-V': 5, 'UI-F': 6, 'UI-P': 5}

EVIDENCE_KEYS: dict[str, Callable[[dict[str, Any], dict[str, Any]], bool]] = {
    "text": lambda p, c: str(c.get("text") or "").find(str(p.get("value") or "")) >= 0,
    "url": lambda p, c: str(c.get("url") or "").find(str(p.get("value") or "")) >= 0,
    "api": lambda p, c: any(
        (not p.get("value") or p["value"] in call.get("path", ""))
        and (
            call.get("status") == p["status"]
            if p.get("status") is not None
            else 200 <= call.get("status", 0) < 400
        )
        for call in (c.get("apiCalls") or [])
    ),
    "flag": lambda p, c: (c.get("flags") or {}).get(p.get("name")) is True,
    "count": lambda p, c: (c.get("counts") or {}).get(p.get("name"), 0) >= p["value"],
    "field": lambda p, c: (
        (c.get("meta") or {}).get(p.get("name")) == p["value"]
        if "value" in p
        else (c.get("meta") or {}).get(p.get("name")) != p.get("notValue")
    ),
    "shaRef": lambda p, c: bool((c.get("meta") or {}).get("sha256"))
    and (c.get("meta") or {}).get("sha256")
    == (c.get("meta") or {}).get("referenceSha256"),
}


def _check_item(case_id: str, predicate: dict[str, Any], label: str) -> str | None:
    kind = predicate.get("kind")
    if kind not in EVIDENCE_KEYS:
        return f"{case_id}: {label} uses unknown evidence kind {kind}"
    if kind in {"text", "url", "api"}:
        if kind == "api" and not predicate.get("value"):
            return f"{case_id}: {label} api requires a path value"
        if kind != "api" and not predicate.get("value"):
            return f"{case_id}: {label} value is empty"
    if kind == "flag" and not predicate.get("name"):
        return f"{case_id}: {label} flag requires name"
    if kind == "count" and (
        not predicate.get("name") or not isinstance(predicate.get("value"), int)
    ):
        return f"{case_id}: {label} count parameters incomplete"
    if kind == "field" and (
        not predicate.get("name")
        or ("value" not in predicate and "notValue" not in predicate)
    ):
        return f"{case_id}: {label} field parameters incomplete"
    return None


def assert_contract(ids: list[str] | tuple[str, ...]) -> None:
    """Reject missing specs, absent positive evidence, and unknown evidence kinds."""
    errors: list[str] = []
    for case_id in ids:
        criterion = CRITERIA.get(case_id)
        if criterion is None:
            errors.append(f"{case_id}: contract missing")
            continue
        if not criterion.get("spec"):
            errors.append(f"{case_id}: missing spec reference")
        if not criterion.get("target"):
            errors.append(f"{case_id}: missing target description")
        if criterion.get("suite") not in SUITES:
            errors.append(f"{case_id}: invalid or missing suite")
        positive = criterion.get("positive") or []
        if not positive:
            errors.append(f"{case_id}: no positive evidence")
        else:
            for predicate in positive:
                error = _check_item(case_id, predicate, "positive")
                if error:
                    errors.append(error)
        for predicate in criterion.get("forbidden") or []:
            error = _check_item(case_id, predicate, "forbidden")
            if error:
                errors.append(error)
    if errors:
        raise ValueError("contract validation failed:\n  " + "\n  ".join(errors))


def assert_coverage() -> dict[str, Any]:
    """Ensure registered cases match the plan counts; no silent under-running."""
    counted = [c for c in CRITERIA.values() if not c.get("artifact")]
    total = sum(SUITES.values())
    errors: list[str] = []
    if len(counted) != total:
        errors.append(f"contract count {len(counted)} != planned {total}")
    for suite, expected in SUITES.items():
        actual = sum(1 for c in counted if c.get("suite") == suite)
        if actual != expected:
            errors.append(f"{suite}: contract {actual}, planned {expected}")
    if errors:
        raise ValueError("coverage validation failed:\n  " + "\n  ".join(errors))
    return {"total": total, "suites": dict(SUITES)}


def verdict(case_id: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """The only place where an observation becomes a pass/fail verdict."""
    criterion = CRITERIA.get(case_id)
    if criterion is None:
        raise KeyError(f"unknown contract case: {case_id}")
    if criterion.get("precondition") == "injected" and not ctx.get("injected"):
        return {
            "ok": False,
            "reason": "injection not observed",
            "spec": criterion["spec"],
            "target": criterion["target"],
            "positive": [],
            "forbidden": [],
        }
    positives = [
        {**p, "hit": bool(EVIDENCE_KEYS[p["kind"]](p, ctx))}
        for p in criterion["positive"]
    ]
    negatives = [
        {**p, "hit": bool(EVIDENCE_KEYS[p["kind"]](p, ctx))}
        for p in (criterion.get("forbidden") or [])
    ]
    return {
        "ok": all(p["hit"] for p in positives) and not any(p["hit"] for p in negatives),
        "spec": criterion["spec"],
        "target": criterion["target"],
        "positive": positives,
        "forbidden": negatives,
        "injected": bool(ctx.get("injected")),
        "knownGap": bool(criterion.get("knownGap")),
    }
