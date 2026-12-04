# node_pool.yaml 配置迁移 — 缺口分析

## 0. 任务骨架

- **目标**：新增 `node_pool.yaml`，一段登记可被测试用例使用的节点机器（IP / 类型 / 操作系统 / 架构 / VIP），一段登记发布环境对接信息（从 `config.yaml` 顶层 `envs` 迁入）；k8s 安装用例按节点类型从池中选机器。
- **完成判据**：① `node_pool.yaml` 经 Pydantic 模型校验通过；② `--testkit-env=cloud` 下 `ssh_config` 与迁移前语义等价（default 段深合并环境 overlay）；③ `--testkit-env` 未指定时行为不变；④ k8s 用例不再从 `k8s_install.master_ip/node_ip` 取机器；⑤ 全量静态 gate 绿（collect / ruff / py_compile / yaml 解析 / 默认 SKIP）。
- **运行前提**：远端环境已释放，`--testkit-env=cloud` 的实际连通性标【未运行验证】；本次只做静态核对。
- **禁区**：不改 `default.ssh`（部署节点恒绑，api 域名与 PG 直查锚定它）；不写远端；不动 `.env` 真值。

## 1. 真源消解

| 项 | 真源 | 结论 |
|---|---|---|
| `envs` 能否从 config.yaml 删除 | `testkit/config/loader.py:225-231` | 能。loader 用 `document.get("envs", {})`，缺键即空 mapping，`isinstance` 检查通过；`env != default` 时 `envs.get(env, {})` 同样回落空 dict。已实证：物理删行后 `ConfigRegistry` 在 default/cloud 两环境、四个配置段全部构造成功。 |
| 环境 overlay 原语义 | `testkit/config/loader.py:233-239` | `env != default` 时 `_deep_merge(default, envs[env])`；envs 缺失时 overlay 为空 dict，合并结果等于 default，环境覆盖由 conftest 从 node_pool.yaml 提供。 |
| 顶层段读取方式 | `conftest.py:152-168`（`version_registry`）、`176-194`（`basic_services`） | `ConfigRegistry` 只读 `default`/`envs` 叠加层；顶层段走直读 YAML + 模型校验的先例。 |
| 占位符与 .env 注入 | `testkit/config/loader.py:50-70`（`substitute_placeholders`）、`73+`（`load_env_file`） | 复用现成 API，不自造解析。 |
| 环境切换消费点 | `conftest.py:264-270`（`ssh_executor`）、`273-283`（`deploy_ssh_executor`） | 前者的 `ssh_config` 随环境切换；后者恒绑 `default.ssh`，不受影响。 |
| k8s 用例机器消费点 | `TestCase/ssh/test_install_k8s.py:139-156`、`:359` | `master_ip`/`node_ip` 取 IP；worker 名识别回退列表含 `cfg.node_ip`。 |
| 节点架构分支 | `scripts/k8s-install/*.sh` 检索 `amd64/arm64/uname -m` 零命中 | 安装脚本无架构分支，`arch` 仅登记，不参与执行或断言。 |

## 2. 数据流推演

| 步骤 | 输入 | 产生者 | 验证方式 |
|---|---|---|---|
| 读 `node_pool.yaml` | 文件路径 | 仓库新增文件 | Pydantic 校验通过 |
| 解析环境 ssh 占位符 | `.env` / 进程环境 | `load_env_file` + `substitute_placeholders` | 解析后无 `${` 残留 |
| 校验 env 名已登记 | `--testkit-env` | 命令行 / `TESTKIT_ENV` | 未登记即 `RuntimeError`（不静默回落 default） |
| 合并环境 ssh 覆盖 | default ssh 原始 dict + 环境 overlay | `_registry` 的 default 结果 + node_pool 稀疏 dict | 深合并后 `SshConfig` 校验通过 |
| k8s 选 master/node | `nodes[].type` | 节点池 | 无匹配即 SKIP；OS 不符即 SKIP |
| 断言期望值 | 脚本目标 / kubectl 协议真值 | 见设计文档 | 断言强度脚本复核 |

## 3. 缺口表

