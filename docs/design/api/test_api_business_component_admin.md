# test_api_business_component_admin — 组件维度管理：环境 / 配置 / 权限 / 制品（S3 / P0-P2）

> 用例：`TestCase/api/test_api_business_component_admin.py`；
> 端点真源：`console/src/api/environment.ts`、`component.ts`、`permission.ts`、`artifact.ts`、`capabilities.ts`；
> 前端入口：`console/src/views/component/tabs/`（Environments / Config / Permissions / Artifacts）；
> 权限模型缺口 N5/N7/N8：business-scenario-plan §4（原文：`git show c50a1e9:docs/automation/business-scenario-plan.md`）。

## 1. 设计目的

覆盖用户描述的组件六类管理中的四类写路径——环境管理、配置管理、权限管理、产物管理（流水线管理归 S1/S2，构建/发布归流程用例）。
首轮 smoke 只覆盖 component 的 detail/列表与只读 role-bindings，本模块补**写操作 + 拒绝路径**：
环境 CRUD、角色绑定变更 capabilities、未绑定用户写被拒、自审放行、测试账号首登门禁。配置按环境 upsert 的契约已随 hub 端点替换迁至 `test_api_env_config_contract.py`；制品下载/删除面待 P2。

## 2. 设计逻辑

- **权限语义按真源校正**（缺口 N5）：用户确认「组件访问权限 + 用户绑定」，不是「组件内新建权限」。
  组件 Tab 只管 `role-bindings` 绑/解绑；角色定义/CRUD 在平台管理 `AdminRolesView.vue`。用例只测绑定，不测角色创建。
- **对照账号动态创建**（缺口 N7）：不再依赖 config.yaml 的 viewer/normal 静态账号（现 `conftest.py` 中 `viewer_cookie`/`normal_cookie`
  在未配置时 SKIP），改由测试经 hub 代理 `POST /keycloak/users` 建号，按 ephemeral account 模式用 `autotest_` 前缀 + uuid。
- **清理已闭环**（N8 收口）：hub #37 已落地目录代理 `DELETE /keycloak/users/:id`（复用 `DeleteOrgUser`）与
  `DELETE /keycloak/groups/:id`，且生产挂载已接 `.WithCascade(...)` 级联清绑定/会话（本地 gate 绿、已推送；云上真删未验）。
  fixture `finally` 用 DELETE（404 幂等）+ 前缀便于巡检兜底；清理失败告警不静默。设计见 docs 仓 `plans/DELETE-KEYCLOAK-USER-2026-12-09.md`。
- **能力集反查**：`GET /components/:id/capabilities` 是绑定效果的唯一可信证据——建绑定后 actions 含对应动作、删后不含；
  不用「绑定 API 2xx」代替能力变化（铁律 4）。
