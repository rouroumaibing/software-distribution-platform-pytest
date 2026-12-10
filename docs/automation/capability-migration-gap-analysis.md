# CAPABILITY-MIGRATION：env 仓运维/验证能力迁移缺口分析

> **Phase 0.5 产物**（automation-task-execution 协议）。任务：env 仓五类能力（test/ 场景测试、backup、cert 生命周期、alerting、image-prewarm）向 pytest / hub 仓迁移的方案与推演。
> **状态**：缺口分析完成，B 类集中提问待答复；未动手。

## 1. 任务骨架

- **目标**：① test/ 六个 E2E 场景脚本转 pytest 用例；② backup / cert 生命周期 / alerting 落 pytest 用例 + 脚本真源同步到 hub 仓；③ image-prewarm 依赖确认与处置。
- **完成判据**：三类运维能力真源迁入 hub 仓且有 pytest 用例覆盖；TestCase/api 首批场景用例冒烟跑通；image-prewarm 按 docs 裁定处置完毕。
- **运行前提**：云上部署节点（1.92.124.255）可达，hub API `https://www.sdpworkflow.com/api/v1` 活着——【待确认】当前环境可用性。
- **禁区**：CA key 不进集群（裁定）；不改用户脚本 svc.sh；三仓 chart 边界（Gateway 级资源不进 chart）。

## 2. 真源消解结果（docs 仓既有裁定，直接采用）

| 问题 | 真源裁定 | 出处 |
| --- | --- | --- |
| 备份内容 | 制品 PVC（主）+ PG 元数据 + 证书 secrets；harbor 镜像不备份；单机先解决有无，生产化随 O-29 | `shared/backup-restore.md`（2026-12-06 裁定） |
| 告警规则归属 | 规则文件置 **env 仓**；分级启用（warning→critical）；webhook 端点 `POST /api/v1/alerts/webhook` **未实现**，闭环止于 Alertmanager→人工 | `shared/alerting-rules-design.md` §2.2/§3 |
| image-prewarm | P-5/P-6 路线**不采用**（2026-12-08 用户拍板，Dragonfly 放弃）；预热 DS **建议废弃，env 仓删除待确认**；集群级工件真源=部署用例模板 | `plans/PERFORMANCE-100X.md` 变更历史 |
| 证书续期 | CA key 只在 `env/cert-build/certs/` 本地、不进集群（安全边界）——续期动作只能发生在 CA key 所在地 | STATUS §2（memory 权威） |

## 3. 事实核对（A 类自查，已完成）

1. `backup.sh`：备份对象=制品 PVC tar 流式 + `pg_dump -Fc` + 5 个证书 secret 导出；--remote none/ssh/s3；--keep 轮转；--dry-run 支持。**用户理解需修正：不是"存储产物机器的配置"，是制品本身 + 元数据 + secrets。**
2. `sdp-alerts.yaml`：**确认是 Prometheus 规则文件**（PromQL，critical/warning 两组）。sdp-alert-test.yaml = promtool 用例。集群当前**无 Prometheus**，规则无人评估。
3. `cert-renew.sh` / `cert-replace-ca.sh`：只换 www/harbor 公网域；依赖本地 CA key → **不能 chart 化为集群内 CronJob（会破坏 CA key 不进集群边界）**。
4. image-prewarm：全链（hub/runner/console/test/pytest）**零引用**；README §4 引用的 `../dragonfly` 目录已删（死链）；ca.key 已正确 gitignore。
5. pytest 侧 `TestCase/api`、`TestCase/ui` 均空 `.gitkeep`——test/ 六脚本无任何 pytest 对应物。

## 4. 缺口表与分流

