# 业务场景用例规划与前端逻辑覆盖核对

> 结论：四项答复已消解并改变方案——多环境确认为「一次扇出，一个版本包发多环境」，按跨领域 build-once/promote-everywhere 建模；「阶段跳过」是 DAG 失败传播产生的 `Skipped` 状态（非人工按钮），原缺口 N2 属误判已撤回；组件权限=role-bindings 的用户/组绑定，测试账号由 hub 代理 `POST /keycloak/users` 动态创建并按 ephemeral account 模式清理。用例规划为 4 组 API 业务链 + 6 条 UI-F + 1 组 SSH 制品状态，分三期落地。

## 1. 真源与边界

| 真源 | 位置 | 裁定 |
| --- | --- | --- |
| 用户业务流程描述 | 本轮输入 + 首轮答复 | 服务树→服务→组件→流水线→阶段→运行记录；构建/发布两条阶段链；一次扇出多环境；组件权限与用户绑定；测试账号经 hub API 创建 |
| UI 业务场景判据 | `common/criteria.py` UI-F01–F06（`SUITES` UI-F=6） | 六条业务场景判据唯一来源 |
| 阶段跳过语义 | `software-distribution-platform-docs/console/features/ui-04-task-flows.md` §6.0 / §6.2 | 阶段完成条件 = 所有子任务 `Succeeded` 或 `Skipped`；任一 `Failed` 且不可重试 → 阶段 `Failed`，下游不调度（DAG `Skipped`）。**不是人工跳过按钮** |
| UI 判据原始步骤 | `software-distribution-platform-docs/plans/console-ui-verification-testcases.md` §六 UI-F06 | 「令任务失败 → 重试 / 重投 / 阶段跳过 → 灰度回滚」= 失败注入后观察传播状态与恢复路径 |
| 用户创建契约 | hub `internal/permission/handler/keycloak_directory.go` `RegisterRoutes` + `CreateUser` | `POST /api/v1/keycloak/users` 在 KC 建号，返回 `id` + 一次性 `temporaryPassword`，硬编码 `requiredActions=["UPDATE_PASSWORD"]`；hub 无本地 users 表 |
| 首登改密契约 | hub `internal/auth/handler/handler.go` | `POST /auth/login` 对未改密用户回 400 `reason=UPDATE_PASSWORD`；`POST /auth/password` 校验旧密码→设永久密码→清 requiredActions |
| API 契约快照 | `docs/automation/page-contract-exploration.md` | 33 步请求/响应快照与差异归因 |
| 现有用例 | `TestCase/api/` 两文件（8+4 条）、`TestCase/ssh/` 六文件 | 分段与局部覆盖，不重复造轮子 |
| 用例设计约定 | `docs/conventions/CASE-DESIGN.md`、`EVIDENCE-GATE.md` | 三段判据、S/A/B 分类、命名公式、判据哈希绑定 |

**边界**：本轮为规划与静态覆盖核对，不写自动化代码、未跑真环境；运行期结论标【未运行验证】。期望值只来自设计文档、实测契约、hub 代码事实；疑似缺陷不固化为期望值。

## 2. 场景总表

| 编号 | 业务场景 | pytest 现状 | 规划用例 | 期 |
| --- | --- | --- | --- | --- |
| S0 | 资源树级联 | API 分段覆盖，缺跨级一致性 | `test_api_business_tree_cascade.py` | P0 |
| S1 | 构建 + 归档 | 仅 run 终态冒烟 | `test_api_business_build_archive.py` | P1 |
| S2 | 审批 + 一次扇出多环境 + 测试 + 灰度 | cancel/rerun、canary SSH 覆盖局部 | `test_api_business_release_gate.py` | P2 |
| S3 | 组件环境/配置/流水线/产物/权限 | list/detail 覆盖，写与拒绝路径未覆盖 | `test_api_business_component_admin.py` | P0/P2 |
| S4 | UI 六场景 | `TestCase/ui/` 空目录，判据已就位 | `test_ui_business_flows.py` | P1/P2 |
| S5 | 集群侧真实状态 | canary/example 已覆盖发布；制品落盘未覆盖 | `test_ssh_business_artifact_state.py` | P2 |

