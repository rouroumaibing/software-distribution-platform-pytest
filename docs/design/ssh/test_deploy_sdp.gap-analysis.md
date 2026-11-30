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

## 4. 环境可用性

本机 SSH target 未填，无法做真实 SSH 探索。设计文档中所有"实际行为"型期望值均标注【未运行验证】；实现阶段须先完成 G1/G2/G6 再跑真 gate，不得把静态推演冒充跑通。
