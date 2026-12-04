# node_pool.yaml 配置迁移 — 执行方案

## 0. 结论先行

新增仓库根 `node_pool.yaml` 作为节点机器与发布环境的唯一登记真源；`config.yaml` 的 `envs` 段整体删除（loader 缺键回落空 mapping，无需占位）。环境切换语义由 conftest 自行重建：`--testkit-env=<name>` 时以 `default.ssh` 为底、叠加 `node_pool.environments.<name>.ssh` 的稀疏字段。k8s 安装用例删除两个 IP 字段，按 `nodes[].type` 选机器。远端未验证部分标【未运行验证】。

## 1. 文件清单与改动边界

| 文件 | 动作 | 说明 |
|---|---|---|
| `node_pool.yaml` | 新增 | 两段：`nodes`（机器池）+ `environments`（发布环境对接信息） |
| `config.yaml` | 修改 | 删除 `envs` 段；`k8s_install` 删除 `master_ip`/`node_ip` |
| `common/config_models.py` | 修改 | 新增 `NodeEntry` / `EnvironmentEntry` / `NodePoolConfig` 模型 |
| `conftest.py` | 修改 | 新增池读取、env 名校验、ssh overlay 合并；`ssh_config` fixture 按环境分支 |
| `TestCase/ssh/test_install_k8s.py` | 修改 | 用 `node_pool_config` fixture 按 type 选机；worker 名回退改用所选节点 IP |
| `docs/design/ssh/test_install_k8s.md` | 修改 | 机器源与配置真源表述同步 |
| `.env.example` | 不改 | 已有 `SDP_SSH_CLOUD_PASSWORD` 占位，node_pool.yaml 继续引用 |

## 2. node_pool.yaml 结构

```yaml
nodes:                        # 可被用例使用的机器（安装 k8s 等破坏性用例必须用独立空机器）
  - ip: ""                    # 节点 IP；空 = 对应类型用例 SKIP
    type: master              # master | node
    os: centos-stream9        # 声明的操作系统；与安装脚本目标不符即 SKIP
    arch: x86                 # x86 | arm；安装脚本无架构分支，仅登记
    vip: ""                   # 节点对外 VIP/EIP；当前用例不消费
    status: free              # free=可申请 | allocated=已被占用；用例退出自动释放
  - ip: ""
    type: node
    os: centos-stream9
    arch: x86
    vip: ""
    status: free

environments:                 # 发布环境对接信息（原 config.yaml envs 段迁入）
  cloud:
    ssh:                      # 稀疏覆盖：只写与 default.ssh 不同的字段
      public_host: ""
      public_port: 30033
      private_host: ""
      username: "root"
      password: "${SDP_SSH_CLOUD_PASSWORD:-}"
```

## 3. conftest 覆盖机制

1. `NODE_POOL_PATH = PROJECT_ROOT / "node_pool.yaml"`。
2. `_read_node_pool()`：文件缺失抛 `FileNotFoundError`；`yaml.safe_load` → `load_env_file(PROJECT_ROOT / ".env")` → `substitute_placeholders(document, os.environ)` → `NodePoolConfig.model_validate`。
3. `_assert_env_exists(env)`：读池的 `environments` 校验登记，未登记抛 `RuntimeError`（不可用静默回落 default）。
4. `_merge_ssh_overlay(base: SshConfig, overlay: dict[str, Any]) -> SshConfig`：以 `base.model_dump()` 为底，按 key 覆盖（dict 值递归合并），再 `SshConfig.model_validate`。overlay 保持稀疏 dict，避免 `SshConfig` 默认值吃掉 `default.ssh` 的非默认值（如 `public_port=30033`）。
5. `ssh_config` fixture：`env` 为空或 `default` → 返回 `_registry(request).get("ssh_config")`；否则校验登记 → 合并 overlay。`deploy_ssh_executor` 与 `_default_ssh_config()` 不变。
6. `node_pool_config` fixture（session）：供用例消费。

## 4. k8s 用例改造与断言清单

| 步骤 | 操作 | 断言 / 期望值来源 |
|---|---|---|
| K0 | 从池按 `type` 取 master/node：类型未登记或 IP 全空 → SKIP；有节点但全 allocated → 等待 200 × `common.wait_timeout`（约 6000s），期间轮询原子申请，耗尽 → FAIL；`os != centos-stream9` → SKIP | 节点池声明 + 用户裁定（有界等待、超时 FAIL） |
| K1 | `master_converges`：上传并执行 master 脚本 | 断言同现有用例（containerd active / kubeadm v1.33 / kubectl 命令成功），来源=脚本目标与 kubectl 协议真值 |
| K2 | `node_joins`：从 master 现场取 join 命令，worker 加入 | 断言同现有用例；worker 名识别的 IP 候选改为所选 worker 节点的 `ip` |
| K3 | 无执行顺序依赖 | join token 现场生成；master 未就绪 SKIP |

## 5. 运行前提

- 仓库根有 `node_pool.yaml`；`.env` 提供 `SDP_SSH_CLOUD_PASSWORD`（用 cloud 环境时）。
- 远端环境已释放：【未运行验证】所有连接、安装、Ready 断言均未实跑。
- 静态 gate 可用：pytest / ruff / py_compile 在 workbuddy Python env。

## 6. 待确认项

无（B 类已全部拍板）。

## 7. 已采用的默认假设（D 类）

- `vip` 只登记不参与断言。
- node_pool.yaml 入库，密码用占位符。
- `arch` 只登记；`os` 声明不符 SKIP，实际不符由运行时探针兜底。
- `--testkit-env` 不影响 k8s 节点机连接（沿用 default.ssh 跳板）。
- 节点全忙时有界等待：最多 200 次尝试、间隔取 `common.wait_timeout`（默认 30s，总上限约 6000s），耗尽 FAIL；类型未登记或 IP 全空仍 SKIP。

## 8. 九对账预登记

| # | 项 | 本任务落点 |
|---|---|---|
| 1 | 断言 | 现有断言不放宽；仅变更机器来源与 worker 名候选 |
| 2 | 代码模式 | 复用 `version_registry`/`basic_services` 直读 YAML 先例、testkit 占位符 API |
| 3 | 资源池姿态 | 节点按 type 原子申请（文件锁 + 原地改 status），session 退出释放；异常退出 atexit 兜底 |
| 4 | TODO 清零 | 扫描新增与改动文件零 TODO |
| 5 | 写死值清零 | 节点 IP 不在用例代码出现；跑写死值扫描 |
| 6 | 门控改动标注 | 未实跑的 cloud 连接标【未运行验证】 |
| 7 | 不可逆护栏 | k8s 用例仍为 destructive + `--allow-mutate` 门控 |
| 8 | 依赖声明 | 无新增第三方依赖 |
| 9 | 质量门 | py_compile / ruff / collect / yaml 解析 / 默认 SKIP 全绿 |