## 3. 用例规划清单

### 3.1 S0 资源树级联（P0）

| 用例 | 前置 / 操作 | 断言 | 期望值来源 |
| --- | --- | --- | --- |
| `test_service_tree_cascade_keeps_parent_ids_consistent` | 复用现有 module fixture 链建 org→tree→service→component→pipeline→stage→task；逐级 GET 子资源 | 每级子资源 parentId 等于上级 id；run 可从 pipeline runs 反查 | hub 数据模型；现有 8 段用例已证明各段可读，级联一致性是新增命题 |

### 3.2 S1 构建与归档（P1）

| 用例 | 前置 / 操作 | 断言 | 期望值来源 |
| --- | --- | --- | --- |
| `test_build_pipeline_command_task_reaches_terminal_and_emits_log` | stage(build) + task(Build, `command=["sh"]`, `args=["-c","echo build-ok"]`) → 触发 → 轮询 | run.phase ∈ TERMINAL；taskName 匹配；`/runs/:id/tasks/:name/log` 含 `build-ok` | 用户「子任务运行 shell 命令」+ 现有 cancel-rerun 轮询模式 |
| `test_build_pipeline_produces_archives_into_component_artifacts` | 同上，task 带 `produces=["dist/"]` → 成功后 `GET /artifacts?componentId=` | 存在 key 与 produces 对应、version 非空、sizeBytes > 0 | hub `POST /artifacts/upload-url` + `TaskFormDrawer.vue`；runner 上传闭环【未运行验证】 |
| `test_pipeline_version_diff_and_rollback_restores_stage_definition` | 建 pipeline → 改 task command → versions → diff → rollback | versions ≥2；diff 报 tasksModified ≥1；rollback 返回 restoredVersion/newVersion 且结构恢复 | `api/pipeline.ts`、`PipelineVersionPanel.vue` |

### 3.3 S2 发布门禁、一次扇出与失败传播（P2）

| 用例 | 前置 / 操作 | 断言 | 期望值来源 |
| --- | --- | --- | --- |
| `test_release_pipeline_waits_for_approval_then_resumes` | stage(approval) + Approval 任务 → stage(deploy) + Release 任务 → 触发 | run.phase 到 `WaitingApproval`；`/approvals?view=pending` 含该 run；decision `{approved:true}` 后离开该相位 | `api/run.ts` `PipelineRunPhase`、`runApi.approve`、`api/approval.ts` |
| `test_release_pipeline_rejected_approval_blocks_downstream` | 同上，decision `{approved:false}` | 决策非 2xx 或 run 离开 WaitingApproval 进入终态；部署 task 不出现 Succeeded | UI-F05 approvalGate；【未运行验证：精确拒绝码需探针；不以 release 行为判据——release 是手动创建资源】 |
| `test_one_version_package_fans_out_to_multiple_environments` | 注册 ≥2 online target；先跑构建得到 version/artifactRef；`POST /pipelines/:id/runs` 带 `targetIds=[...]` | 返回 run 数组长度 == targetIds 长度；**每条 run 的 version/artifactRef 相同**（build-once 证据）；targetId 分属不同环境；各环境 config 注入不同 | 用户裁定「一次扇出，一个版本包发多环境」+ `api/run.ts` `targetIds` 契约；跨领域 digest 晋级原则 |
| `test_failed_task_propagates_skipped_to_downstream_and_recovers` | 编排 stage1 必败任务 + stage2 下游任务 → 触发 → 等终态 → 单任务重跑/重投 | stage2 的 TaskRun.phase == `Skipped`（未调度）；前端监控页展示 Skipped 且可重跑；重跑后下游离开 Skipped | `ui-04-task-flows.md` §6.0/§6.2；UI-F06；`utils/run.ts` 将 Skipped 列为可重跑 |
| `test_rollout_pause_promote_rollback_advances_weight` | 复用 canary 资源树 → 三动作 | 每动作 200；`/releases?pipelineRunId=` currentWeight 按方向变化 | UI-B09 + 现有 SSH canary 用例 |

