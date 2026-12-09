# test_api_business_component_admin — 组件维度管理：环境 / 配置 / 权限 / 制品（S3 / P0-P2）

> 用例：`TestCase/api/test_api_business_component_admin.py`；场景真源：`docs/automation/business-scenario-plan.md` §3.3-3.5 / §2 S3；
> 端点真源：`console/src/api/environment.ts`、`component.ts`、`permission.ts`、`artifact.ts`、`capabilities.ts`；
> 前端入口：`console/src/views/component/tabs/`（Environments / Config / Permissions / Artifacts）；
> 权限模型：`docs/automation/business-scenario-plan.md` §4、缺口 N5/N7/N8。

## 1. 设计目的

覆盖用户描述的组件六类管理中的四类写路径——环境管理、配置管理、权限管理、产物管理（流水线管理归 S1/S2，构建/发布归流程用例）。
首轮 smoke 只覆盖 component 的 detail/列表与只读 role-bindings，本模块补**写操作 + 拒绝路径**：
环境 CRUD、配置按环境 upsert、角色绑定变更 capabilities、未绑定用户写被拒、自审拦截、制品下载与删除。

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
- **配置隔离**：全局 key 与环境级同名 key 并存，`configs` 查询支持 envFilter【未运行验证：过滤参数名以 hub handler 为准】；
  secret 类配置不回显明文（只断言字段缺失，不假设具体脱敏串）。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_component_environment_crud_binds_target_and_env_type` | comp fixture；≥1 online target | `POST /environments {componentId,key,name,envType,targetId,namespace}` → `GET /components/:id/environments` → `GET /environments/:envId` → `PUT` 改名 → `DELETE` | create 回显 id；list 命中该 id；detail 的 envType/targetId 与提交一致；update 后详情反映新值；delete 后 detail 404。**来源**：`EnvCreateWizard.vue` + `environmentApi` + smoke `e2e_environment` |
| `test_component_config_upsert_scoped_by_environment` | comp fixture；两环境（或 envFilter 维度） | `PUT /components/:id/configs/:key`（全局）与带 envFilter 的环境级同名 key → 两种过滤查询 → `DELETE` | 两作用域可并存；带/不带 envFilter 命中集合不同；secret key 不回显明文；delete 后列表不含该 key。**来源**：`ConfigTab.vue` + `componentApi`（`component.ts`）；过滤参数名【未运行验证】 |
| `test_component_role_binding_create_and_remove_changes_capabilities` | comp fixture；`autotest_user` 夹具（见 §3.5）；componentRoleId 从 `GET /component-roles` 取 | `POST /components/:id/role-bindings {subjectType:"user",subjectId:<KC id>,componentRoleId}` → `GET /components/:id/capabilities` → `DELETE /role-bindings/:bindingId` → 再查 capabilities | 建后该用户 capabilities.actions 含绑定角色动作；删后不含。**来源**：`PermissionsTab.vue`、`ComponentDetailView.vue` caps 逻辑、`permission.ts` bindings；subjectId 用 KC id（=token sub）非用户名 |
| `test_component_access_denied_for_unbound_user` | 同上，绑定前/解绑后的 viewer 会话 | 以 `autotest_user` 会话（client 带其 cookie）访问组件写端点（如 config upsert / environment create） | 受控写操作被拒（403 或业务拒绝，非 2xx）；读操作按角色可见。**来源**：UI-P01 + hub 权限模型；精确拒绝码【未运行验证】 |
| `test_component_role_binding_rejects_self_approval` | comp fixture；owner 账号 + owner 作为审批人的绑定 | owner 触发含 Approval 的 run → 以 owner 身份 decision `{approved:true}` → 换非 owner 审批人 decision | 自审被拒（非 2xx）；换人后可通过。**来源**：`PermissionsTab.vue` 自审拦截提示；精确拒绝码【未运行验证】 |
| `test_artifact_list_download_url_and_delete` | 先由 S1 归档用例或上传 API 产出制品 | `GET /components/:id/artifacts` → `GET /artifacts/:id` → `GET /artifacts/:id/download` → `DELETE /artifacts/:id` | list 含该 id；detail 字段非空；download 返回可取内容；delete 后 list 不含该 id。**来源**：`ArtifactsTab.vue` + `artifactApi`（`artifact.ts`）；download 内容不做集群侧字节核对（归 S5） |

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
- 精确拒绝码、配置过滤参数名、secret 脱敏形态【未运行验证】，首次跑通前不作 PASS 依据。
- 账号硬删除依赖 hub #37 端点对真实 KC 的首次验证（云上部署窗口）；删除失败的告警与 `autotest_` 前缀巡检是兜底而非替代。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：组件环境/配置/权限/制品写路径 + ephemeral 账号夹具设计 | 用户四项裁定；business-scenario-plan.md §3.3-3.5；console api 端点真源；缺口 N4/N5/N7/N8 |
| 2026-12-09 | 清理升级硬删除：hub #37 落地（DELETE 路由 + WithCascade 级联），fixture finally 改 DELETE（404 幂等），云上真删标【未运行验证】 | hub 仓提交 7defeca；docs 仓 `plans/DELETE-KEYCLOAK-USER-2026-12-09.md` |
