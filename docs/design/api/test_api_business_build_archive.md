# test_api_business_build_archive — 构建链路：shell 命令任务、产物归档、版本回滚（S1 / P1）

> 用例：`TestCase/api/test_api_business_build_archive.py`；场景真源：`docs/automation/business-scenario-plan.md` §3.2 / §2 S1；
> 契约快照：`docs/automation/page-contract-exploration.md`；命令任务先例：`TestCase/api/test_api_page_contract_smoke.py` 的 `e2e_task`；
> 前端配置入口：`console/src/components/TaskFormDrawer.vue`、`console/src/api/pipeline.ts`。

## 1. 设计目的

覆盖用户描述的「按组件维度软件构建：开始→构建阶段(子任务：构建)→归档阶段(子任务：归档)→结束」。
首轮 smoke 只证 run 到终态（不判业务结果），cancel-rerun 只证控制命令；本模块补三件业务命题：
① 子任务运行的是配置的 shell 命令且日志可查；② `produces` 声明的目录被归档进制品库；③ 流水线定义变更后可 diff 并回滚。

## 2. 设计逻辑

- **无预设阶段模板**（缺口 N3）：前端 `kind` 仅分类标签，阶段/任务自由组合。用例显式建 stage(build)+task(Build)+stage(archive)+task(Archive)，
  不假设「构建流水线自动带归档阶段」。
- **shell 命令即契约**：task 用 `command:["sh"], args:["-c", "echo build-ok"]`（与 smoke `e2e_task` 的 `command/args` 形态一致），
  断言日志含 `build-ok`——这是「每个子任务运行代码库 shell 命令」的可观测证据，不是抽象 2xx。
- **判定权分层**：run 终态轮询沿用 smoke 的 `WaitHelper` + `TERMINAL_PHASES`（Succeeded/Failed/Cancelled 任一即达终态）；
  「成功才归档」的因果用制品侧证据断言，不把 run 终态当归档成功。
- **归档因果**：`produces` 是 task 定义字段；归档由 runner 上传制品实现。hub 侧 `POST /artifacts/upload-url` + `GET /artifacts` 是
  可查契约【未运行验证：runner 上传闭环未在本次静态规划中真跑，首次执行需探针确认 produces→制品行落库】。
- **版本不可变**：改 task command 触发新版本发布（`pipeline/service/version.go` 的 `publishVersion`），diff 与 rollback 有独立端点。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_build_pipeline_command_task_reaches_terminal_and_emits_log` | module fixture：org→tree→svc→comp→pipeline(kind=build)；stage(build) + task(Build, command=sh, args=-c/echo build-ok, image=busybox) | `POST /pipelines/:id/runs {}` 触发 → `WaitHelper` 轮询 `GET /runs/:runId` 到终态 → `GET /runs/:runId/tasks` → `GET /runs/:runId/tasks/:taskName/log` | run.phase ∈ TERMINAL_PHASES；tasks 含该 taskName；log 列表 `chunk` 拼接含 `build-ok`。**来源**：用户「子任务运行 shell 命令」+ smoke 轮询模式 + `runApi.logs` 契约（`console/src/api/run.ts`） |
| `test_build_pipeline_produces_archives_into_component_artifacts` | 同上，task build 命令产出目录并用 `produces=["dist/"]` 声明（命令形态 `sh -c "mkdir -p dist && echo ok > dist/a.txt && echo build-ok"`） | 触发 run 至 Succeeded【未运行验证：Succeeded 才进入制品断言】→ `GET /artifacts?componentId=:compId` | 存在制品行 key 与 produces 对应、version 非空、sizeBytes > 0。**来源**：hub `POST /artifacts/upload-url` + `TaskFormDrawer.vue` produces 字段；runner 上传闭环【未运行验证】；非 Succeeded 时 SKIP 而非伪造制品 |
| `test_pipeline_version_diff_and_rollback_restores_stage_definition` | 建 pipeline + stage + task(command=v1) → 记录 version 基线；改 task command=v2 触发新版本 | `GET /pipelines/:id/versions` → `GET /pipelines/:id/versions/:v2/diff?against=:v1` → `POST /pipelines/:id/versions/:v1/rollback` | versions ≥2；diff.identical=false 且 summary.tasksModified≥1；rollback 返回 restoredVersion=v1、newVersion>v2，且新版本 task command 恢复为 v1。**来源**：`console/src/api/pipeline.ts`（`PipelineVersionDiff`、`VersionRollbackResult`）+ `hub/internal/pipeline/service/version.go` |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 三条分别覆盖「执行→日志」「归档→制品」「定义→版本」，互不重叠；与 cancel-rerun 的控制命令边界清晰 |
| 状态完备性 | 自造自清理；制品随 component 删除级联，run 随 pipeline 删除；无共享库写 |
| 接口完备性 | 全走 HubClient；日志用 `runApi.logs` 同型分页（data 可能数组或 {items} 双形态，沿用快照差异处理） |
| 层次一致性 | 纯 api 层；集群侧制品落盘归 S5 SSH 层，不在此重复 |
| 可靠性 | 轮询用 WaitHelper 单钟；归档用例依赖 Succeeded，非成功 SKIP 防假绿 |
| 可调试性 | 日志断言报出 chunk 实际内容片段；diff 断言报出 tasksModified 实际值 |
| 命名 | 三条函数名约 60 字符，超 CASE-DESIGN 建议上限；场景由模块名承载，实现时可分别收敛为 `test_command_task_logs_output`、`test_produces_archives_artifact`、`test_version_diff_rolls_back` |

## 5. 边界与非目标

- 不验证构建「成功」的业务语义（run 终态任一即达，归档因果单独断言）；疑似缺陷不固化为期望值。
- 不验证制品下载内容字节（归 S5 SSH 层）；本模块只证 hub 制品行存在与字段非空。
- `produces`→制品落库、runner 上传闭环均【未运行验证】，首次跑通前不作 PASS 依据。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：构建三命题（shell 日志 / produces 归档 / 版本回滚）设计 | 用户业务流程描述；business-scenario-plan.md §3.2；console pipeline.ts；hub version.go |