### 3.4 S3 组件维度管理（P0/P2）

| 用例 | 前置 / 操作 | 断言 | 期望值来源 |
| --- | --- | --- | --- |
| `test_component_environment_crud_binds_target_and_env_type` | 建环境（envType/ targetId / namespace）→ list/detail → update → delete | id 回显；按 componentId 过滤命中；envType 与 targetId 落库一致；delete 后 404 | `EnvCreateWizard.vue`、`environmentApi` |
| `test_component_config_upsert_scoped_by_environment` | 建全局 + 环境级同名 key → 带/不带 envFilter 查询 → delete | envFilter 生效；secret 不回显明文；delete 后列表不含该 key | `ConfigTab.vue`、`componentApi` |
| `test_component_role_binding_create_and_remove_changes_capabilities` | 创建测试用户 → 建 binding → GET capabilities → DELETE binding | 建后 actions 含对应动作；删后不含 | `PermissionsTab.vue`、`ComponentDetailView.vue` caps 逻辑 |
| `test_component_access_denied_for_unbound_user` | 用绑定前/解绑后的 viewer 会话访问组件写端点 | 受控写操作被拒（403/业务拒绝），读操作按角色可见 | UI-P01 + hub 权限模型；账号由 3.5 夹具提供 |
| `test_component_role_binding_rejects_self_approval` | owner 触发含 Approval 的 run → 以 owner 身份 decision | 自审被拒；换非 owner 审批人可通过 | `PermissionsTab.vue` 自审拦截提示；【未运行验证：精确拒绝码需探针】 |
| `test_artifact_list_download_url_and_delete` | run 产出制品 → list → download URL → delete | URL 可取；delete 后列表不含该 id | `ArtifactsTab.vue`、`artifactApi` |

### 3.5 测试账号夹具（P0，支撑 S3/S4 权限用例）

跨领域 ephemeral account 模式，命名前缀 `autotest_` + run_id + uuid，邮箱用 `@example.com`（RFC 6761 保留测试域）：

| 步骤 | 端点 / 动作 | 关键约束 |
| --- | --- | --- |
| 1 建号 | `POST /api/v1/keycloak/users {username, email, initialPassword}` | 密码 ≥12 字符；必须传 email（KC token grant 对空 email/firstName/lastName 会拒）；返回 `id`+一次性临时密码 |
| 2 首登改密 | `POST /auth/login`（预期 400 `reason=UPDATE_PASSWORD`）→ `POST /auth/password {username, oldPassword, newPassword}` → 再 login | hub 会设永久密码并清 requiredActions；现有 `HubClient.login()` 不处理 400 reason，需扩展或用独立会话 |
| 3 绑定 | `POST /components/:id/role-bindings {subjectType:"user", subjectId:<id>, componentRoleId}` | subjectId 用返回的 KC `id`（= token `sub`），不是用户名 |
| 4 清理 | `DELETE /keycloak/users/:id`（404 视为幂等成功），不再软禁用 | hub #37 已落地：目录代理两条 DELETE 路由 + `main.go` `.WithCascade(...)` 级联装配（本地 gate 绿、已推送；云上真删未验，首次云上跑前该端点标【未运行验证】）；`finally` 执行，失败告警不静默；`autotest_` 前缀保留供巡检兜底 |

清理写在 fixture `finally`，不依赖用例成功与否；清理失败告警不静默。

### 3.6 S4 UI 六场景（P1/P2）

`TestCase/ui/test_ui_business_flows.py` 一组 parametrize，ids 用 ASCII token：`component_env` / `daily_pipeline` / `version_archive` / `version_transfer` / `prod_gate` / `failure_branch`。

