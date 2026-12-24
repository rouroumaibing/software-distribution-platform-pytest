# test_api_business_build_archive — 构建链路：shell 命令任务、hub 制品闭环、版本回滚（S1 / P1）

> 用例：`TestCase/api/test_api_business_build_archive.py`；
> 命令任务先例：`TestCase/api/conftest.py` 的 `e2e_task` 夹具（不在 smoke 文件内）；`build_package_args` helper 见 `common/build_package.py`；
> 前端配置入口：`console/src/components/TaskFormDrawer.vue`、`console/src/api/pipeline.ts`。

## 1. 设计目的

覆盖用户描述的「按组件维度软件构建：开始→构建阶段(子任务：构建)→归档阶段(子任务：归档)→结束」。
首轮 smoke 只证 run 到终态（不判业务结果），cancel-rerun 只证控制命令；本模块补三件业务命题：
① 子任务运行的是配置的 shell 命令且日志可查；② hub 侧制品登记闭环可用（上传→列表→删除）；
③ 流水线定义变更后可 diff 并回滚到旧版。

## 2. 设计逻辑

- **无预设阶段模板**（缺口 N3）：前端 `kind` 仅分类标签，阶段/任务自由组合。用例显式建 stage(build)+task(Build)，
  不假设「构建流水线自动带归档阶段」。
- **shell 命令即契约**：task 用 `command:["sh"], args: build_package_args("build-ok")`——helper 生成「`echo build-ok` + 产出合规 tar.gz」的 18 行打包脚本（`common/build_package.py:21-45`），与 smoke `e2e_task` 同形态；单行 `echo` 不够是因为 hub Build postflight（`jobbuild/build_postflight*.go`）强制发布包契约，无 tar.gz 产出的 Build 任务会被判失败。断言日志含 `build-ok`——这是「每个子任务运行代码库 shell 命令」的可观测证据，不是抽象 2xx。
- **判定权分层**：run 终态轮询沿用 smoke 的 `WaitHelper` + `TERMINAL_PHASES`（Succeeded/Failed/Cancelled 任一即达终态）；
  终态契约常量与共享 conftest 同值、文件内定义（跨文件不 import conftest——pytest 特殊模块名，ssh 用例同款先例）。
- **制品闭环按真源校正**（2026-12-09 审计）：hub 侧上传闭环是两阶段端点
  `PUT /runs/:id/artifacts/:name`（`handler.UploadStream`——body 流式入库、DB 行建行即登记、run 关联与 version 由
  `runs.ComponentOfRun` 解析），而**不是**规划期假设的「`POST /artifacts/upload-url` 预签名 PUT」——后者只铸 URL 不登记 DB 行。
  用例直接驱动 runner 本应调用的上传端点验证 hub 闭环。
- **缺口 N9（新立）**：runner 侧**没有任何 artifact 收集/上传实现**（runner 仓 grep artifact 零命中；
  `produces` 只透传到 runner）。即「`produces` 声明 → runner 收集上传 → 制品行落库」的整条腿是**产品缺口**，
  不是「未运行验证」。归档因果断言（produces→制品）在 N9 落地前无法成立，本模块不做假绿占位；
  N9 落地后补「Succeeded run + produces 声明 → GET /artifacts 命中」的因果用例。
