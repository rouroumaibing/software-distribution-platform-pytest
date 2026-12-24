# test_ssh_alert_rules.py 设计文档

## 1. 目的与定位

平台告警集成链路的**集群侧消费验证**（告警门控第二层）：PrometheusRule 下发 ≠ 被评估，ServiceMonitor 创建 ≠ 被抓取，告警 POST ≠ 被 Alertmanager 接收——本文件三条用例把每一步的"实际消费"落成可判定断言。第一层（规则文件语法/行为，本地 promtool）见 `test_ssh_ops_scripts.py`。

## 2. 被测链路

| 环节 | 对象 | 断言落点 |
| --- | --- | --- |
| 规则下发→评估 | PrometheusRule sdp-alerts（sdp-workflow） | rulefile 挂载进 prometheus-server（pod 名按 label 探测，不写死）+ `/api/v1/rules` 逐条 health=ok |
| 指标暴露→抓取 | ServiceMonitor hub-metrics（runner 退役后 chart 仅渲染 hub-metrics） | `/api/v1/query?query=up` job=hub =1；`sdp_hub_http_requests_total` 序列非空。查询经 svc ClusterIP 在节点直连 curl（kube-prometheus-stack 镜像无 curl） |
| 告警投递→接收 | Alertmanager（monitoring ns） | 探针告警 POST 后 active，释放后 active 视图无残留 |

## 3. 前提与 SKIP 语义

- 模块级 fixture 探测 monitoring.coreos.com/v1 三 CRD（ServiceMonitor/PrometheusRule/Alertmanager）+ Prometheus pod/svc 与 Alertmanager svc 存在性，任一缺失整组 skip（裸集群形态是合法部署形态，对应部署配置 `alerting_rules_enabled=false`）。
- 指标抓取用例对 hub-metrics ServiceMonitor 的在位断言是 **`assert` 而非 skip**：CRD 已在位而 SM 缺失属部署坏掉（chart 模板必渲染），不应静默跳过。

## 4. 期望值来源（authority-first）

- 规则组名与告警名：本地规则真源 `scripts/alerting/sdp-alerts.yaml`（三仓 sha256 对账副本），**不从集群现状回抄**。
- 抓取目标：chart 渲染的 ServiceMonitor（hub-metrics；hub chart `templates/servicemonitor.yaml` 渲染 `{{ .Values.basic.component }}-metrics`）。
- Alertmanager 探针告警：自造自清（`endsAt` 拉远/拉过），不依赖预置告警内容；释放时 label set 必须与入库告警完全一致（fingerprint 由 label set 派生，缺标签即新告警）。
- runner 侧旧镜像仅暴露 controller-runtime 基础指标（`sdp_runner_*` 需指标 registry 修复随版本包发车），故 runner 只断言 up、不断言业务序列。

## 5. 完备性核对

| 维度 | 结论 |
| --- | --- |
| 断言完备性 | 每环节都断言"运行面"（API 查询/pod 内文件）而非对象存在性；期望值带来源 |
| 状态完备性 | 探针告警自造自清；监控栈缺失 skip 而非 setup error；非 JSON 响应 fail 带原文前缀 |
| 接口完备性 | 全走 deploy_ssh_executor 既有接口；查询结果回本地 json 解析（节点引号层零信任） |
| 层次一致性 | 只读集群 + 本地断言；写操作仅探针告警且闭环回收 |
| 可靠性 | svc/pod 名探测不写死（`*-operated` headless 对端排除）；无 heredoc |
| 可测试性 | 三用例乱序独立；共享 module 级探测 fixture |
| 可调试性 | 失败信息携带 API 原文片段与实际评估清单 |

## 6. 边界与非目标

- receivers 真实投递目标（webhook/邮件/IM）不在本用例：投递目标属环境级配置（AlertmanagerConfig CR 通道，模板见 hub 仓 `scripts/alerting/`；测试环境经 config `alerting_delivery_webhook_url` 由部署用例接线，生产环境经 console 落 hub 数据库——链路见 docs 仓 `shared/alerting-rules-design.md` §2.4）；真实投递以目标系统收到为准，端到端投递验证属部署后运维验证。
- runner `sdp_runner_*` 业务指标序列断言待指标 registry 修复随版本包发车后补入。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：三用例（规则评估健康度 / 指标抓取 up+series / Alertmanager 收发闭环）真跑通过 | CCE 全栈监控（prometheus-server + alertmanager）就位；ServiceMonitor 双对象经 chart 渲染对账落地；hub 指标 series=8 实测 |
| 2026-12-24 | 对账同步：runner 退役为纯 exec 镜像后 chart 仅渲染 hub-metrics，删 runner-metrics / job=runner 断言描述（代码早已收敛，pytest#26）；prometheus pod 名改「按 label 探测」；curl 路径改「节点直连 svc ClusterIP」；SM 在位断言口径明确为 assert 而非 skip | hub chart `servicemonitor.yaml`；pytest#26 |