| 判据 | target（摘自 `criteria.py`） | 落地要点 |
| --- | --- | --- |
| UI-F01 | UI 建组件与对接环境后可见 | 路径完整 |
| UI-F02 | 日常流水线编排/触发/监控/日志 | 路径完整（knownGap 已登记） |
| UI-F03 | 版本归档产出版本包进制品库 | 依赖 S1 归档闭环探针 |
| UI-F04 | 转测消费制品库版本包 | 仅 B-20 最小版（VERSION 参数 picker），无制品→发布语义联动 |
| UI-F05 | 审批门禁后发布多套环境 | 审批路径完整；多目标勾选 UI 缺失（N1） |
| UI-F06 | 失败→重试/重投/跳过→灰度回滚 | Skipped 是传播状态（§3.3），非人工按钮；判据用「红/绿双跑对照」 |

每条写操作须同时满足 `requestOk` + `backendChanged` + `uiReflected`；异步回流按 S/A/B 分类记 evidence。

### 3.7 S5 集群侧状态（P2）

`test_ssh_business_artifact_state.py`：归档 run 后 SSH 检查制品 PVC/对象存储中 key 存在且字节数与 hub 记录一致。现有 canary/example 已覆盖发布真实状态，不重复。

## 4. 前端逻辑覆盖核对（更新）

| 业务要素 | 前端实现 | 判定 | 证据 |
| --- | --- | --- | --- |
| 资源树四级下钻、11 个 Tab、阶段/子任务编排、shell 命令配置、配置版本历史、产物下载 | 完整可操作路径 | 已覆盖 | `router/index.ts`、`TaskFormDrawer.vue`、`ConfigTab.vue`、`ArtifactsTab.vue` |
| 构建/发布固定阶段模板 | 无预设模板，kind 仅分类标签，阶段/任务自由组合 | 部分覆盖（N3，按实际编排建模） | `PipelinesTab.vue` 第 73–74、248 行 |
| 审批人审批 | 运行监控可决策 + 审批中心三视图 + 审批策略 Tab（N4 落地） | **已覆盖** | `RunMonitorTab.vue`、`ApprovalPoliciesTab.vue`、`api/approval.ts` |
| 一次扇出多环境 | `TriggerRunDialog` checkbox 多选统一走 `targetIds` | **已覆盖（N1 落地）** | `TriggerRunDialog.vue`（selectedTargets/targetIds 扇出）+ pipeline-editor-smoke 扇出断言 |
| 阶段跳过 | DAG 失败传播产生 `Skipped`，前端展示状态并允许重跑 | **已覆盖（原 N2 误判撤回）** | `ui-04-task-flows.md` §6.0/§6.2、`utils/run.ts` |
| 组件权限与用户绑定 | 组件 Tab 绑/解绑 role-bindings；用户目录在平台管理；角色 CRUD 在 `AdminRolesView.vue` | 已覆盖 | `PermissionsTab.vue`、`AdminDirectoryView.vue`、`AdminRolesView.vue` |
| 制品→发布联动 | 触发弹窗版本 picker 填 `VERSION` 参数（B-20 最小版） | 部分覆盖 | `TriggerRunDialog.vue` 第 99–106 行 |

**误判撤回说明**：首轮把 UI-F06 的「阶段跳过」理解为前端缺少人工跳过按钮。真源（`ui-04-task-flows.md` §6.0/§6.2）表明它是上游失败后下游「未调度、标记 Skipped」的自动传播结果，前端只负责如实展示并提供恢复路径——现有实现正确，不需改前端。

## 5. 跨领域最优解

