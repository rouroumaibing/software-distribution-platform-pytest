# gap-analysis — test_deploy_sdp

## 1. 任务骨架

- **目标**：新增 ssh 层用例，从跳板机工作目录按版本+架构定位大版本软件包，用 Python 函数完成部署，断言 helm release 与 Pod Ready。
- **用例来源**：用户本轮指令；包路径来源 config.yaml `version_registry`；部署命令链来源 env 仓 `prod-deplyment/run.sh` 阶段 1-3（本次由 Python 函数实现，不调 shell 脚本）。
- **完成判据**：`pytest ssh/test_deploy_sdp.py --testkit-env=<env> --allow-mutate` 在配置完整的环境真实跑通：三包定位 → 部署链 exit 0 → helm release 存在且镜像 tag=版本号 → Pods Ready；失败有明确归因，证据落 evidence。
- **禁区**：不改共享库/生产数据；不执行 cleanup/PVC 删除；部署前须读取现状留证；SSH 未配置/不可达明确 SKIP，不假绿。

## 2. 缺口表（已裁决）

| # | 缺口 | 类别 | 裁决 | 阻塞 |
|---|---|---|---|---|
| G1 | `config.yaml` 的 `version_registry` 键名为全角冒号导致 YAML 解析崩溃 | B | 用户授权修正（半角冒号） | 已解 |
| G2 | `version_registry` console arm 拼成 `cosnole`；runner amd/arm 两条路径误指 console 包 | B | 用户授权修正（路径改 runner 包） | 已解 |
| G3 | 部署入口：env 仓 shell 脚本 vs Python 函数 | B | 用户裁定：**用 Python 函数实现部署功能**（用例内经 SSHExecutor 在跳板机执行原子命令，不调 run.sh/deploy-without-harbor.sh） | 已解 |
| G4 | 新包名 `{组件}_{版本}_{架构}_{时间戳}.tar.gz` 与 run.sh 旧 glob `software-distribution-platform-*.tar.gz` 不兼容 | B | 用户裁定：回到第一性原理修根因——包名规范变更后消费方未同步；**授权修 env 仓 run.sh** 按新规范解析组件/版本/架构。本用例不依赖该脚本，但修它是修消费链 | 已解 |
| G5 | 成功判据 | B | 用户裁定：helm + Pod Ready（命令 exit 0 + 三 release 存在且镜像 tag=版本 + pods Ready） | 已解 |
| G6 | registry 地址/凭据、runtime、kubeconfig 在 config.yaml 无字段 | B | 设计阶段标注为**待确认项**；建议新增 `deploy:` 段（registry/namespace/runtime/凭据引用走 .env），实现前向用户确认 | 实现阶段前 |
| G7 | 包版本选择：`version_registry` 顶层键（`<version>`）与用例默认版本的关系 | D | 默认假设：用例显式传入版本号（fixture 从 version_registry 唯一顶层键推导，配置新增多版本时须显式指定） | 不阻塞，交付汇总 |

## 3. A 类自取（真源，无缺口）

- `config.yaml`：顶层 `envs.cloud.ssh` 为跳板机（公网优先/私网 22）；`--testkit-env=cloud` 深合并覆盖 `default.ssh`，api/node 段仍锚定部署节点；`node.remote_work=/root/sdp/`。
- `conftest.py`：`ssh_executor` 随环境切换；`deploy_ssh_executor` 恒绑 `default.ssh`；`--allow-mutate` + `destructive` marker 门控破坏性用例；`wait_timing` 提供轮询超时/间隔。
- `SSHExecutor`：提供 `execute()`（结构化 stdout/stderr/exit_code）、`find_package(pattern, remote_dir)`（SFTP glob 定位）、`get_architecture()`（`uname -m` 缓存）、`scp_via_jump()`。
- env 仓部署链（Python 复刻依据）：`run.sh` 阶段 1-3 = 解压包 → `charts/<longname>` + `images/<longname>-<version>.tar` 校验 → runtime load/tag/push → `helm upgrade --install`（`--set image.imageAddr=<registry>/<longname>:<version>`、`--set namespace=<ns>`）。
- docs 仓 `shared/VERSIONING.md`：包名 `{组件}_{版本}_{架构}_{北京时间秒级时间戳}.tar.gz`；镜像 tag 仍为 `{longname}:{version}`。

## 4. 实现前缺口复查（二次数据流推演）

对设计文档 §4 的每条接口逐个追输入生产者，真源消解后的新增缺口：