| # | 缺口 | 类 | 处置 |
| --- | --- | --- | --- |
| G1 | "同步脚本到 hub 仓库"的形态：字面迁脚本目录，还是 chart 化（CronJob/ConfigMap），还是仅确立真源归属？ | **B** | 集中提问 |
| G2 | cert-renew 是否随迁（第一性约束：执行位置必须在 CA key 本地侧，只能迁"真源"不能迁"执行"） | **B** | 随 G1 澄清 |
| G3 | alerting 对接 Prometheus 的部署形态（kube-prometheus-stack 由谁装：部署用例 vs 环境手装）；PrometheusRule CRD 依赖 vs 裸 rule_file | **B** | 集中提问 |
| G4 | webhook 端点（O-5 已登记单独立项）是否纳入本轮 scope | **B** | 集中提问 |
| G5 | image-prewarm 删除确认（docs 裁定"待确认"） | **B** | 集中提问（低风险，git 可恢复） |
| G6 | 云上环境当前可用性（决定用例冒烟走真环境还是【未运行验证】） | **C** | Phase 1 探针 |
| G7 | e2e-*.sh 断言语义逐条转 pytest 断言（15+11+9 项）——脚本即契约，无文档偏差 | **A→C** | Phase 1 逐脚本静态转译 + 冒烟 |
| G8 | canary/example 用例依赖 kubectl + SWR 镜像资产（非纯 api 层）→ 用例归层（api vs ssh/node） | **A** | 按 pytest schema 三段（api/ssh/node）归位，方案阶段定 |
| G9 | cert-manager 路线是否作为长期形态纳入推演 | **D** | 默认：本轮不引入（规模过度，CA key 本地约束下无收益），标注待确认 |

### G1 双向正反论证（拟推：脚本真源迁 hub 仓，执行位置不变）

- **正方**：backup 脚本写死 5 个 secret 名、alerts 写死 3 组指标名、cert 脚本写死公网域——全部耦合于 chart/代码内部实现；真源分离时拓扑变更（secret 改名/指标重命名）下游**静默失效**。知识应跟随真源演进（与"修缺陷顺手扫同型写法"同一原理）。hub 仓是唯一发布物来源，运维面随平台版本演进可版本对齐。
- **反方**：hub 仓是 Go 服务仓，混入运维脚本会稀释仓职责；alerting-rules-design 明确裁定"规则文件置 env 仓"；T-5 裁定"集群级工件真源=部署用例模板"——迁移推翻两个既有裁定，需付出文档同步成本；env 仓作为"环境/运维杂物仓"的边界也自洽。
- **裁决建议**：迁真源到 hub 仓（如 `build/hub/ops/`），但**执行位置不变**（backup/cert-renew 仍跑部署节点，cert-renew 因 CA key 约束必须本地执行）；docs 两处裁定同步更新。推翻条件：用户明确"hub 仓只放服务代码"。

## 5. 推演摘要（一阶/二阶/三阶）

### 5.1 场景测试转用例

- 一阶：TestCase/api 空目录转正；契约回归可进 CI（ruff→collect→冒烟链已有）。
- 二阶：e2e-common.sh 的 token 换取/断言骨架在 pytest 需按 `common/contract_runner.py` 先例重实现；**切流点要定**（shell 版废弃时机），否则两套并行漂移；canary/example 依赖 kubectl+镜像资产，归 ssh/node 层而非 api 层。
- 三阶：gate-cloud 的"串行编排 + RESULT 行判定"语义被 pytest 分组/evidence-gate 替代后，云上验收从人工跑脚本变为 CI 断言——长期看这是"验收即代码"，但短期 UI 用例仍空，页面级 E2E 不在本轮。
- 跨领域先例：录制→生成（协议备选路线）适用于 smoke 的 15 项契约（脚本即 trace 来源）。

### 5.2 备份

- 一阶：真源迁 hub 仓 + pytest 用例覆盖（dry-run + 真跑 + 恢复三步），backup-restore.md 的【未运行验证】转真验证。
- 二阶：**chart 化（CronJob）暂缓**——与 artifact s3 驱动演进二次耦合（hub 制品切 s3 后备份对象收敛为 PG+secrets，chart 化 tar 逻辑作废）；O-29 生产化时一并定形态。节点侧维持 cron 形态。
- 三阶：若本轮 chart 化，RBAC 扩张（exec pods/读 secrets）+ 备份凭据进集群 = 安全面扩大，收益仅"不依赖节点 cron"——复杂度不划算。
- 跨领域先例：postgres-operator/gitlab chart 的备份随形态演进交付，但都以存储后端定案为前提。

