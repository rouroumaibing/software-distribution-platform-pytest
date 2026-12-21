# test_api_task_type_contract — 任务 type 白名单的 HTTP 边界契约（S0 / P1）

> 用例：`TestCase/api/test_api_task_type_contract.py`；fixture 链先例：`TestCase/api/conftest.py`（`e2e_pipeline` → `e2e_task`）。

## 1. 设计目的

任务 `type` 是用户在编排器里选的**意图**（构建 / 测试 / 部署 / 审批），hub 写入侧以 `validateTaskType` 白名单守门。
service 层已有单测钉死白名单本身（`TestValidateTaskType_AcceptsDeclaredEnum` / `TestValidateTaskType_RejectsUnknown`），
但那是函数级证据；本模块补 **HTTP 边界**命题：请求真的走到 handler 后，① 声明内的 `Test` 被原样入库并回显，
② 白名单外的值被拒成 400 + 自描述 errorCode，且**不落行**。

「分段通过、接线错误」是本模块防的失败模式：service 校验正确但 handler 未把错误透传成 400、
或路由漏登记导致请求根本到不了 service，函数级单测都抓不到。

## 2. 设计逻辑

- **复用既有 fixture 链，不重造**：`e2e_task` 已在 `e2e_pipeline` 下建好 stage 与一个 Build 任务并自清理；
  本模块只在同一 stage 下追加任务，不新建 pipeline / stage。
- **拒绝用例走原始 request**：`HubClient.create()` 对非 2xx 直接抛异常，拿不到 status 与 body；
  拒绝断言必须用 `hub_client.request("POST", ...)` 取原始响应。
- **errorCode 只断言后缀**：`ErrorCode = ERR.<module><httpCode><seq>`，与 hub 单测同约定只断言后缀 `400011`，
  不与模块号耦合——模块号重排不应让用例变红。
- **「不落行」是独立断言**：400 本身不证明没有副作用，所以拒绝后回查 `/stages/:id/tasks` 确认名字不存在。
  这同时钉住「校验在触达 store 之前」的顺序契约。
- **参数化覆盖四类非法形态**：未知值 / 空串 / 小写 / 前后空格——与 hub 单测的拒绝矩阵同构，防「只拦未知值、放过大小写漂移」。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_test_type_is_accepted_and_echoed` | `hub_client`；`e2e_task` 链就绪 | `POST /stages/:stageId/tasks`（`type=Test`，`displayOrder=2`）；再 `GET /tasks/:id` | create 与 detail 均回显 `type == "Test"`。**来源**：`runner/hub/phase.go` `ValidTaskType` 含 `Test`；GORM Create 经 `RETURNING` 回填，回显即库值 |
| `test_undeclared_type_is_rejected_before_persisting` ×4 | 同上 | 分别以 `Deploy` / `""` / `"test"` / `" Test"` 调 `POST /stages/:stageId/tasks` | ① `status_code == 400`；② `errorCode` 后缀 `400011`；③ 回查 stage 任务列表不含该名字。**来源**：`pipeline/service/task_template.go` `validateTaskType`；hub 单测 `TestCreate_RejectsUnknownTypeBeforeTouchingStore` |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 与 hub service 单测边界清晰：那边证「白名单函数」，本模块证「HTTP 接线 + 无副作用」；不重复断言枚举内容 |
| 状态完备性 | 接受用例自建自清理（finally 删除，清理失败不掩盖断言）；拒绝用例按契约不落行，无需清理 |
| 接口完备性 | 只走 `HubClient` 既有方法（`create` / `get` / `request` / `delete`）；无新客户端代码 |
| 层次一致性 | 纯 api 层；不触发 run，不涉及 runner / SSH / PG / UI |
| 可靠性 | 无异步等待；名字按用例固定，非法用例不落行故重跑无残留冲突 |
| 可调试性 | 断言失败信息带 label、期望值与实际响应体，非裸 status_code |
| 命名 | 函数名陈述命题（accepted_and_echoed / rejected_before_persisting）；parametrize ids 即非法形态名 |

## 5. 边界与非目标

- **不验证 `Test` 任务的执行语义**：`Test` 与 `Build` 在 `templateToTaskSpec` 同构由 hub 单测覆盖
  （`internal/run/service/task_spec_type_test.go`），端到端 `Test` 任务 `succeeded` 冒烟另立（依赖本地 exec 容器解析修复）。
- **不验证 `PUT /tasks/:id` 的部分更新语义**：漏传 `type` 保留现值由 hub 单测覆盖（`TestUpdate_OmittedTypeKeepsCurrentValue`）。
- **不改 conftest**：`e2e_task` 的 Build 任务保持不变，避免影响依赖它的既有模块。
- 字段回显名以 hub 实际 JSON 为准【未运行验证：本模块尚未在云上环境执行，首跑需对照契约快照核对】。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-21 | 初版：任务 type 的 HTTP 边界契约，接受 + 四形态拒绝 + 不落行断言 | hub#70 第 2 条验收；hub `validateTaskType` 单测；`TestCase/api/test_api_business_tree_cascade.md` 设计文档先例 |