| id | 缺口 | 类别 | 处置 |
|---|---|---|---|
| G1 | `envs` 段交出真源地位 | A（真源已实证） | config.yaml 物理删除 `envs` 段（loader 缺键回落空 dict），环境真源唯一落在 node_pool.yaml。 |
| G2 | 环境 overlay 的深合并由谁做 | A（读代码） | testkit 侧 envs 缺失即空 overlay，conftest 自行以 `default.ssh` 的 `model_dump()` 为底、叠加 node_pool 的稀疏 ssh dict。 |
| G3 | 密码占位 `${VAR:-}` 在 node_pool.yaml 中如何解析 | A（复用 API） | 读文件后调用 `load_env_file` + `substitute_placeholders(document, os.environ)`。 |
| G4 | 环境列表迁移边界 | B（已拍板） | 节点池唯一真源；config.yaml 不保留 envs 壳。 |
| G5 | k8s 机器源 | B（已拍板） | 删除 `k8s_install.master_ip/node_ip`，按 `type=master/node` 从池中选；安装参数仍留 `k8s_install`。 |
| G6 | `vip` 字段语义 | D（默认假设） | 登记为节点对外 VIP/EIP，允许空；当前用例不消费，避免把未确认语义固化成断言。 |
| G7 | node_pool.yaml 是否入库 | D（默认假设） | 入库；密码沿用 `${VAR:-}` 占位，真值只在 `.env`（gitignored）。 |
| G8 | `os` / `arch` 字段取值与用法 | D（默认假设） | `os` 取值 `centos-stream9`，与脚本目标一致，声明不符即 SKIP（环境前提）；`arch` 取 `x86`/`arm`，脚本无分支故仅登记。 |
| G9 | `--testkit-env` 是否影响 k8s 节点机连接 | A（真源已裁） | 不影响。k8s 用例的跳板凭据沿用 `default.ssh`（与 `basic_services_executor` 同型），环境切换只作用于 `ssh_executor`。 |
| G10 | 环境连通性真值 | C（运行时） | 远端已释放，标【未运行验证】；恢复环境后用 `--testkit-env=cloud` 实跑核对。 |

## 4. B 类集中提问与裁定

已于本轮前集中提问，2 项全部拍板，无遗留 B 类：

- G4：节点池唯一真源（config.yaml 删除 `envs` 段，改造 conftest 保持 `--testkit-env` 可用）。
- G5：k8s 安装用例改为按节点类型从池中选机器。

## 5. 回填台账（Phase 1–4 暴露但本表没预见的）

- **回填-1（用户补充裁定）**：节点池升级为可占用资源池——每个节点增加 `status: free/allocated`，用例执行前申请、退出释放。类别 = B（用户语义裁定），已闭环。新增 `common/node_pool.py` 承载文件锁与原地状态改写；k8s 用例按 `type` 申请 session 级占用。
- **回填-2（实现自检）**：直接把环境 ssh 段解析成 `SshConfig` 会让模型默认值（`public_port=22`）覆盖 default 段的非默认值（30033）→ overlay 保持稀疏 dict，以 `base.model_dump()` 为底逐 key 合并。类别 = A，已闭环。
- **回填-3（风险留痕）**：失败用例释放机器时，安装可能处于半完成状态；两态模型下该机器会被标回 `free` 被后续用例复用。按用户两态定义照做，代价记录在交付说明。类别 = D，已闭环。
- **回填-4（用户裁定）**：立即 SKIP 使批量任务在首个用例占用机器时集体跳过 → 改为有界阻塞等待：循环 200 次、每次 sleep `common.wait_timeout`（默认 30s，总上限约 6000s），期间轮询原子申请；等待耗尽 → FAIL 暴露容量不足；类型未登记或 IP 全空（配置缺失）→ SKIP。跨领域依据：连接池 acquire timeout、信号量 P/V、K8s Pending 调度、CI runner 队列、设备农场租约。类别 = B，已闭环。
- **回填-5（调用链复核纠错）**：原判「envs 必须保留空 mapping」系把 `document.get("envs", {})` 误读为强制键存在。调用链实证：缺键回落 `{}` 使 `isinstance` 检查通过，env!=default 时 overlay 亦回落空 dict；物理删行后 loader 与 conftest 在 default/cloud 两环境均构造成功。据此 config.yaml 删除 envs 段，真源表 / G1 / G2 / G4 / B 类裁定条目同步改写。类别 = A（源码实证），已闭环。

## 6. 默认假设（D 类，不阻塞）

- G6：`vip` 仅登记、不参与断言。
- G7：node_pool.yaml 入库，密码占位不落真值。
- G8：`arch` 仅登记；`os` 声明不符走 SKIP，实际不符仍由运行时探针兜底。