| # | 缺口 | 类别 | 判定依据 | 阻塞 |
|---|---|---|---|---|
| G8 | `version_registry` 顶层段在 config.yaml 存在但全仓 Python 零引用 → 设计文档 §4 `resolve_target_version` 签名无生产者 | B | 用户裁定 A：pytest 仓本地 Pydantic 模型（`VersionRegistry`）+ conftest 顶层 fixture 直接读 YAML，不改 testkit；同轮把 `default.api` 拆出的字段按来源拆为 `CommonConfig`/`ApiConfig` 两段注册 | 已解 |
| G9 | `deploy` 段 registry 地址/凭据：`run.sh --registry` 必填、`--registry-user/pass` 可选登录；config.yaml 无 `deploy` 段、无 `.env` → 镜像推到哪里、是否 login 无真源 | B | 环境事实，只能人提供；凭据须走 `.env` `${VAR:-}` | 实现阶段前 |
| G10 | helm 附加 `--set` 取舍：`run.sh` 对 runner 追加 `rollout.serviceTargetPort`（默认 80）与 `rollout.imagePullSecret`，对 hub 追加 `keycloak.image.repository`；设计文档 §4 `build_deploy_plan` 只写了 `image.imageAddr` + `namespace` | D | 默认假设：本用例只设 `image.imageAddr` + `namespace`（与 A5 断言一致）；私有 registry 拉不下来时再按需扩展 | 不阻塞，交付汇总 |
| G11 | 真 gate 环境：三包就位路径（`/root/sdp/26.12.0/` 在当前配置中写死版本）、跳板机地址（default/cloud 的 public_host 均为空）、helm/kubectl 可用 | B | 本机无 `.env`、SSH target 空，无法静态消解 | 实现阶段前 |
| G12 | 架构映射 `amd`/`arm` 与 `get_architecture()` 返回的 `x86_64`/`aarch64`：config 用 `amd`/`arm`，包名用 `amd64`/`arm64`，README 又写 `--amd64/--arm64`，三套写法需归一 | D | 默认假设：用例内部只在 `resolve_arch` 做 `x86_64→amd`、`aarch64→arm` 一次映射，包候选 glob 沿用 config 的 `amd`/`arm` 通配 | 不阻塞，交付汇总 |

**已从真源消解、不再是缺口**：runtime 探测用已有 `node_runtime` fixture（`common.clients.detect_runtime`），不需新增配置；破坏性门控用已有 `--allow-mutate` + `destructive` marker；`wait_timing` 提供轮询超时；`SSHExecutor.execute/find_package/get_architecture` 均存在；longname 规则从 run.sh 确认为 `software-distribution-platform-${component}`。

## 5. 环境可用性

本机 SSH target 未填、无 `.env`，无法做真实 SSH 探索。设计文档中所有"实际行为"型期望值均标注【未运行验证】；实现阶段须先完成 G8/G9/G11 再跑真 gate，不得把静态推演冒充跑通。

## 6. 本轮复查（2026-12-01，G8 落地后）

### 6.1 已消解（不再是缺口）

| 原缺口 | 消解方式 | 来源 |
|---|---|---|
| G8 version_registry 无生产者 | 新增 `VersionRegistry` 模型 + conftest `version_registry` fixture，直接读顶层 YAML | 代码已落地 |
| G6/G9 的 namespace 无来源 | `api_config.namespace`（config 已有 `sdp-workflow`） | 真源 |
| G6/G9 的 runtime 无来源 | `node_runtime` fixture 探测（`common.clients.detect_runtime`） | 真源 |
| `DeployConfig` 类型悬空（设计文档 §4 引用但未定义） | 裁定不建 `deploy` 段：registry 取 `common_config.registry_addr/registry_project`，namespace 取 `api_config.namespace`，实现时改设计文档 §4 签名 | A 类真源消解 |
| G10 helm 附加 --set | 只设 `image.imageAddr` + `namespace` | D 类默认 |
| G12 架构映射 | `resolve_arch` 一次映射 `x86_64→amd`、`aarch64→arm` | D 类默认 |

### 6.2 数据流推演（设计文档 §4 逐接口）

| 接口 | 必需输入 | 生产者 | 状态 |
|---|---|---|---|
| `resolve_target_version` | registry | `version_registry` fixture | 已解 |
| `resolve_arch` | executor | `ssh_executor` | 已解 |
| `list_package_candidates` | glob | `version_registry.packages.main.{amd,arm}` | 已解 |
| `verify_package` | longname | run.sh 约定 `software-distribution-platform-${component}` | 已解（A） |
| `build_deploy_plan` | registry/project/namespace | `common_config` + `api_config` | 已解（A，见 6.1） |
| `commit_deployment` | runtime / 凭据 | `node_runtime` / **未定** | 凭据待裁定（R1） |
| `wait_converged` | namespace/components/timing | `api_config` / `version_registry` keys / `wait_timing` | 已解 |

