# node_pool.yaml 配置迁移 — 静态探索记录

环境已释放，本次为静态探索。所有远端行为结论标【未运行验证】；代码与配置结构结论来自实际文件读取。

## 1. 配置消费对照表

| 消费点 | 当前实现（现状） | 迁移后真源 | 验证方式 |
|---|---|---|---|
| `testkit.ConfigRegistry._load_raw` | `default = document.get("default", {})`、`envs = document.get("envs", {})`，缺键均回落空 mapping；`env != default` 时 `_deep_merge(default, envs[env])` | config.yaml 删除 `envs` 段；overlay 由 conftest 提供 | 删除后 loader 构造实证 + 全量 collect |
| `conftest._assert_env_exists` | 读 config.yaml 顶层 `envs` 校验 env 名 | 读 node_pool.yaml 顶层 `environments` | 未登记 env 名应报错 |
| `conftest.ssh_config` | `registry.get("ssh_config")`，由 testkit 做环境合并 | default 部分仍走 registry；非 default 叠加 node_pool 的稀疏 ssh dict | 【未运行验证】实跑 `--testkit-env=cloud` 核对 |
| `conftest.deploy_ssh_executor` | 恒绑 `_default_ssh_config()` | 不变 | 全量 collect + 默认 SKIP |
| `TestCase/ssh/test_install_k8s.py` fixtures | 从 `k8s_install.master_ip/node_ip` 取 IP | 按 `nodes[].type` 选机器 | collect + 写死值扫描 |
| 用例 worker 名识别回退 | 候选含 `cfg.node_ip` | 候选取所选 worker 节点 IP | 代码复核 |
| 密码占位 | config.yaml 用 `${VAR:-}` | node_pool.yaml 同型，由 conftest 复用 testkit API 解析 | 解析冒烟 |

## 2. 与推测不一致的地方

| 推测 | 实际 | 影响 |
|---|---|---|
| 可以把 `envs` 整段从 config.yaml 删除 | 实测可以：loader 用 `.get("envs", {})`，缺键回落空 dict，类型检查通过；env!=default 的 overlay 亦回落空 dict | config.yaml 已删除该段，环境真源唯一落在 node_pool.yaml |
| 环境 overlay 可以照搬进 config.yaml 之外的文件后由 testkit 自动读取 | `ConfigRegistry` 只接受单一 YAML 路径，无多文件合并入口 | conftest 必须自行做深合并 |
| 直接把 node_pool 的 ssh 段整体解析成 `SshConfig` 再覆盖 | `SshConfig` 自带默认值（如 `public_port=22`），会覆盖 default 段的非默认值（30033） | overlay 必须保持稀疏 dict 形态，只覆盖显式字段 |
| `arch` 字段需要参与安装脚本分支 | 两个安装脚本检索架构关键字零命中 | `arch` 只登记，不参与执行与断言 |
| 节点 IP 仍可留在 `k8s_install` 段 | 用户裁定节点池为唯一机器真源 | 删除两个 IP 字段，避免双真源 |

## 3. 前提清单

1. `node_pool.yaml` 位于仓库根，与 `config.yaml` 同目录；密码占位只引用 `.env.example` 已声明的变量。
2. testkit 的 `load_env_file` / `substitute_placeholders` 可复用；进程环境优先级高于 `.env`。
3. `--testkit-env` 未指定或值为 `default` 时，`ssh_config` 必须完全等价于迁移前的 default 结果。
4. k8s 用例的跳板连接走 `default.ssh`，与 `--testkit-env` 无关。
5. 【未运行验证】环境恢复后，`cloud` 环境的跳板机可达性、密码占位替换结果、深合并后连接目标均需实跑核对。
6. 远端环境已释放，本次不发起任何 SSH 连接。
