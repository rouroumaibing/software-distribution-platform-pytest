# 镜像清单（SDP 部署面 × 测试用例全景）

> 数据源 = 2026-12-10 部署节点实测（`kubectl get pods -A` 全量镜像 + 三仓 build.sh
> 备货链 + 部署用例 manifest 常量），非文档推测。CCE 系统插件镜像（coredns /
> everest / icagent / prometheus 系经 m.daocloud 代理）为集群内置，非 SDP 管辖，
> 不入本清单。

## 分类一览

| 类别 | 判据 | fresh 环境风险 |
|---|---|---|
| A 平台部署面必须 | SDP 平台缺它即不可用 | 部署链必须覆盖 |
| B 部署链辅助 | 部署过程探针/校验用，非常驻服务 | 节点缓存或公网加速器命中即可 |
| C 测试用例专用 | 仅特定用例消费，平台功能不受影响 | 用例 SKIP 而非部署失败 |

## A 类：平台部署面必须

| 镜像 | 消费方 | 备货机制 | 来源真源 |
|---|---|---|---|
| `harbor.sdpworkflow.com/sdp/software-distribution-platform-{hub,console,runner}:<ver>` | 三组件 Deployment | 各组件包 `images/<name>-<tag>.tar`，部署时 load→tag→push 进环境 registry | 三仓 `build/<comp>/build.sh` |
| `harbor.sdpworkflow.com/sdp/keycloak:26.7.4` | keycloak（vendor 子 chart） | hub 包 `images/keycloak-<tag>.tar` | 子 chart `values.yaml` image 块（build.sh 解析，不写死） |
| `harbor.sdpworkflow.com/sdp/postgres:16-alpine` | hub 内嵌 PG manifest | `ensure_registry_image`：pull 探针 miss 时 load 节点兜底 tar `/root/sdp/postgres_16-alpine.tar` → tag → push 环境 registry（2026-12-10 已备进 Harbor；**fresh 节点首次部署时该 tar 是唯一来源**） | `test_deploy_sdp.py` `PG_IMAGE_TAR` 常量 |
| `harbor.sdpworkflow.com/sdp/busybox:1.36` | agentops exec Job | hub 包 `images/sdp/busybox-1.36.tar`（fail-closed） | runner `internal/agentops/handler.go` DefaultImage + hub `build/hub/build.sh` 双端同步 |
| `harbor.sdpworkflow.com/sdp/kubectl:1.30` | agentops 自升级 Job + TaskRun 镜像兜底（runner `job_builder.go` DefaultKubectlImage） | hub 包 `images/sdp/kubectl-1.30.tar`（vendored 二进制本地组合，零 registry 拉取） | 同上 |
| harbor 全家桶 ×6：`sdp-2026/bitnamilegacy/harbor-{core,jobservice,portal,registry,registryctl,adapter-trivy}:2.13.2-debian-12-r*` @ SWR | harbor chart（registry-local/remote 组合） | **环境预配置**（2026-10 装环境时备入 SWR sdp-2026），不随 SDP 包备货；`image.repository` 只写 `bitnamilegacy/<name>`，`global.imageRegistry` 统一拼 | `test_deploy_sdp.py:198-232` |
| harbor 依赖 ×3：`sdp-2026/bitnami/{nginx:1.29.1,postgresql:17.5.0,redis:8.2.0}-debian-12-r*` @ SWR | harbor chart（ingress/自带 PG/redis） | 同上（环境预配置） | 同上 |

> harbor 全家桶是当前唯一「钉死 SWR 且不入包」的部署面镜像组：换 SWR 租户或
> 项目名时这 9 个镜像必须先行迁移，否则 harbor 部署 ImagePullBackOff。

## B 类：部署链辅助

| 镜像 | 消费方 | 来源 |
|---|---|---|
| `docker.io/library/busybox:1.37` | 部署用例内嵌 harbor-ca-trust DaemonSet（节点信任 harbor CA 的探针容器） | `test_deploy_sdp.py:387` 内嵌 manifest；节点缓存 / SWR docker.io 加速器命中（library/*） |

## C 类：测试与业务用例

| 镜像 | 消费方 | 重建/恢复机制 |
|---|---|---|
| `sdp-2026/nginx-canary:v0.0.1 / v0.0.2` @ SWR | canary 发布场景用例（`test_ssh_release_rollout_scenarios.py`） | `scripts/rebuild_canary_images.py`（仓内构建源现建现推；SWR 凭据过期/租户变更后用它重建） |
| `sdp-2026/busybox:1.36` / `sdp-2026/postgres:16-alpine` @ SWR | pipeline ping 探活 TaskRun（sdp-run ns，运行时数据：TaskRun spec 存库钉死引用，**不在任何代码仓**） | 节点本地已有缓存；如需更换为受控引用需改运行时任务定义 |
| `sdp-2026/<example 产物镜像>` @ SWR | example 软件「构建+发布」E2E（push 目标 = config `registry_addr/registry_project`） | 用例自建现推 |
| `curlimages/curl:8.8.0` | canary-sample 用例 pod | 节点缓存；公网可达 |
| example 构建链基础镜像（nginx 基座等） | `rebuild_canary_images.py` / example E2E 构建阶段 | 节点缓存 / 公网加速器 |

## SWR 依赖边界（2026-12-10 澄清后的真源）

- **registry-local 部署链不依赖 SWR push**：组件/keycloak/busybox/kubectl 全部经包内
  tar load 进 harbor；kubectl 镜像为 vendored 二进制本地组合（`FROM busybox` 基座 +
  run/cp/commit，零 registry 拉取）。
- SWR `sdp-2026` 的真实角色：① harbor 全家桶的**环境预配置镜像源**（A 类，唯一
  硬依赖）；② canary / example / ping 的**用例镜像仓库**（C 类）；③ busybox 拉取链
  的可选一源（2026-12-10 已推 `sdp-2026/busybox:1.36`，构建可在纯内网加速器下命中）。
- SWR 凭据（`/root/dockerlogin.txt`，docker login 命令格式，节点无 docker 需解析后
  经 `nerdctl login` 执行）：临时令牌约 8h 过期；过期影响 = harbor 全家桶拉取（若
  节点缓存被清）+ canary/example 用例。部署用例**不接管登录**（2026-12-04 裁定：
  登录步骤属环境预配置）。

## 变更历史

| 日期 | 变更 | 背景 |
|---|---|---|
| 2026-12-10 | 初版：基于部署节点全量实测梳理；busybox:1.36 推入 SWR sdp-2026（manifest inspect 验证通过） | 用户授权推 mirror；同时澄清 registry-local 部署与 SWR 的依赖边界 |