- **配置隔离**：全局 key 与环境级同名 key 并存，过滤参数实为 **`environmentId`**（真源：hub `config.go:39`
  `c.Query("environmentId")`，首版文档猜测的 `envFilter` 有误已修正）；Upsert payload 即 `models.ComponentConfig`
  JSON（body 带 `environmentId` = 环境级覆盖行，缺省 = 全局默认行）；DELETE 带 environmentId 删覆盖行、不传删全局行。
  secret 类配置不回显明文（只断言明文≠提交值，不假设脱敏串形态——effect not mechanism）。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_env_crud_binds_target_and_env_type` | comp fixture；≥1 online target | `POST /environments {componentId,key,name,type,targetId,namespace}` → `GET /components/:id/environments` → `GET /environments/:envId` → `PUT` 改名 → `DELETE` → detail 404 | create 回显 id；list 命中该 id；detail 的 type/targetId 与提交一致（type 值域 `test`\|`production`，旧 `envType`/`dev` 已废弃）；update 后详情反映新值；delete 后 detail 404。**来源**：`EnvCreateWizard.vue` + `environmentApi` + smoke `e2e_environment` |
| `test_autotest_account_first_login_requires_password_change` | §3.5 夹具建号 | 以首登临时密码 `POST /auth/login`；再 `GET /keycloak/users` | login ≠ 200（requiredActions 未清）；目录读 403（非管理员）。**来源**：hub `auth/handler/handler.go:176-186`（`ErrAccountNotFullySetUp` → 400 + reason）。注：用例只断言非 200，不断言 reason 值 |
| `test_component_role_binding_create_and_remove_changes_capabilities` | comp fixture；`autotest_user` 夹具（见 §3.5）；componentRoleId 从 `GET /component-roles` 按 name 取内置 `component-approver` | 幂等清该主体既有绑定（乱序基线归零）→ **先验未绑定时 capabilities 读 403** → `POST /components/:id/role-bindings {user,<KC id>,approver}` → **用 autotest_user 自己的会话** `GET /capabilities` → `DELETE /role-bindings/:id` → 再查（403） | 建后 actions 含 `pipeline:approval:approve` + `component:component:read`；未绑定与删后 capabilities 读均 403（读接口同受门禁）。**来源**：hub `bootstrap.go` 内置角色动作集（仅 approver/admin 持 approval:approve）+ `capabilities.ts`；subjectId 用 KC id（=token sub）非用户名 |
| `test_component_access_denied_for_unbound_user` | 解绑后的 autotest_user 会话（用例内幂等清绑定，不依赖执行顺序） | 以 autotest_user 会话 `PUT /components/:id/env-configs/:envId` → `GET /capabilities` | 写端点 403（权限中间件默认拒绝）；capabilities 读 403（未绑定即不可读——**先验状态码**，避免 403 响应体无 `data.actions` 时 `not in []` 空集恒真，pytest#37）。**来源**：hub 权限模型（组件动作默认拒绝、绑定授予）；写端点为 env-configs（hub 2ceca9e 后 `/configs/:key` 已不存在，env-configs 契约另有 `test_api_env_config_contract.py`） |
| `test_approval_decision_gate_and_self_review_allowed` | approval pipeline（kind=release + stage + Approval 任务）；触发 run 轮询 `WaitingApproval`（runner 不在线/跳相位 → SKIP，环境前提缺失不假失败） | ① 无审批权的 autotest_user `POST .../tasks/gate/decision {approved:true}` → ② 触发者本人（bootstrap 管理员）同端点 decision → 轮询 run 离开 WaitingApproval | ① 403（权限门在中间件 `ActionApprovalApprove`，到不了 handler）；② 200 且 run 离开 WaitingApproval（自审放行）。**来源**：hub `cmd/hub/main.go` decision 路由 wrap；自审放行为用户拍板裁定（原「自审被拒」命题作废，拦截分支改审计留痕 `requested_by_sub==approver`） |

> **未落地**：`test_artifact_list_download_url_and_delete`（制品 list/detail/download/delete）属 P2 范围，py 模块头自述「Role-binding / artifact cases are P1/P2」；制品闭环当前由 `test_api_business_build_archive.py` 的 `test_artifact_upload_stream_registers_into_component_artifacts` 覆盖上传与列表面，download/delete 面待 P2 立项时补。旧 `test_config_upsert_scoped_by_environment` 对应的 `/components/:id/configs/:key` 端点已随 hub 2ceca9e 替换为 `env-configs/:envId`，契约用例见 `test_api_env_config_contract.py`。

### 3.5 测试账号夹具（ephemeral account，支撑权限用例）

| 步骤 | 端点 / 动作 | 关键约束 | 真源 |
| --- | --- | --- | --- |
| 1 建号 | `POST /keycloak/users {username, email, initialPassword}` | 密码 ≥12 字符；**必须传 email**（KC token grant 空 email/firstName/lastName 会拒）；返回 `id` + 一次性 `temporaryPassword`，`requiredActions=["UPDATE_PASSWORD"]` | `permission.ts` `directoryApi.users.create` / hub `keycloak_directory.go` `CreateUser` |
| 2 首登改密 | `POST /auth/login`（预期 400 `reason=UPDATE_PASSWORD`）→ `POST /auth/password {username, oldPassword, newPassword}` → 再 login | hub 清 requiredActions；现有 `HubClient.login()` 不处理 400 reason，需独立会话封装（不改全局 client） | `auth.ts` / hub `auth/handler/handler.go` |
| 3 绑定 | `POST /components/:id/role-bindings {subjectType:"user", subjectId:<KC id>, componentRoleId}` | subjectId 用返回 `id`（= token sub） | `permission.ts` bindings |
| 4 清理 | `DELETE /keycloak/users/:id`（404 视为幂等成功） | hub #37 已落地目录代理删除路由 + 级联装配（云上真删未验，首次云上跑前标【未运行验证】）；`finally` 执行，失败告警不静默；`autotest_` 前缀保留供巡检兜底 | `directoryApi.users.remove` / hub `DeleteOrgUser` |

命名：`autotest_<run_id>_<uuid8>`，邮箱 `@example.com`（RFC 6761 保留测试域），临时密码仅存夹具内存不落日志与代码。

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 「访问权限 + 用户绑定」口径与真源一致；不测角色 CRUD（归平台管理）；制品只测 hub 行不测集群落盘（归 S5） |
| 状态完备性 | 环境/配置/绑定/制品全自造自清理；账号 finally 硬删除（404 幂等，级联清绑定/会话）；乱序执行仍能通过（各用例独立建资源） |
| 接口完备性 | 全部端点有 console api 真源；建号/改密链在 §3.5 逐项标注，不凭印象发明字段 |
| 层次一致性 | 纯 api 层；UI 展示归 UI-F01/F05；集群状态归 S5 |
| 可靠性 | 账号前缀唯一防重跑冲突；首登改密是确定性序列（400 reason→改密→200），不重试逻辑错误 |
| 可调试性 | 能力集断言报出 actions 实际差异；拒绝路径报出实际状态码 |
| 命名 | 函数名多在 45-60 字符；场景由模块名承载，实现时可收敛（如 `test_env_crud_binds_target`、`test_role_binding_changes_capabilities`） |

## 5. 边界与非目标

- 不测平台角色/组织角色 CRUD（真源在平台管理页，非组件维度）。
- 不测审批策略编辑 UI（缺口 N4：API 已在位但无 UI，当前只能配任务级 allowedApprovers）。
- 精确拒绝码、secret 脱敏形态、环境/配置写路径的线上实际响应【未运行验证】，首次跑通前不作 PASS 依据
  （`environmentId` 过滤参数已从 hub handler 真源核实，不再属未验证项）。
- 账号硬删除依赖 hub #37 端点对真实 KC 的首次验证（云上部署窗口）；删除失败的告警与 `autotest_` 前缀巡检是兜底而非替代。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：组件环境/配置/权限/制品写路径 + ephemeral 账号夹具设计 | 用户四项裁定；business-scenario-plan.md §3.3-3.5；console api 端点真源；缺口 N4/N5/N7/N8 |
| 2026-12-09 | 清理升级硬删除：hub #37 落地（DELETE 路由 + WithCascade 级联），fixture finally 改 DELETE（404 幂等），云上真删标【未运行验证】 | hub 仓提交 7defeca；docs 仓 `plans/DELETE-KEYCLOAK-USER-2026-12-09.md` |
| 2026-12-09 | P0 代码落地：`test_api_business_component_admin.py`（环境 CRUD / 配置双作用域 / ephemeral 账号夹具全链 3 用例）；真源修正 `envFilter`→`environmentId`（hub `config.go:39`）；账号首登改密链按 §3.5 全断言。gate：ruff/collect（api 16、全仓 40）/配置冒烟全绿；线上实际响应标【未运行验证】 | hub environment/config/directory handler；console `component.ts`/`permission.ts` |
| 2026-12-24 | 对账同步（子代理审计 + 人工复核）：① 删 `test_config_upsert_scoped_by_environment`——`/components/:id/configs/:key` 已随 hub 2ceca9e 替换为 `env-configs/:envId`，契约用例在 `test_api_env_config_contract.py`；② `test_artifact_list_download_url_and_delete` 标未落地（P2）；③ 补 `test_autotest_account_first_login_requires_password_change` 入清单；④ access_denied 用例写端点更正为 env-configs，capabilities 断言改为先验 403（py:416 原 `not in []` 空集恒真，pytest#37）；⑤ role_binding 用例补「未绑定/删后 403」前置断言与动作限定名；⑥ 删除 docs 仓已不存在的 `plans/*.md` 链接，改写为裁定描述 | hub 2ceca9e / c1928ba；pytest#37 |
