"""SSH-layer acceptance tests for the cluster-side alerting integration.

Layer-2 of the alerting gating design: once a live monitoring stack exists
(prometheus-operator CRDs + Prometheus instance), the platform's alert rules
and metric surfaces must be *actually consumed* by it — a deployed object is
not proof of evaluation, so every gate here queries the running Prometheus /
Alertmanager instead of trusting object existence alone.

Stack identity (probed, never assumed):

- Prometheus pod: first pod in ``monitoring`` whose name contains
  ``prometheus-server``; queries go through the in-pod curl against the
  ``prometheus-server`` service (the headless ``*-operated`` peer serves no
  API). Responses come back over SSH and are parsed locally — the deploy
  node's quoting layers are never trusted with JSON one-liners.
- Alertmanager: the ``alertmanager`` service (``*-operated`` excluded).

Expected values (authority-first):

- rule/alert names and group name come from the local rules truth
  ``scripts/alerting/sdp-alerts.yaml`` (three-repo sha256-reconciled copy);
- scrape targets come from the chart's ServiceMonitor objects
  (hub-metrics / runner-metrics);
- the Alertmanager probe alert is self-created and self-released
  (``endsAt`` forced into the past) — the probe never depends on any
  pre-existing alert content.

SKIP semantics: no prometheus-operator CRDs on the cluster → the whole
alerting stack cannot exist, all tests skip rather than error (deployment
config ``alerting_rules_enabled=false`` is the legitimate bare-cluster form).
ServiceMonitor-based tests additionally skip when the platform ServiceMonitor
objects are absent (alerting_metrics disabled).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from testkit.ssh.executor import SSHExecutor

pytestmark = [pytest.mark.ssh]

PYTEST_ROOT = Path(__file__).parents[2]
RULES_TRUTH = PYTEST_ROOT / "scripts" / "alerting" / "sdp-alerts.yaml"

SDP_NS = "sdp-workflow"
MONITORING_NS = "monitoring"
PROBE_ALERT = "SdpE2EPipelineTestAlert"
KUBECTL_TIMEOUT = 60


def _crds_present(executor: SSHExecutor) -> bool:
    r = executor.execute(
        "kubectl get crd servicemonitors.monitoring.coreos.com "
        "prometheusrules.monitoring.coreos.com alertmanagers.monitoring.coreos.com "
        ">/dev/null 2>&1 && echo CRDS-OK",
        timeout=KUBECTL_TIMEOUT,
    )
    return "CRDS-OK" in r.stdout


def _identifiers(executor: SSHExecutor) -> tuple[str, str, str]:
    """(prometheus pod, prometheus svc, alertmanager svc) 名探测；缺组件即 skip。

    两种发行形态命名并存：CCE 插件（prometheus-server-0 / prometheus-server /
    alertmanager）与 kube-prometheus-stack（prometheus-<release>-prometheus-0 /
    kube-prometheus-stack-prometheus / kube-prometheus-stack-alertmanager）。
    pod 按 label 选择器、svc 按 name 子串（排除 -operated headless 对端）。
    """
    pod = executor.execute(
        "kubectl get pods -n " + MONITORING_NS + " "
        "-l 'app.kubernetes.io/name in (prometheus, prometheus-operator)' "
        "-o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}' 2>/dev/null "
        "| awk '/prometheus/{print $1; exit}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    if not pod:
        # label 缺失的发行形态回退名字探测
        pod = executor.execute(
            "kubectl get pods -n " + MONITORING_NS + " --no-headers "
            "| awk '/prometheus/{print $1; exit}'",
            timeout=KUBECTL_TIMEOUT,
        ).stdout.strip()
    prom_svc = executor.execute(
        "kubectl get svc -n " + MONITORING_NS + " --no-headers -o name "
        # 排除同族组件：alertmanager/operator/kube-state-metrics/node-exporter
        # 的名字都含 prometheus 子串（kube-prometheus-stack-*），headless 对端
        # 为 -operated；剩下的才是 Prometheus API 服务
        "| awk '/alertmanager|operator|node-exporter|kube-state-metrics|operated/{next} "
        "/prometheus/{sub(/^service\\//, \"\"); print; exit}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    am_svc = executor.execute(
        "kubectl get svc -n " + MONITORING_NS + " --no-headers -o name "
        "| awk '/alertmanager/ && !/operated/{sub(/^service\\//, \"\"); print; exit}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    # prom_svc 探测可能先命中 alertmanager 名（kube-prometheus-stack-alertmanager
    # 含 prometheus 子串已被上表排除，这里防两行顺序反转的兜底）
    if "alertmanager" in prom_svc:
        prom_svc, am_svc = am_svc, prom_svc
    missing = [
        what
        for what, got in (("prometheus pod", pod), ("prometheus svc", prom_svc), ("alertmanager svc", am_svc))
        if not got
    ]
    if missing:
        pytest.skip(f"monitoring stack incomplete on cluster: missing {missing}")
    # API 访问锚点 = svc ClusterIP：节点直连可达所有 ClusterIP，与发行形态无关
    # （kube-prometheus-stack 的 prometheus 镜像是精简基底、无 curl，exec 手段
    # 不可用——CCE 定制镜像才有）。逐个查询（jsonpath 换行分隔符过 SSH 层不可靠）。
    prom_ip = executor.execute(
        "kubectl get svc -n " + MONITORING_NS + f" {prom_svc} "
        "-o jsonpath='{.spec.clusterIP}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    am_ip = executor.execute(
        "kubectl get svc -n " + MONITORING_NS + f" {am_svc} "
        "-o jsonpath='{.spec.clusterIP}'",
        timeout=KUBECTL_TIMEOUT,
    ).stdout.strip()
    return {"pod": pod, "prom_svc": prom_svc, "prom_ip": prom_ip, "am_svc": am_svc, "am_ip": am_ip}


def _prom_api(executor: SSHExecutor, ids: dict, path: str) -> dict:
    r = executor.execute(
        f"curl -s -m 20 http://{ids['prom_ip']}:9090{path}",
        timeout=KUBECTL_TIMEOUT,
    )
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostics only
        pytest.fail(f"prometheus api {path} returned non-json: {r.stdout[:200]} ({exc})")


def _rules_truth() -> tuple[str, list[str]]:
    """(group name, alert names) from the sha256-reconciled rules truth."""
    data = yaml.safe_load(RULES_TRUTH.read_text())
    group = data["groups"][0]["name"]
    alerts = [r["alert"] for r in data["groups"][0]["rules"] if "alert" in r]
    assert alerts, f"rules truth has no alert entries: {RULES_TRUTH}"
    return group, alerts


def _am_api(executor: SSHExecutor, ids: dict, method: str, path: str, body: str) -> str:
    r = executor.execute(
        f"curl -s -m 20 -X{method} -H 'Content-Type: application/json' -d '{body}' "
        f"http://{ids['am_ip']}:9093{path}",
        timeout=KUBECTL_TIMEOUT,
    )
    return r.stdout.strip()


@pytest.fixture(scope="module")
def monitoring(deploy_ssh_executor: SSHExecutor) -> Iterator[tuple[SSHExecutor, dict]]:
    if not _crds_present(deploy_ssh_executor):
        pytest.skip("cluster lacks prometheus-operator CRDs (bare-cluster form)")
    ids = _identifiers(deploy_ssh_executor)
    yield deploy_ssh_executor, ids


def test_sdp_alert_rules_present_and_healthily_evaluated_by_prometheus(monitoring) -> None:
    """sdp-alerts 规则文件挂载进 Prometheus 且逐条健康评估（health=ok）。

    对象存在 ≠ 被消费：对象在位只说明 helm 渲染成功，还须 ruleSelector 命中、
    operator 生成 rulefile、Prometheus 实际加载——三步中任何一步缺位，
    /api/v1/rules 都看不到对应规则。期望值（组名/规则名）取自本地规则真源
    scripts/alerting/sdp-alerts.yaml，非集群现状回抄。
    """
    executor, ids = monitoring
    r = executor.execute(
        f"kubectl get prometheusrule sdp-alerts -n {SDP_NS} -o name",
        timeout=KUBECTL_TIMEOUT,
    )
    assert "prometheusrule.monitoring.coreos.com/sdp-alerts" in r.stdout, (
        f"PrometheusRule sdp-alerts not deployed:\n{r.stdout}\n{r.stderr}"
    )

    group, alert_names = _rules_truth()

    # rulefile 挂载点目录名随发行形态而异（CCE=prometheus-server-rulefiles-0，
    # kube-prometheus-stack=prometheus-<release>-rulefiles-0），递归查文件名。
    ls = executor.execute(
        f"kubectl exec -n {MONITORING_NS} {ids['pod']} -- find /etc/prometheus/rules/ -name '*sdp-alerts*'",
        timeout=KUBECTL_TIMEOUT,
    )
    assert "sdp-alerts" in ls.stdout, (
        f"rulefile for sdp-alerts not mounted into prometheus pod:\n{ls.stdout}"
    )

    data = _prom_api(executor, ids, "/api/v1/rules")
    groups = {g["name"]: g for g in data["data"]["groups"]}
    assert group in groups, f"rule group {group} absent from evaluation: {sorted(groups)}"
    evaluated = {r["name"]: r["health"] for r in groups[group]["rules"]}
    for name in alert_names:
        assert name in evaluated, f"alert {name} not evaluated (mounted but unloaded?)"
        assert evaluated[name] == "ok", f"alert {name} health={evaluated[name]}"


def test_sdp_service_metrics_scraped_with_up_targets_and_hub_series(monitoring) -> None:
    """hub/runner 指标面被 Prometheus 抓取：targets up 且 hub 业务指标入库。

    ServiceMonitor 存在 ≠ 抓取成立（svc selector 错配/端点空/targetPort 拒连
    都会让 target 不出现或 down），故断言直接落在查询面：up=1 + sdp_hub_* 序列
    非空。runner 侧旧镜像仅暴露 controller-runtime 基础指标（sdp_runner_* 需
    指标 registry 修复随版本包发车），故 runner 只断言 up、不断言业务序列。
    """
    executor, ids = monitoring
    r = executor.execute(
        f"kubectl get servicemonitor hub-metrics runner-metrics -n {SDP_NS} -o name",
        timeout=KUBECTL_TIMEOUT,
    )
    assert "servicemonitor.monitoring.coreos.com/hub-metrics" in r.stdout and (
        "servicemonitor.monitoring.coreos.com/runner-metrics" in r.stdout
    ), f"platform ServiceMonitors not deployed:\n{r.stdout}\n{r.stderr}"

    up = _prom_api(executor, ids, "/api/v1/query?query=up")
    health = {
        s["metric"].get("job"): s["value"][1]
        for s in up["data"]["result"]
        if s["metric"].get("job") in ("hub", "runner-metrics")
    }
    assert health.get("hub") == "1", f"hub metrics target not up: {health}"
    assert health.get("runner-metrics") == "1", f"runner metrics target not up: {health}"

    series = _prom_api(
        executor, ids, "/api/v1/query?query=sdp_hub_http_requests_total"
    )
    assert len(series["data"]["result"]) >= 1, (
        "hub business metric sdp_hub_http_requests_total absent from prometheus "
        "(scrape up but exposition empty)"
    )


def test_alertmanager_ingests_then_releases_sdp_e2e_test_alert(monitoring) -> None:
    """Alertmanager 投递链路端到端：测试告警入库为 active，释放后无残留。

    路由是否真的投递到 receiver 由 alertmanager 配置决定（CCE 默认 null
    receiver），本用例门控的是「告警能进 Alertmanager 且能被清理」这一层；
    receivers 配置真源见 hub 仓 scripts/alerting/（AlertmanagerConfig 通道）。
    探针告警自造自清，不依赖任何预置告警内容。
    """
    executor, ids = monitoring

    body = json.dumps(
        [
            {
                "labels": {
                    "alertname": PROBE_ALERT,
                    "severity": "warning",
                    "job": "sdp-e2e",
                },
                "annotations": {"summary": "pytest end-to-end delivery verification"},
                "endsAt": "2030-01-01T00:00:00Z",
            }
        ]
    )
    _am_api(executor, ids, "POST", "/api/v2/alerts", body)

    active = json.loads(
        executor.execute(
            f"curl -s -m 20 http://{ids['am_ip']}:9093/api/v2/alerts",
            timeout=KUBECTL_TIMEOUT,
        ).stdout
    )
    probe = [a for a in active if a["labels"].get("alertname") == PROBE_ALERT]
    assert any(a["status"]["state"] == "active" for a in probe), (
        f"probe alert not ingested as active: {probe}"
    )

    # 释放：endsAt 置过去时刻，Alertmanager 立即转入 resolved，active 视图无残留。
    # labels 必须与入库告警完全一致——fingerprint 由 label set 派生，缺一个标签
    # 就是一条新告警，原探针永远 active。
    _am_api(
        executor,
        ids,
        "POST",
        "/api/v2/alerts",
        json.dumps(
            [
                {
                    "labels": {"alertname": PROBE_ALERT, "severity": "warning", "job": "sdp-e2e"},
                    "endsAt": "2020-01-01T00:00:00Z",
                }
            ]
        ),
    )
    remaining = json.loads(
        executor.execute(
            f"curl -s -m 20 http://{ids['am_ip']}:9093/api/v2/alerts",
            timeout=KUBECTL_TIMEOUT,
        ).stdout
    )
    still_active = [
        a
        for a in remaining
        if a["labels"].get("alertname") == PROBE_ALERT and a["status"]["state"] == "active"
    ]
    assert not still_active, f"probe alert still active after release: {still_active}"
