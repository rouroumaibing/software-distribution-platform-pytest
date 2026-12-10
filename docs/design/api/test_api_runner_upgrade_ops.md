# test_api_runner_upgrade_ops — runner 下发更新升级：审批闸、执行体拒绝、真实升级对账（O-1 验收面）

> 用例：`TestCase/api/test_api_runner_upgrade_ops.py`；
> 场景真源：docs 仓 `shared/install-upgrade-executor-design.md`（升级链终态：runner client-go patch 发起 + hub 对账判定）；
> 端点真源：hub `internal/target/handler/target.go`（POST /targets/:id/upgrade）、
> `internal/target/handler/agent_op.go`（approve/reject/台账）、`internal/target/service/agent_op.go`（状态机 + 双 sweep）；
> runner 侧语义真源：runner `internal/agentops/handler.go`（SelfUpgradeDisabled 显式 failed）、
> `build/runner/build.sh`（ldflags runnerVersion = imageTag，2026-12-08 E2E 实锤）。

## 1. 设计目的

覆盖「runner 下发更新升级」全链（docs 仓 install-upgrade-executor-design §2.2 流程图）在云上环境的可验收面：
下发（审批闸）→ 审批决策（approve/reject）→ claim 领取 → 执行体响应（disabled 显式拒绝 / enabled 真实 patch）
→ hub 对账终态（agent_version 匹配 succeeded / 超时 failed）。落地为 api 层用例：Tier A 四条（当前
selfUpgrade=off 形态全真跑）+ Tier B 一条（真实升级全链，环境开启后执行）。

## 2. 设计逻辑

- **审批闸（B4）是第一契约面**：`POST /targets/:id/upgrade` 返回 202 但 op 起始态是
  `pending_approval`（非 queued）——创建响应体直接断言；approve/reject 才是唯一合法出闸路径，
  对非 pending op 操作必须 409（`IsValidAgentOpTransition` 守卫）。
- **disabled 形态是合法运行形态而非缺陷**：chart `runner.selfUpgrade.enabled=false`（默认）注入
  `SDP_UPGRADE_DISABLED=true`，runner 收到 upgrade op **同步上报 failed**，message 精确为
  `"self-upgrade disabled on this runner (chart runner.selfUpgrade.enabled=false)"`
  （runner `handler.go executeUpgrade` 首分支）。期望值来源 = runner 代码，非实际行为回抄。
- **真实升级对账两端必须同源（本设计登记的部署链缺口裁定）**：对账要求 `op.Detail == 新 runner
  agent_version == 镜像 tag`（三者同为 imageTag，`SemVer.stamp` 形态）。`op.Detail` = hub env
  `PACKAGE_VERSION_RUNNER` ← package-versions ConfigMap runner key；而 chart 默认渲染链来自
  versions.yaml（裸 SemVer）——**裸 SemVer 与不可变镜像 tag 是两个版本命名空间**，若 CM runner key
  停留在裸值，patch 目标 `runner:26.12.0` 在 harbor 不存在且 ldflags 永远带 stamp，ReconcileUpgrade
  必然 mismatch（与 build.sh 2026-12-08 实锤的 ldflags 端问题同根）。**裁定**：版本矩阵 runner key
  是部署事实（部署期才产生实际可拉取 tag），部署链在 hub 部署时注入
  `--set packageVersions.runner=<runner 包内解析的 imageTag>`（deploy 用例固化，见 §6）；chart 裸值
  仅作 dev/kind 形态兜底。
- **Tier B 门控以环境自述为准**：ssh 探测 runner pod env `SDP_UPGRADE_DISABLED`（false 才跑）+
  CM runner key ≠ 当前 targets.agent_version（版本矩阵确有可升目标）。前提不满足 SKIP 并说明，
  不假跑。
