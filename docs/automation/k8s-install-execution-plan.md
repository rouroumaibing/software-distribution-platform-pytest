# 执行方案 — ECS 通用 k8s 安装用例（1.33 / CentOS Stream 9）

> 阶段：Phase 2｜上游：gap-analysis + exploration｜下游：实现

## 0. 核心结论

- 产物三类：① `scripts/k8s-install/install_master.sh` + `install_node.sh`（1.33/Stream9 通用安装脚本）；② `TestCase/ssh/test_install_k8s.py`（master/node 两用例）；③ `docs/design/ssh/test_install_k8s.md`（同名设计文档）。
- **两用例无执行顺序依赖**：node 用例连 master 现场 `kubeadm token create --print-join-command` 获取 join 命令（token 可重复生成），master 未就绪 → SKIP。不引入 pytest-dependency。
- 全部远端行为【未运行验证】（环境已释放）；本次 gate = bash -n + shellcheck（可用则跑）+ py_compile + pytest --collect-only + ruff + 写死值扫描。
- marker = `ssh + destructive`，受 `--allow-mutate` 门控；默认收集时 SKIP，符合本仓分层约定。

## 1. 用例总览

| 用例 | 目标 | 前置 | 断言数 | marker |
|---|---|---|---|---|
| `test_install_k8s_master_converges` | master 侧脚本上传 + 执行 + 集群就绪 | `k8s_install.master_ip` 非空 + `--allow-mutate` | 6 | ssh, destructive |
| `test_install_k8s_node_joins` | node 侧脚本上传 + 现场取 token + join + 节点 Ready | `k8s_install.node_ip` 与 `master_ip` 非空 + master 可连且已 init + `--allow-mutate` | 4 | ssh, destructive |

## 2. 用例步骤拆解

### UC-01 `test_install_k8s_master_converges`

1. **前置**：读 `k8s_install.master_ip`；空 → SKIP。连目标机（default.ssh 跳板 direct-tcpip）。
2. **探测**：`command -v yum && [ PID1=systemd ] && cat /etc/centos-release` 含 `Stream 9`；不满足 → SKIP（避免在非 Stream9 上误装）。【未运行验证】
3. **幂等**：`kubeadm version` 已是 v1.33.x 且 `kubectl get nodes` 本节点 Ready → 跳过安装直接进断言（重复执行不重装）。
4. **上传**：`scp_via_jump` master 脚本到 `/root/sdp/k8s-install/install_master.sh`；`chmod +x`。
5. **执行**：`bash install_master.sh --...`（参数化 cidr/registry 等来自 config），超时 `INSTALL_TIMEOUT`。退出码 ≠0 → 失败，带完整 stdout/stderr。
6. **断言**（期望值来源见括号）：
   - A1 `getenforce` = Permissive（脚本 prepare 明示目标值）；
   - A2 `sysctl net.ipv4.ip_forward` = 1（脚本 kubernetes.conf 明示目标值）；
   - A3 `systemctl is-active containerd` = active（脚本 installContainerd 目标）；
   - A4 `kubeadm version -o short` 匹配 `v1.33.`（repo 锁 v1.33 通道）；
   - A5 `kubectl get nodes` 本节点 Ready（kubeadm init 成功语义；就绪轮询窗口）；
   - A6 `helm repo list` 含 cilium 与 kube-prometheus-stack（脚本 HelmRepoInit 目标）。

### UC-02 `test_install_k8s_node_joins`

1. **前置**：`k8s_install.node_ip` 与 `master_ip` 均非空；空 → SKIP。分别连 node 与 master。
2. **master 就绪探测**：master 上 `kubectl get nodes` 至少一个 Ready；不可达/未 init → SKIP（不是用例顺序依赖，是环境前提）。
3. **现场取 join**：master 上 `kubeadm token create --print-join-command` → 得到 `kubeadm join ... --token ... --discovery-token-unsafe-skip-ca-verification`；为空 → FAIL（master 状态异常）。
4. **幂等**：node 上 `kubectl get nodes` 已见本节点 → 跳过 join 直接断言。
5. **上传 + 执行**：node 脚本上传到 node 并执行（prepare/containerd/kubeadm/sandbox_image），再执行步骤 3 的 join 命令；退出码 ≠0 → 失败带输出。
   - join 前从 master 侧取节点集，join 后取差集识别 worker 节点名（不假设 hostname == k8s 节点名）；已有 ≥2 节点时按 hostname/IP 后缀匹配，匹配不到 FAIL。
