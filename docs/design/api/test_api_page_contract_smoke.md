# test_api_page_contract_smoke — 页面契约冒烟（e2e-smoke.sh 的 pytest 转译）

> 用例：`TestCase/api/test_api_page_contract_smoke.py`；场景真源：env 仓 `test/e2e-smoke.sh`（云上 PASS=15 活 trace）；
> 探索记录（契约快照 + 踩坑）：`docs/automation/page-contract-exploration.md`。

## 1. 设计目的

`TestCase/api` 首批用例：把 shell 版页面级 E2E 的 API 契约迁入 pytest 验收层，使前端页面真实操作顺序的契约可 CI 化回归。转译不降档——smoke 的 15 项 2xx 计数在 pytest 侧升级为「2xx + data.id 非空 + items 列表形态 + 终态字段」的结构断言（smoke 的 jqf 提取路径即隐含契约）。

## 2. 设计逻辑

- **fixture 链 = 共享前置，不是用例间依赖**：module 级按页面操作顺序构造资源树（org→service-tree→service→component→environment→pipeline→stage→task），自造唯一数据（uuid slug），finally 逆序删除自清理。8 个段级用例共享前置、乱序独立可跑——一段失败不阻断其余段契约验证。
- **判定权独立**：run 终态轮询不设期望值（Succeeded/Failed/Cancelled 任一即通过——runner 真派发执行是验证对象，不是业务结果）；release 生命周期用真实 TaskRun 作 FK（run 无 task item 时 SKIP 而非伪造）。
- **SKIP 语义**：无 target（环境前置缺失）/无 task item——skip 而非 setup error；代理环境变量清理对齐 conftest `_ssh_session` 先例。

## 3. 用例清单（意图命名）

| 用例 | 验证的页面契约 | marker |
| --- | --- | --- |
| `test_org_pages_list_detail_and_service_tree_navigation` | 组织列表/详情 + org→service-tree→tree services 导航 | api |
| `test_service_and_component_pages_detail_and_children` | 服务/组件 detail + 子组件列表 | api |
| `test_environment_page_binds_online_target_and_persists` | 环境绑定 online target 并列入 component environments | api |
| `test_pipeline_stage_task_pages_full_crud_contract` | 流水线/阶段/任务 detail+列表+task 更新落盘 | api |
| `test_global_pipeline_list_filters_by_component_kind_and_name` | 全局流水线列表四筛选变体（smoke §5.6） | api |
| `test_run_page_triggers_build_run_and_runner_reaches_terminal_phase` | 触发真实执行→轮询终态（runner 真派发验证） | api+mutating |
| `test_release_page_lifecycle_from_real_taskrun_to_delete` | 真实 TaskRun 作 FK 的 release 生命周期 | api+mutating |
| `test_permission_pages_list_roles_and_component_role_bindings` | roles/role-bindings + /users 404 预期语义 | api |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 「共享前置 vs 用例」边界明确；资源树顺序=页面操作顺序（smoke §1–§7 逐段对齐） |
| 状态完备性 | 自造数据 + finally 自清理（单删失败容忍打印——run 未终态时父资源删除属环境性） |
| 接口完备性 | 全走 HubClient（login/401 重登录兜底复用先例）；无新客户端代码 |
| 层次一致性 | 纯 api 层；env/run 段 target 依赖走 SKIP 门 |
| 可靠性 | slug 时间戳+uuid 唯一防重跑冲突；WaitHelper 轮询超时即失败信号（无双钟） |
| 可调试性 | 失败信息携带契约语境（非裸 status_code） |

## 5. 边界与非目标

- cancel-rerun / canary / example-release / coordination 四脚本不在本文件（按依赖归层推进，见 `docs/automation/capability-migration-gap-analysis.md` §5.1）。
- shell 版 `e2e-smoke.sh` 的**切流点**未定：本套用例真跑稳定前，shell 版仍为 gate-cloud.sh 的编排成员；稳定后由 gate 决策收编。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：8 段级用例 + fixture 链，静态转译完成 | 用户拍板场景测试转 pytest 用例；探索快照 page-contract-exploration.md |