| 问题 | 跨领域成熟方案 | 本项目最优解 | 与现状的差距 |
| --- | --- | --- | --- |
| 一次扇出多环境 | Build once, promote everywhere；用 `repo@sha256:` digest 而非可变 tag 晋级；配置与制品分离；`needs:[build]` 或 ApplicationSet 扇出；审批挂风险点 | 用例断言「同 version/artifactRef、不同 targetId」；把环境差异放各环境 config；生产走审批门禁 | `targetIds` API 在位，UI 无多目标勾选；制品需带稳定版本标识（commitSha/version 已有） |
| DAG 失败跳过 | 依赖（`needs`）、条件（`if/when`）、失败容忍（`allow_failure`）三者独立声明；`Skipped ≠ 失败`；红/绿双跑逐个核对状态；清理类任务 `always()` | 用例注入失败→断言下游 `Skipped`→重跑恢复；断言阶段完成条件（全部 Succeeded/Skipped） | 前端已正确；无需产品改动 |
| 测试账号 | Ephemeral account：按 run 申请/销毁，命名空间化命名，`@example.com`，清理脱离主流程；凭证不落代码与日志 | 3.5 夹具全链；hub 代理建号 + 首登改密 + 绑定 + finally `DELETE /keycloak/users/:id`（404 幂等） | hub #37 删除路由 + 级联装配已落地（云上真删未验）；`HubClient.login()` 不处理 400 reason |
| 组件权限 | 最小权限 + 主体显式标识（`sub`）；绑定后用能力集反查验证；自审拦截 | 建号返回 id 作 subjectId；绑定后断言 capabilities 变化；补自审拒绝用例 | 全链 API 在位，缺自动化用例 |

**跨领域共同底层逻辑**：让被部署的东西不可变且可追溯（digest/version），让依赖与失败显式表达且不靠默认值（Skipped 语义），让临时资源的销毁不依赖人的记忆或主流程顺利（fixture finally + 巡检）。

## 6. 缺口清单（更新）

| 编号 | 缺口 | 类型 | 处置 |
| --- | --- | --- | --- |
| N1 | 多目标扇出无 UI | **已落地**（console 交付） | `TriggerRunDialog.vue` 目标改 checkbox 多选，触发统一走 `targetIds`（单选=长度 1 的扇出，同一请求路径）；smoke 新增扇出断言（pipeline-editor-smoke 72 断言）；pytest S2 扇出用例与 UI-F05 随之可真验 |
| N2 | ~~阶段跳过无入口~~ | 误判已撤回 | 真源确认是 DAG 自动传播，前端展示正确；改为补失败传播用例 |
| N3 | 构建/发布无阶段模板 | 语义偏差 | 用例按实际编排显式建阶段任务；模板若需要另立产品需求 |
| N4 | 审批策略 API 无 UI | **已落地**（console 交付） | 组件详情新增「审批策略」Tab（`ApprovalPoliciesTab.vue`，component:manage 收敛）：组件默认档+环境覆盖档列表/编辑（mode any/all/n + minApprovals 校验 + assignees 逗号转 JSON + 编辑禁改范围）；contract-sync 三方契约同步（Tab 12 个）；smoke 新增 3 断言（platform-perm-smoke 29 断言） |
| N5 | ~~组件内新建权限~~ | 已消解 | 用户明确为「组件访问权限 + 用户绑定」，role-bindings 已覆盖，补自动化用例 |
| N6 | `TestCase/ui/` 空目录 | **已落地** | `test_ui_business_flows.py` 六场景（每场景独立 test 函数，落地形态按实现校正）；playwright 可选驱动 + 三级 SKIP 降级；UI-F05 随 N1 落地可真验；设计文档 `docs/design/ui/test_ui_business_flows.md` 同步修订 |
| N7 | ~~viewer/normal 账号未提供~~ | 已消解 | 测试用例经 hub 代理动态创建（3.5），不再依赖手工配置 |
| N8 | ~~hub 目录代理缺 `DELETE /keycloak/users/:id` 路由别名；生产级联装配未接通~~ **已收口** | 已修复 | hub #37 落地：两条 DELETE 路由（用户复用 `DeleteOrgUser`、组新增独立 handler）+ `main.go` `.WithCascade(...)` 级联装配，本地 gate 全绿并已推送；pytest 夹具清理改硬删除（404 幂等）。残余【未运行验证】：云上真实 KC 删除与 token 失效窗口，随下次部署窗口验证（docs 仓 `plans/DELETE-KEYCLOAK-USER-2026-12-09.md`） |
| N9 | runner 侧无制品收集/上传实现（`produces` 只透传 runnerproto，runner 仓 grep artifact 零命中） | 产品缺口（2026-12-09 S1 落地期审计新立） | 归档因果链「produces 声明 → runner 收集 → 上传 → 制品行落库」整条腿待产品落地；hub 侧两阶段上传端点 `PUT /runs/:id/artifacts/:name` 在位（S1/S5 用例直接驱动验证 API+磁盘闭环）；N9 落地后补「Succeeded run + produces → GET /artifacts 命中」因果用例 |