6. **断言**（期望值来源）：
   - B1 `systemctl is-active containerd` = active（脚本目标）；
   - B2 `kubeadm version -o short` 匹配 `v1.33.`（repo 锁 v1.33 通道）；
   - B3 `kubectl get nodes <worker-name>` Ready（worker 名从 master 侧节点集差集得出，独立 oracle）；
   - B4 `kubectl get nodes` 节点数 ≥2（最小集群拓扑=1 master+1 node，用户拍板）。

### 断言期望值来源总表

| 断言 | 来源类型 | 具体来源 |
|---|---|---|
| A1/A2/A3/A4/A6 | 脚本明示目标值 | v1.33 master 脚本对应函数 |
| A5/B3/B4 | 协议真值 | kubeadm/kubectl 语义（节点 Ready 是集群加入的独立判据，不依赖脚本自报成功） |

无"实际行为"来源的断言 → 无缺陷固化风险。dashboard 导入等非集群可用前提的副作用只提示、不阻断断言。

## 3. 运行前提清单

- config.yaml 顶层新增 `k8s_install` 段（`master_ip` / `node_ip` / 可选 cidr / registry），空 IP → SKIP。
- `default.ssh` 跳板可达两目标机；凭据共用（密码走 `.env` 的 `SDP_SSH_PASSWORD`，或公钥免密）。
- 目标机 CentOS Stream 9、root、systemd、yum/dnf；`pkgs.k8s.io` 与 `download.docker.com` 可达。
- 执行需 `--allow-mutate`（destructive 门控）。
- 环境状态：远端已释放，本次**不真实执行**。

## 4. 待确认项

无（7 项已拍板 + 1 项用户补充裁定，全部闭环）。

## 4b. 已采用的默认假设（D 类）

见 gap-analysis §6（D1–D6）：远端目录 `/root/sdp/k8s-install/`、v1.33+Stream9+Cilium、cidr 默认值、官方源、协议真值断言、远端结论【未运行验证】。

## 5. 状态隔离与清理策略

- 两用例不共享用例状态；node 的 join token 现场生成，不依赖 master 用例执行痕迹。
- 脚本不含 `kubeadm reset`（避免误删集群）；重复执行走幂等探测分支。
- 失败保留现场（`skip_cleanup_on_failure` 语义）；上传的脚本文件留在远端目录，不删除。
- 乱序执行：任一用例单独运行均可判定（node 以 master 环境就绪为前提，非以前序用例为前提）。

## 6. 完成判据

1. 两个脚本 `bash -n` 通过；shellcheck 可用时无 error 级问题；
2. 用例 `py_compile` 通过、`pytest --collect-only` 收集到恰好 2 个用例；
3. ruff 检查通过；
4. 写死值扫描（skill `check_hardcoded_values.py`）零命中——master 脚本的 cidr 因此改为必填参数（用例本就从 config 显式传），不留默认网段；
5. 断言清单 A1–A6 / B1–B4 逐条有期望值来源，无放宽；
6. 九对账逐条对账完成；所有远端结论标注【未运行验证】。

## 7. 时间估算

静态实现 + gate 为主；远端执行时间盒不适用于本次（环境释放）。真实执行恢复后：master 安装按 30–60 分钟、node join 按 10–20 分钟预留（经验值，未运行验证）。

## 8. 骨架对照清单（写码前强制核验）

| 维度 | 先例 | 本方案 | 结论 |
|---|---|---|---|
| SSHExecutor 构造 | test_linux_basic_services.py:144 | 同一构造（host/port/username/password/timeout/jump_*） | 复用，不发明 |
| 上传方式 | `scp_via_jump(local, remote)` | 同 | 复用 |
| 命令执行 | `executor.execute(cmd, timeout)` + `SSHResult.exit_code/stdout/stderr` | 同 | 复用 |
| 连接重试 | `WaitHelper.until_true(connect+verify)` | 同 | 复用 |
| proxy 环境摘除 | `_PROXY_ENV` 模式 | 同 | 复用 |
| marker | ssh + destructive（test_deploy_sdp.py:26） | 同 | 复用 |
| 空配置 SKIP | config 字段空 → pytest.skip | 同 | 复用 |
| 配置读取 | 顶层段直读 YAML（basic_services_config 模式） | k8s_install 顶层段同型 | 复用 |
| join 命令 | 新实现（无先例） | master 上 `kubeadm token create --print-join-command` | 新实现，用户裁定依据 |
