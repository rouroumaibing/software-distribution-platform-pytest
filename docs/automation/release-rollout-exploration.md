# Release Rollout 场景转译探索记录（e2e-canary.sh / e2e-example-release.sh → pytest）

日期：2026-12-09。任务：任务 #4 剩余两个场景脚本转 TestCase/ssh 层。

## 契约真源（shell 脚本逐段）

### e2e-canary.sh
1. 环境复位：删同 workloadRef 遗留 rollout；deploy 存在则 scale stable=4/canary=0 并等 ready≥2。
2. 资源树：org→service-tree→service→component→env(namespace=sdp-workflow, targetId=首个 online target)。
3. release 流水线 + Release 任务（rolloutConfig：steps 50/30s/100 + HTTPProbe + DeploymentWeight + autoRollback）。
4. 触发 run → `/runs/{id}/tasks`（data 是**数组**非分页）取 `crName`（短名 pr-<hex>-<task>，非 run UUID）。
5. 采样 pod 预热（run 触发后、步进前；50% 窗口仅 30s，现拉必错过）。
6. Rollout 步进轮询（60×5s）：weight=50 首达 → 等双 deploy ready≥2 且 ready==spec（滚动收敛）→ 采样。
7. 流量采样双分支：NodePort→localhost；无 NodePort→集群内 curl pod 采 `<workload>-sdp` ClusterIP，40 次，双 0 重试 ≤3。
8. 通过判据：V1≥10 且 V2≥10 且双版本副本 >0。
9. 权重快照回流 `/releases?pipelineRunId=`：**informational**（runner→hub 回流未接线，不计 FAIL）。终态：run Succeeded + weight=100 + canary 副本占满（canary ready > stable ready）。

### e2e-example-release.sh
- 复用 canary 的 API 编排，差异：fresh workload（example-nginx，deploy 由 rollout controller 现建）；终态断言对齐 weight=100 语义：canary ready==REPLICAS 且 stable ready==0。
- 无流量采样段；无 NodePort 分支依赖。

## C 类探针结论（运行时实测，2026-12-09）

| 探针 | 结论 |
| --- | --- |
| CRD | `rollouts.pipeline.sdp.io` / `taskruns` / `pipelineruns` 三件套在位（首探查错名 `rollouts.sdp.io` 报 NotFound 属探针错误，非环境缺失） |
| rollout controller | **内嵌 runner**（`internal/controller/rollout_controller.go`），无独立部署；runner 存活由 taskrun pod 5 分钟前仍在执行佐证 |
| 拉取凭据 | `sdp-run/swr-auth`（dockerconfigjson）在位；runner rollout 注入路径=SDP_ROLLOUT_IMAGE_PULL_SECRET（CLOUD-GATE-CHECKLIST #182/#182 行） |
| workload 现状 | sdp-run 无 deploy/svc/rollout 遗留（重部署清空），fresh-workload 基线干净 |
| 镜像 | SWR `sdp-20261022/nginx-canary:v0.0.1|v0.0.2`（2026-10-22 push 日志 + 上轮 gate 通过佐证） |
| 采样镜像 | `curlimages/curl:8.8.0`（上轮 gate 用过；D 类默认沿用，拉取失败会在采样段显式暴露） |

## 与 shell 的实现差异（不弱化断言）

| 差异点 | 理由 |
| --- | --- |
| API 编排走本机隧道 HubClient（非节点 curl） | 类型化断言 + 与 api 套件同一契约通道；kubectl 仍走 SSHExecutor（唯一路径） |
| 采样 pod 预热失败不计 FAIL | shell 把预热失败计 FAIL 属于把「优化手段」当「契约」；pytest 直接断言真实契约（双版本流量 V1≥10/V2≥10），预热降级为尽力而为 |
| 测试尾清理解脱：删本轮 rollout + scale 复位基线 | shell 只在下一轮开头复位；二阶影响=遗留 rollout 的 controller 持续 reconcile 与未来 run 互踩（脚本注释自证），尾清理消除该抖动源 |
| 503 重试 | 多副本 hub per-pod WS registry（本轮实证），控制命令 503=路由态，退避重试断言最终 200（与 cancel/rerun 套件同语义） |

## 已采用的默认假设（D 类）
- 镜像真源迁 `sdp-2026/nginx-canary:v0.0.1|v0.0.2`（2026-12-09 实证：SWR 凭据刷新后租户变更，旧项目 `sdp-20261022` 下镜像 404 不可达且节点本地缓存已清；`scripts/rebuild_canary_images.py` 用仓内 example 构建源现建现推到 config 真源项目 `sdp-2026`）。镜像随租户凭证生命周期漂移是常态，重建脚本可复用。
- REPLICAS=4、采样 40 次、阈值 V≥10——与 shell 脚本常量一致。