- **版本语义按真源校正**：版本在 pipeline create / stage / task 每次结构变更后自动 `Publish`
  （快照体不变则不记新版本）；因此用例动态取「编辑前最新版」为基准，不写死 1/2。
  diff 端点方向 = `:version` 是 to（目标）、`against` 是 from（基准）（hub `handler.Compare`）。
  Rollback `clearStructure` 后按快照重建，stage/task 行 **id 会变**——断言按 name 定位；
  快照体 `SnapshotTask` RawMessage 全保真含 `command/args`（hub `models/version.go`），args 恢复可断言。
  回滚本身也是一版：`newVersion = edited + 1`。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_build_pipeline_command_task_reaches_terminal_and_emits_log` | module fixture：pipeline(kind=build)+stage+task(`args=build_package_args("build-ok")`)；触发 run 轮询终态 | `POST /pipelines/:id/runs {}` → `WaitHelper` 轮询 `GET /runs/:runId` 到终态 → `GET /runs/:runId/tasks` → `GET /runs/:runId/tasks/:taskName/log` | run.phase == Succeeded；tasks 含 taskName `build` 且 phase Succeeded；log `chunk` 拼接含 `build-ok`。**来源**：用户「子任务运行 shell 命令」+ smoke 轮询模式 + `runApi.logs` 契约（`console/src/api/run.ts`） |
| `test_artifact_upload_stream_registers_into_component_artifacts` | 上例的终态 run（`runs.ComponentOfRun` 需 run 存在，无 phase 前置校验） | `PUT /runs/:runId/artifacts/report.txt`（octet-stream 字节体）→ `GET /artifacts?componentId=` → `DELETE /artifacts/:id` → 再查列表 | 上传 200 且返回行 `pipelineRunId==runId`、`version` 非空、`sizeBytes==len(body)`；列表命中该 id；删除后列表不含。**来源**：hub `internal/artifact/handler/artifact.go` 路由注册（`PUT /runs/:id/artifacts/:name`）+ `UploadStream` 语义；runner 不调用此端点是缺口 N9，用例不为它背书 |
| `test_pipeline_version_diff_and_rollback_restores_stage_definition` | 同一 module fixture（参数引用 build_run 钉顺序：回滚清结构必须发生在构建 run 终态之后） | 记录编辑前版本基线 → `PUT /tasks/:id` 改 args → `GET /pipelines/:id/versions` → `GET .../versions/:edited/diff?against=:base` → `POST .../versions/:base/rollback` → 按 name 复读 stage/task | 版本数 ≥ 基线+1；diff `identical=false` 且 `summary.tasksModified≥1` 且任务 `build` 的 `args` 字段变化在 fields 中；rollback 返回 `restoredVersion==base`、`newVersion==edited+1`；复读 task `build` 的 args 恢复为 `build_package_args("build-ok")`（与编辑前逐字相等，py:327）。**来源**：`console/src/api/pipeline.ts`（`PipelineVersionDiff`、`VersionRollbackResult`）+ `hub/internal/pipeline/service/version.go`（Publish 去重、Compare 方向、Rollback 重建） |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 三条分别覆盖「执行→日志」「上传→登记→删除」「定义→版本」，互不重叠；与 cancel-rerun 的控制命令边界清晰 |
| 状态完备性 | 自造自清理；制品用例 finally 兜底删除（成功路径置 None 防重复）；run 随 pipeline 删除；无共享库写 |
| 接口完备性 | 全走 HubClient（`request` 支持 data/headers 透传）；日志与列表均为分页 {items} 形态（快照差异已核：run tasks 为数组） |
| 层次一致性 | 纯 api 层；集群侧制品落盘归 S5 SSH 层，不在此重复；runner 收集上传归 N9 产品缺口 |
| 可靠性 | 轮询用 WaitHelper 单钟；版本断言动态取基线不写死；回滚断言按 name 不按 id |
| 可调试性 | 日志断言报出 chunk 片段；diff 断言报出 summary 实际值；rollback 断言报出 result 全文 |

## 5. 边界与非目标

- 不验证构建「成功」的业务语义之外的产出（归档因果在 N9 落地前无从断言，不伪造）。
- 不验证制品下载内容字节（归 S5 SSH 层）；本模块只证 hub 登记行存在与字段正确。
- 疑似缺陷不固化为期望值；运行期结论首跑时逐条标注。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：构建三命题（shell 日志 / produces 归档 / 版本回滚）设计 | 用户业务流程描述；business-scenario-plan.md §3.2；console pipeline.ts；hub version.go |
| 2026-12-24 | 对账同步：task args 形态更正为 `build_package_args("build-ok")`（原写 `[-c, echo build-ok]`，与 hub Build postflight 发布包契约不符）；`e2e_task` 先例位置更正为 `TestCase/api/conftest.py` | hub `jobbuild/build_postflight*.go`；`common/build_package.py:21-45` |
| 2026-12-09 | 代码落地修订：produces 归档用例改写为 hub 两阶段上传闭环用例（真源核实 upload-url 只铸 URL 不登记）；立缺口 N9（runner 无收集上传实现）；版本断言改动态基线 + 按 name 定位；用例 gate 全绿（ruff/format/collect 3/config smoke），线上真跑【未运行验证】 | hub artifact.go 路由与 UploadStream；runner 仓 grep 审计；version.go Publish/Compare/Rollback 语义 |
