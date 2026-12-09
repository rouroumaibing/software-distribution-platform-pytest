# test_ssh_business_artifact_state — 集群侧制品真实落盘状态（S5 / P2）

> 用例：`TestCase/ssh/test_ssh_business_artifact_state.py`；场景真源：`docs/automation/business-scenario-plan.md` §3.7 / §2 S5；
> 层次约定：`docs/conventions/CASE-DESIGN.md` 三层边界；集群访问先例：`TestCase/ssh/` canary/example-release 六文件；
> 制品契约：hub `POST /artifacts/upload-url`、`common/clients.py` `PgClient`（kubectl exec 进 PG pod）。

## 1. 设计目的

补一条「hub 说制品存在」之外的独立证据：归档 run 产生的制品，在集群侧（制品 PVC 或对象存储）**真实存在且字节数与 hub 记录一致**。
api 层 S1 只证 hub 制品行非空（可能被上传中断/对象存储回退写成空壳），SSH 层用与 hub 无关的通道核对落地状态——这是三层边界中
`ssh/` 的职责（服务器与集群真实环境状态），与已覆盖的 canary 发布真实状态互补，不重复造轮子。

## 2. 设计逻辑

- **独立通道判定**：hub 侧读 `GET /artifacts/:id` 取 `sizeBytes`/`key`【未运行验证：字段名以实测为准】；
  集群侧经部署节点 SSH 执行 `kubectl`/对象存储客户端查实际对象字节数，两者比对。不把 hub 自身记录当集群事实。
- **依赖 S1 归档闭环**：本用例以前置条件要求存在「已归档 run 的制品」，通过配置或 fixture 参数拿到 componentId + artifact key；
  no artifact 时 SKIP（环境前置缺失，不 setup error），符合 CASE-DESIGN「前置不满足明确 SKIP 不假绿」。
- **破坏性标记**：本用例只读集群状态，不写不删；marker 用 `ssh` + `requires_cloud`，不挂 `destructive`（不需 `--allow-mutate`）。
- **与 canary/example 分层**：现有 SSH 六文件已覆盖发布流程真实状态（镜像、权重、PVC），本模块只加「制品落盘字节一致」一题，
  避免与既有 canary 断言重叠。

## 3. 用例清单（前置 / 操作 / 断言）

| 用例 | 前置条件 | 操作 | 断言（期望值来源） |
| --- | --- | --- | --- |
| `test_archived_artifact_bytes_match_hub_record_in_cluster` | `deploy_ssh_executor`（恒绑部署节点）；`hub_client`；存在归档 run 的制品（componentId + artifact key 由配置或 S1 用例产物提供）；节点有 kubectl【未运行验证：制品存储位置——PVC 挂载点或对象存储桶——需实测确认】 | hub 侧 `GET /artifacts/:id` 读 `sizeBytes`/`key`；SSH 侧在部署节点执行只读命令查集群对象实际字节数（PVC 用 `kubectl exec`+`stat`，对象存储用对应客户端 stat/head） | 集群侧对象存在；实际字节数 == hub.sizeBytes；key 一致。**来源**：用户「产物管理：版本包查看/下载」+ 三层边界 ssh 层职责；hub 侧字节数来自 hub 记录，集群字节数是独立通道事实；【未运行验证：存储后端与命令形态首次跑需探针确认】 |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 与 S1 的「hub 制品行存在」互补：本模块证「集群落盘一致」，不重复 hub 行断言 |
| 状态完备性 | 只读；不写不删集群资源；no artifact 时 SKIP 而非假绿 |
| 接口完备性 | hub 侧走 HubClient；集群侧走 ssh_executor + kubectl；无新客户端代码【未运行验证：对象存储客户端命令形态待探针】 |
| 层次一致性 | 纯 ssh 层真实状态核对，不碰 UI、不改 api 层断言 |
| 可靠性 | 只读幂等，乱序可跑；制品来自 S1 产物或配置，不依赖共享库可写状态 |
| 可调试性 | 失败信息报出「hub 字节数 vs 集群字节数」对照及查得的 key |
| 命名 | 函数名约 50 字符；场景由模块名承载，实现时可收敛为 `test_artifact_bytes_match_hub` |

## 5. 边界与非目标

- 不验证制品下载 HTTP 内容（归 S3 api 层 download URL）；只核集群侧真实字节。
- 不验证发布流程的镜像/权重状态（现有 canary/example SSH 用例已覆盖）。
- 制品存储后端与查询命令【未运行验证】，首次跑通前不作 PASS 依据；疑似存储缺陷上报，不固化为期望值。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：集群侧制品落盘字节一致性设计 | 用户业务流程描述；business-scenario-plan.md §3.7；CASE-DESIGN 三层边界；现有 SSH canary 先例 |