### 5.3 证书生命周期

- 第一性原理：证书本质=时限性凭据，需要新鲜度管理组件；行业终态=cert-manager。**但本体系 CA key 有意本地化（不进集群），续期必须发生在 CA key 侧**——这决定了 cert-renew 的正确形态是"本地/节点脚本 + 真源在 hub 仓"，而非集群自动续期。
- 一阶：脚本真源迁 hub 仓，续期/换 CA 流程进 pytest（ssh 用例可验证 renew 产物有效性）。
- 二阶：cert-manager + CA issuer 路线在 CA key 本地化约束下无收益（仍需人工管 CA key），且引入 CRD+controller 常驻——G9 默认不做。
- 三阶：若将来 CA key 上 KMS/Vault，cert-manager 才有价值；当前记入 O-29 远期。

### 5.4 告警

- 一阶：规则文件真源迁 hub 仓（随 G1）；promtool check/test 进 CI（pytest CI 或 hub 仓 hook）——**指标名漂移防线**（规则引用 hub/runner 指标名，指标改名规则静默失效，与 G1 根因同构）。
- 二阶：对接 Prometheus 需先有 Prometheus——kube-prometheus-stack 属集群级基础设施，不进三仓 chart（与 Gateway 边界同逻辑），由 pytest 部署用例模板承担（真源模式与 gateway 一致）；PrometheusRule CRD 依赖 operator，裸 rule_file 由 ConfigMap+sidecar 或节点挂载——默认裸 rule_file（少一层 CRD 依赖）。
- 三阶：告警闭环要"主动可发现"入 hub 通知流，须实现 `POST /api/v1/alerts/webhook`（O-5，鉴权组+webhook token）——本轮做不做见 G4；不做则闭环止于 Alertmanager→人工，价值折半。
- 跨领域先例：prometheus-operator 生态规则随应用 chart 交付（keycloak 子 chart 已有 prometheusRule.enabled 先例），但其前提是 operator 在位——本平台未装，硬依赖违反"监控旁路可选"。

### 5.5 image-prewarm

- 一阶：删除 env 仓 image-prewarm/（docs 已裁定"建议废弃、删除待确认"），死链（../dragonfly）一并消除。
- 二阶：P-6 从部署面消失，PERFORMANCE-100X 变更历史留档（历史不删）；无代码引用，零功能影响。
- 三阶：无。探针期结论（Dragonfly 拓扑成本）已在 docs 留档，重启路线有据可查。

## 6. B 类集中提问（已发 AskUserQuestion，答复后进 Phase 1）

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：真源消解 + 缺口表 G1–G9 + 三层推演 | automation-task-execution Phase 0.5 |
| 2026-12-10 | 迁移收口：五类能力全部落地——test/ 四页面级 E2E 转译 pytest（api/ssh 层）、e2e-coordination 转译 `TestCase/ssh/test_sdp_coordination.py`（五项 HA 冒烟，4 passed + 1 门控 skip 云上真跑）、backup 远程 ssh/s3 形态真跑补齐（s3 对端=SeaweedFS 短生命周期网关，MinIO 开源版已归档停发）、cert/alerting 真源=hub 仓已落地（此前裁定）。env 仓退役条件达成：全仓代码/文档层 env 引用清零（RECONCILED_ASSETS 对账 env 可选化；sdp-node-ops.sh/public-images 注释去 env 化；docs 仓四处现状表述同步）。PG 兜底 tar 为节点本地离线备货源（registry-local 全量部署已将 postgres:16-alpine 备进 Harbor、pull 探针命中，无外部凭证依赖；先前「待 SWR 凭据恢复再迁移」表述为误判——SWR 只是 remote 模式历史默认值，local 模式备货靶子是集群内 Harbor） | 用户裁定「env 仓完全移除不影响」 |