## 7. 分期建议

| 期 | 范围 | 理由 |
| --- | --- | --- |
| P0 | S0 + S3 环境/配置 + 3.5 账号夹具 | **代码已落地**（`test_api_business_tree_cascade.py` + `test_api_business_component_admin.py` 3 用例 + 共享 fixture 链上移 api conftest；本地 gate 全绿，线上实际响应【未运行验证】随首次云上跑）；账号夹具是 P2 权限用例前置 |
| P1 | S1 + UI-F01/F02/F03 | **代码已落地**：S1 三用例（`test_api_business_build_archive.py`——shell 日志 / hub 两阶段上传闭环 / 版本 diff+rollback；produces 归档因果改由 N9 承载）；UI-F 六场景全部落地（`test_ui_business_flows.py`）；本地 gate 全绿，云上真跑【未运行验证】 |
| P2 | S2 + UI-F04/F05/F06 + S5 + 权限/自审用例 | **代码已落地**：S2 四用例（`test_api_business_release_gate.py`——审批等待/拒绝/扇出/失败传播）+ S3 权限三用例（capabilities 反查 / 未绑定拒绝 / 审批门+自审放行§4.4）+ S5 制品落盘 SSH 用例 + rollout 三动作两条（ssh rollout 套件）；自审语义已按 §4.4 拍板反转（旧「自审被拒」命题作废）；runner 在线/双 target/example workload 环境前提缺失时 SKIP；云上真跑【未运行验证】 |

## 8. 已裁定项与默认假设

**已裁定（本轮答复）**

1. 多环境 = 一次扇出，一个版本包发布到多个环境 → 按 `targetIds` + 同版本断言建模。
2. 「阶段跳过」经真源解释后确认是 DAG 传播状态，用户无需新增人工操作 → 撤回 N2。
3. 组件权限 = 组件访问权限 + 用户绑定 → role-bindings 用户/组绑定，补能力与拒绝路径用例。
4. 对照账号由测试用例调用 hub API 创建 → 3.5 ephemeral account 夹具。

**已采用的默认假设（D 类，不阻塞）**

- 阶段不设固定模板；归档通过 Build 任务 `produces` + `/artifacts/upload-url` 实现。
- 测试账号邮箱用 `@example.com`，用户名前缀 `autotest_`，临时密码仅存夹具内存不落日志。
- UI 判据数量固定 38，本轮只落 UI-F 六条，不改 `criteria.py`。
- 本次不含真跑；运行期结论标【未运行验证】，不作 PASS 依据。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：业务场景用例分组 + 前端覆盖核对 + 缺口 N1–N7 | 用户业务流程描述；console 源码静态核对 |
| 2026-12-09 | 修订：四项答复裁定；撤回 N2 误判；新增测试账号夹具、跨领域最优解；N7 消解并新增 N8；同日 N8 收口（hub #37 删除路由 + 级联装配落地，夹具清理改硬删除 404 幂等） | 用户首轮答复；`ui-04-task-flows.md` §6.0/§6.2；hub keycloak directory / auth handler；跨领域调研；hub 仓提交 7defeca |
| 2026-12-09 | 全量缺口落地：N1 扇出 UI + N4 审批策略 Tab（console，12 smoke 全绿）；N6 UI 六场景；S1/S2/S3/S5 用例与 rollout 三动作；自审语义按 §4.4 反转（PermissionsTab 文案同步校正）；新立 N9（runner 制品收集上传缺口）；hub 级联 repo 抽窄接口正解 + 级联真单测；swagger 重生成 | 用户「全部缺口落地」指令；hub bootstrap.go/decision 路由/artifact.go/version.go 真源；plans/INITIATED-BY-ME-2026-12-09.md §4.4 |