- **升级轮询窗**：patch → rollout → 新 pod 重连 → 身份帧对账，正常分钟级；用例轮询上限 300s
  （hub 侧 15min sweep 是兜底语义，不是用例等待目标——超 300s 判失败并报出 op 当前态与
  targets.agent_version，避免用例挂 15min）。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_upgrade_op_enters_pending_approval_gate` | module fixture：在线 target（GET /targets，无在线 SKIP） | `POST /targets/:id/upgrade` | 202；`opType=="upgrade"`；`status=="pending_approval"`；`detail` 非空（=CM runner key，部署链真源）。**来源**：hub `queueAgentOp` + `AgentOpService.Create` B4 分支 |
| `test_rejected_upgrade_closes_with_reason_and_immutable_terminal` | 同上（自造新 op） | `POST /agent-ops/:id/reject {reason}` → 再 `approve` | reject 200；op `status=="failed"`、`message` 含 reason；随后 approve 409（终态不可变）。**来源**：`RejectUpgrade` / `errAgentOpTransition` |
| `test_approved_upgrade_fails_fast_when_self_upgrade_disabled` | 在线 target；探测 selfUpgrade disabled（ssh 读 runner pod env，enabled 则本用例 SKIP——disabled 是它的被测形态） | approve → 轮询台账（`GET /agent-ops/:id`） | approve 200 → queued；终态 `failed` 且 message 含 `"self-upgrade disabled"`；dispatched/running 中间态仅作路径观测记录（claim poll 间隔可能跳过，不作硬断言）。**来源**：runner `executeUpgrade` 首分支 message 常量 + hub claim 状态机 |
| `test_upgrade_endpoint_rejects_unknown_target_and_nonpending_ops` | 自造 reject 后的终态 op | `POST /targets/<uuid4>/upgrade`；对终态 op reject | 404（unknown target 先于建行拒绝）；409（非 pending）。**来源**：`queueAgentOp` 404 前置 + transition 守卫 |
| `test_real_upgrade_reconciles_succeeded_via_agent_version`（Tier B，门控） | ssh 探测：`SDP_UPGRADE_DISABLED` 非 true；CM runner key ≠ targets.agent_version；目标镜像在 harbor（节点 manifest 探测） | approve → 轮询 op 终态（300s） | 终态 `succeeded` 且 message 含 `"upgraded to"`；`GET /targets` 该 target `agent_version` == op detail（对账闭环证据）。**来源**：`ReconcileUpgrade`（agent_info 帧对账）+ install-upgrade-executor-design §2.2 |

## 4. 状态机与资源闭环

- op 状态机：`pending_approval → queued → dispatched → running → succeeded|failed`；
  reject 直达 `failed`。用例轮询只认终态（`succeeded|failed`），中间态仅作路径证据。
- 资源闭环：upgrade op 为终态不可变行，无删除 API——用例自造数据以终态留痕收口（与台账审计
  语义一致），不做删除清理；共享登录态 module 级，用例间乱序执行安全（各自自造 op）。
- Tier B 是**真实滚动升级**：替换共享环境 runner pod（瞬断窗秒级）。仅环境显式开启
  selfUpgrade 且版本矩阵备好目标镜像时执行；gate 探测不满足一律 SKIP。

## 5. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 「审批闸 / disabled 显式拒绝 / agent_version 对账」三机制与 docs 仓设计全文同名，不与 exec op 直连执行混用 |
| 状态完备性 | 五用例覆盖 pending_approval 出闸两路径 + 终态不可变 + 404/409 负例 + 真实对账正例；queued/dispatched 超时 sweep（10min/5min）不进用例（等待窗超测试预算，语义由 hub 单测承载） |
| 接口完备性 | 全走 HubClient 既有 login/get/post；无凭印象发明字段（detail/status/message 均经 hub handler swagger 注释与代码实证） |
| 层次一致性 | 纯 api 层 + ssh 只读探测（gate 用）；patch/rollout 集群侧真实状态经 hub 对账间接断言，不直接 kubectl patch |
| 可靠性 | approve → claim poll 轮询窗 120s（Tier A）/300s（Tier B），WaitHelper 单钟；无 503 重试需求（升级链不涉 runner WS 控制命令） |
| 可调试性 | 失败时报 op 全行（status/message/detail）+ targets.agent_version + 探测到的 pod env，三类证据同框 |

## 6. 环境前提与部署链缺口（登记）

1. **CM runner key = 实际镜像 tag**（§2 裁定）：deploy 用例 hub 分支注入
   `--set packageVersions.runner=<runner 包解析 imageTag>`；config.yaml `runner_self_upgrade_enabled`
   开关控制 runner 分支 `--set selfUpgrade.enabled=true`。已固化进部署链（本轮同仓改动）。
2. 真实升级目标镜像必须已在 harbor：部署链构建产物按 registry local 组合 push（既有备货链）。
3. Tier A 当前形态即可全跑（`SDP_UPGRADE_DISABLED=true` 是被测期望，非环境缺陷）。
4. hub env 为 Pod 启动期注入（configMapKeyRef）：CM 更新后须 hub 重启才刷新——部署链首次安装
   天然同车；带外更新 CM 的手工序列见变更历史（一次性运维，不改产品代码）。

## 7. 边界与非目标

- 不覆盖 install op（enroll 对账收口，另一验收面）；不覆盖 queued/dispatched/approval 超时
  sweep（等待窗超测试预算，hub 单测已承载）。
- 不验证 console 审批 UI（台账/SSE 展示面）——API 面闭环即可。
- 优雅退出（SIGTERM 驱逐路径）不在本场景：真实升级由 rollout 触发，驱逐语义归
  runner/features/graceful-shutdown.md 的验证线。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-10 | 初版：审批闸四用例（Tier A）+ 真实升级对账（Tier B 门控）+ 部署链缺口裁定（CM runner key 注入 imageTag） | 用户拍板「本轮开启并真跑升级」；云上探针实证：CM runner=`26.12.0`（裸）vs targets.agent_version=`26.12.0.20261210153358` 脱节；build.sh 2026-12-08 ldflags 实锤同根 |
