# test_api_business_tree_cascade — 资源树跨级级联一致性（S0 / P0）

> 用例：`TestCase/api/test_api_business_tree_cascade.py`；场景真源：`docs/automation/business-scenario-plan.md` §3.1 / §2 S0；
> 契约快照：`docs/automation/page-contract-exploration.md`；fixture 链先例：`TestCase/api/test_api_page_contract_smoke.py`。

## 1. 设计目的

首轮 8 段页面契约用例已证明资源树每一段独立可读（org→service-tree→service→component→environment→pipeline→stage→task），
但**没有证明跨级归属一致**：子资源的 parentId 是否真指向当次创建的父资源。本模块补这一命题——级联关系是资源树
「服务树(1)→服务(N)→组件(N)→流水线(N)→阶段(N)→运行记录(N)」的业务骨架，若父子错挂，各段单独读仍全绿，
是典型的「分段通过、级联错误」漏洞。

## 2. 设计逻辑

- **复用既有 fixture 链，不重造**：smoke 的 module 级链按页面操作顺序建 resource tree，finally 逆序自清理，
  自造唯一 slug；本模块将其作为共享前置，只新增级联断言，不改变链本身。
- **断言在 API 层，不在 UI 层**：级联一致性是数据归属命题，读子资源回显的 parent 字段即可判定；
  前端树展示归 UI-F01，不在本模块重复。
- **判定强度**：不用「子端点 2xx」代替归属断言（铁律 4）——每条子资源回显的 parent id 必须与上级 id 精确相等。
- **级联层级**：org / service-tree / service / component / environment / pipeline / stage / task / run，
  相邻两级逐一核 parent；run 通过 `/pipelines/:id/runs` 反查，证明最末级归属。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_service_tree_cascade_keeps_parent_ids_consistent` | `hub_client`；module fixture 链建成 org→tree→service→component→env→pipeline→stage→task；run 已由 e2e_run 触发并落库【未运行验证：run 落库需探针确认】 | 逐级 GET 子资源并反查父 id：`GET /orgs/:orgId`、`GET /service-trees/:treeId`、`GET /services/:svcId`、`GET /components/:compId`、`GET /environments/:envId`、`GET /pipelines/:pipeId`、`GET /pipelines/:pipeId/stages`、`GET /stages/:stageId/tasks`、`GET /pipelines/:pipeId/runs` | 每级 detail 回显自身 id 与 parent 字段：service.serviceTreeId == tree.id；component.serviceId == svc.id；environment.componentId == comp.id；pipeline.componentId == comp.id；stage 出现在 `/pipelines/:pipeId/stages`；task 出现在 `/stages/:stageId/tasks`；run 出现在 `/pipelines/:pipeId/runs`。**来源**：hub 数据模型外键语义 + 现有 8 段用例已证明各段可读（快照 `page-contract-exploration.md`）；本模块的新增命题是「跨级一致」，非段落可达 |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 与前 8 段用例边界清晰：那段证「各段可读」，本段证「父子归属」；不重复断言列表形态 |
| 状态完备性 | 复用 module fixture 自造自清理；本模块不写数据，不改变既有清理语义 |
| 接口完备性 | 只读，全走 HubClient（401 重登录兜底沿用先例）；无新客户端代码 |
| 层次一致性 | 纯 api 层；不涉及 SSH / PG / UI |
| 可靠性 | 无异步等待（级联为同步读）；slug 唯一防重跑冲突 |
| 可调试性 | 断言失败信息携带「哪一级 parent 不匹配」语境，非裸 status_code |
| 命名 | 函数名约 52 字符，超 CASE-DESIGN 建议上限；场景由模块名承载，实现时可收敛为 `test_tree_children_keep_parent_ids`，不新增 parametrize 维度 |

## 5. 边界与非目标

- 不验证 run 执行终态语义（归 S1 构建链路）；本模块只证 run 归属到正确 pipeline。
- 不验证 UI 树渲染（归 UI-F01）。
- 父级字段回显名（如 `serviceTreeId`）以 hub 实际 JSON 为准【未运行验证：字段名首次跑需对照快照核对】。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：跨级 parentId 一致性设计，复用 smoke fixture 链 | 用户业务流程描述；business-scenario-plan.md §3.1；hub 数据模型 |
| 2026-12-09 | 代码落地：`test_tree_children_keep_parent_ids`；fixture 链上移 `TestCase/api/conftest.py` 共享（smoke 测试体零改动、8 条数量契约不变）；gate=ruff/collect（api 13 条）/配置冒烟全绿；父级字段名按 create 回显约定，首跑校【未运行验证】 | 本设计文档 §3/§4；`TestCase/api/test_api_page_contract_smoke.py` |