### 6.3 剩余缺口

| # | 缺口 | 类型 | 影响 | 处理 |
|---|---|---|---|---|
| R1 | 用例是否执行 registry login、凭据归属 | B（非阻塞） | 决定 `commit_deployment` 是否含 login 步骤 | 用户裁定：不 login（假定跳板机已登录/公开仓库）；用例只做 load/tag/push，不处理凭据 | 已解 |
| R2 | `registry_addr`/`registry_project` 具体值 | 环境事实（config 待填） | 真 gate 必需 | 用户裁定：先实现代码、环境后补；字段留 config 空位 | 后补 |
| R3 | 跳板机 `envs.<name>.ssh.public_host` | 环境事实（config 待填） | 真 gate 必需 | 用户裁定：先实现代码、环境后补；SSH 未配置时用例显式 SKIP | 后补 |
| R4 | 三包就位 + helm/kubectl 可用 | C（远端真实状态） | 真 gate 必需 | 用户裁定：先实现代码、环境后补；真 gate 标【未运行验证】 | 后补 |

### 6.4 结论

所有语义缺口已清零，代码可以实现：R1 用户裁定不 login，`commit_deployment` 不含凭据处理；`DeployConfig` 悬空类型按 A 类消解（取 `common_config`/`api_config` 现有字段）。剩余 R2/R3/R4 均为环境事实，用户裁定先实现代码、环境后补——真 gate 未运行前所有"实际行为"型期望值标【未运行验证】，不得把静态推演冒充跑通。

## 7. 实现记录（2026-12-01）

- **设计文档**：§1 起点状态、§2.2 功能视图、§4 接口签名、§5 一致性校验/断言表/实现裁定与变更历史已同步 `DeployConfig` 消解、registry/namespace/runtime 来源、超时字段归属与不 login 裁定；断言表 A1-A6 全部标【未运行验证】。
- **用例文件**：`TestCase/ssh/test_deploy_sdp.py`，按设计文档 §4 七个接口落到单文件；`pytest.mark.ssh` + `pytest.mark.destructive` 门控，registry 未配置时显式 SKIP。
- **静态探索结论**：真源命令与 run.sh 同构（`load/tag/push` + `helm --set image.imageAddr/namespace` + `helm template` 预检）；`SSHExecutor.execute/get_architecture`、`WaitHelper.until_true`、`EvidenceWriter.write_json` 均按锁定 commit 的真实签名调用；`wait_command_timeout`/`wait_resources_timeout` 在本用例中首次被消费。
- **质量门**：`py_compile`、`ruff check`、pytest collect（1 test collected，exit 0）全绿；mock SSHExecutor 静态冒烟覆盖版本解析/架构映射/候选集排序/计划组装/提交成功与失败清理/收敛就绪与超时快照 8 项；skill 的写死值扫描 0 候选、断言强度回退 0 候选、TODO 零命中。
- **SKIP 语义**：未加 `--allow-mutate` 时 destructive 门控 skip；加了但 SSH 未配置时 fixture skip（非 setup error）；两条路径 exit 0。
- **前置检查函数**：`check_prerequisites` 统一只读探测四项（registry 登录态读 `${DOCKER_CONFIG:-$HOME/.docker}/config.json` 的 auths/credHelpers/credsStore；helm/kubectl `command -v`；容器运行时复用 `detect_runtime`；三包按版本+架构 glob 列候选），缺失即 SKIP；返回 `(version, arch, runtime, packages)` 避免重复探测。A1 包就位由前置检查承担。
- **凭据路径坑（根因修复）**：Docker/nerdctl 与 Helm OCI 凭据回退均遵循 `$DOCKER_CONFIG` 优先（ORAS `getDockerConfigPath`，Helm `NewStoreFromDocker`）；前置检查原写死 `~/.docker/config.json`，在设置该变量的跳板机上会读错文件造成假 SKIP，已改为 `${DOCKER_CONFIG:-$HOME/.docker}/config.json`。Helm 本地 chart 命令不构造 registry client，与该路径无冲突；OCI chart 命令才受影响。
- **真 gate**：【未运行验证】——跳板机 `public_host`、registry 地址、三包就位与 helm/kubectl 可用性待补；补齐后按完成判据实跑 A2-A6。mock SSH 冒烟 11 项覆盖通过/credential helper/各缺失分支 SKIP/未知架构 FAIL。
