# test_api_business_release_gate — 发布链路：审批门禁、一次扇出、失败传播、灰度（S2 / P2）

> 用例：`TestCase/api/test_api_business_release_gate.py`；场景真源：`docs/automation/business-scenario-plan.md` §3.3 / §2 S2；
> 契约快照：`docs/automation/page-contract-exploration.md`；控制命令踩坑：`docs/design/api/test_api_run_cancel_and_task_rerun.md` §环境实证补充；
> 阶段语义真源：`software-distribution-platform-docs/console/features/ui-04-task-flows.md` §6.0 / §6.2；
> 端点真源：`console/src/api/run.ts`、`console/src/api/approval.ts`、`docs/automation/release-rollout-exploration.md`。

## 1. 设计目的

覆盖用户描述的「按组件维度软件发布：开始→审批阶段(审批人审批)→部署阶段(部署多环境)→测试阶段(自动化测试)→结束」，
并纳入本轮两项裁定：多环境=**一次扇出**（一个版本包发多环境）；阶段跳过=**DAG 失败传播**（非人工按钮）。
本模块证明四件事：审批门禁真的暂停并允许决策恢复；一个版本包扇出到多 target 且版本身份一致；
上游失败使下游 `Skipped` 且可重跑恢复；灰度权重按 pause/promote/rollback 方向变化（灰度三动作
落在 ssh rollout 套件 `test_rollout_pause_promote_advances_weight` / `test_rollout_rollback_returns_weight_to_zero`，
因需 workload_baseline 环境复位基建）。落地为 api 层四用例。

## 2. 设计逻辑

- **一次扇出的核心断言是版本身份一致**（跨领域 build-once/promote-everywhere）：`POST /pipelines/:id/runs` 带 `targetIds=[...]` 恒返回
  `PipelineRun[]`，断言条数==targetIds 长度、targetId 集合与请求一致、targetId 分属不同环境。
  只数 run 条数不够——那是「发了多次」而非「一个包发多地」。
  **落地校正**：run 模型没有 `artifactRef`/`repoRef` 字段（hub `models.PipelineRun`）——版本身份证据 =
  `pipelineVersion` + `commitSha` 两集合各恰一个值（同一 spec 快照的产物），artifact 级同源由 S1/S5 制品闭环承载。
- **审批门禁可观测**：Approval 任务暂停时 run 相位为 `WaitingApproval`，`GET /approvals?view=pending` 含该 run，
  `POST /pipelines/:pid/runs/:rid/tasks/:taskName/decision {approved}` 后离开该相位。拒绝路径的精确码【未运行验证：需探针；
  断言落在「非 2xx 或 run 离开等待相位 + 下游 task 无 Succeeded」，不以 release 行为判据——release 是手动创建资源】。
- **DAG 失败传播**：stage1 必败任务（`sh -c "exit 1"`）→ stage2 下游任务，run 终态后断言 stage2 的 TaskRun.phase == `Skipped`
  （未调度）；单任务 `POST /runs/:rid/tasks/:name/rerun` 后下游离开 Skipped。阶段完成条件=全部子任务 Succeeded 或 Skipped（ui-04 §6.0）。
- **灰度控制**：复用 canary 资源树，三动作走 `POST /runs/:rid/tasks/:name/rollout {action:pause|promote|rollback}`；
  `GET /releases?pipelineRunId=` 的 currentWeight 按方向变化。
- **控制命令重试**：hub 多副本 WS 路由态下控制命令可能 503 `ErrRunnerOffline`，沿用 cancel-rerun 已沉淀的退避重试（≤8 次）后断言 200；
  这是可重试环境态，不降级契约本身。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_release_pipeline_waits_for_approval_then_resumes` | module fixture：comp→pipeline(kind=release)；stage(approval)+task(Approval, allowedApprovers)→stage(deploy)+task(Release) | 触发 run → 轮询到 `WaitingApproval` → `GET /approvals?view=pending` → decision `{approved:true, approver}` → 继续轮询 | run.phase 到 WaitingApproval；pending 列表含该 run；决策 200；相位离开 WaitingApproval。**来源**：`run.ts` `PipelineRunPhase` / `runApi.approve` / `approval.ts` `listPending` |
| `test_release_pipeline_rejected_approval_blocks_downstream` | 同上 | decision `{approved:false, reason}` | 决策非 2xx **或** run 离开 WaitingApproval 进入终态；部署 task 不出现 Succeeded。**来源**：UI-F05 approvalGate + `criteria.py`；精确拒绝码【未运行验证】 |
| `test_one_version_package_fans_out_to_multiple_environments` | GET /targets 登记表 ≥2 条（不足 SKIP——环境前提） | `POST /pipelines/:id/runs {targetIds:[t1,t2]}`（复用共享链 build pipeline） | 返回数组长度==2；targetId 集合==请求集合；`pipelineVersion` 与 `commitSha` 各恰一个值（build-once 证据）。**来源**：用户裁定「一次扇出」+ hub `triggerFanout`（TargetIDs 优先/目标只需存在/durable dispatch）+ `models.PipelineRun` 字段（无 artifactRef——落地校正见 §2）【未运行验证】 |
| `test_failed_task_propagates_skipped_to_downstream_and_recovers` | pipeline：stage1 task(Build, `sh -c "exit 1"`) → stage2 task(Deploy)，显式编排依赖顺序 | 触发 run → 轮询终态 → `GET /runs/:rid/tasks` → `POST /runs/:rid/tasks/:name/rerun` → 再查 | stage2 的 TaskRun.phase == `Skipped`；监控可见 Skipped（flag）；rerun 后下游离开 Skipped。**来源**：`ui-04-task-flows.md` §6.0/§6.2（阶段完成条件、下游不调度）+ UI-F06 + `utils/run.ts` 把 Skipped 列为可重跑；【未运行验证：rerun 对 Skipped 下游的行为需探针】 |
| `test_rollout_pause_promote_advances_weight`（ssh 套件） | `workload_baseline(WORKLOAD)` 复位；canary_tree | setWeight 50 窗口内 `POST .../rollout {action:pause}` → 冻结观测 → `{action:promote}` | pause 后连续两轮询间隔权重仍 50；promote 后 currentWeight→100、run Succeeded。**来源**：console `runApi.rollout` + rollout CR status（runner 消费动作后落盘真实状态）【未运行验证】 |
| `test_rollout_rollback_returns_weight_to_zero`（ssh 套件） | 同上 | 50% 窗口 `{action:rollback}` | currentWeight→0、canary 副本清零、run 走向终态。**来源**：`runApi.rollout` 注释（rollback=回滚到 0%）+ rollout CR / canary deployment 真实状态【未运行验证】 |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 四命题（审批/扇出/传播/灰度）与 cancel-rerun 的控制命令边界清晰；扇出用「同版本」区分于「多次触发」 |
| 状态完备性 | 自造自清理；审批 run 未决策会卡住，fixture finally 先 cancel 再删父资源（沿用 smoke 容忍删除失败的语义） |
| 接口完备性 | 全走 HubClient；审批/灰度/扇出端点均在 `run.ts`/`approval.ts` 有真源，无凭印象发明字段 |
| 层次一致性 | 纯 api 层；集群侧真实权重/制品落盘归 S5 SSH 层 |
| 可靠性 | 控制命令 503 退避重试；审批等待/失败传播均轮询判定，无双钟 |
| 可调试性 | 扇出失败报出各 run 的 version/artifactRef 对照；传播失败报出 stage2 实际 phase |
| 命名 | 五条函数名普遍 >50 字符；场景由模块名承载，实现时可收敛（如 `test_approval_gate_resumes`、`test_one_version_fans_out` 等） |

## 5. 边界与非目标

- 审批拒绝精确码、rerun 对 Skipped 下游行为、灰度步长均【未运行验证】，首次跑通前不作 PASS 依据；疑似缺陷上报不固化。
- 多目标勾选 UI 缺失（缺口 N1）：本模块仅用 API 层验证扇出契约，不依赖前端 UI。
- 不验证自动化测试用例（测试阶段）的执行结果——用户描述的「测试阶段(自动化测试)」以子任务 shell 命令形态出现，
  其执行语义与构建任务同构（归 S1 的日志/终态断言），本模块不单独造测试任务。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：审批门禁 + 一次扇出 + DAG 失败传播 + 灰度四命题设计 | 用户四项裁定；business-scenario-plan.md §3.3；ui-04 §6.0/§6.2；run.ts / approval.ts |
