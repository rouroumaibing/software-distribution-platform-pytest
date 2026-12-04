# 缺口分析 — ECS 通用 k8s 安装用例（1.33 / CentOS Stream 9）

> 阶段：Phase 0.5｜上游：用户任务 + 三轮拍板｜下游：exploration / execution-plan

## 0. 任务骨架（Phase 0）

- **目标**：把 `/Users/rouroumaibing/Downloads/k8s-install/` 的 6 个安装脚本固化为 pytest 仓内的通用 ECS k8s 安装用例；最小集群 = 1 master + 1 node，脚本上传到 ECS 后执行。
- **用例来源**：v1.33 两个脚本（`install_master_k8sv1.33_centosStream9.sh` / `install_node_k8sv1.33_centosStream9.sh`）+ `cilium hubble.docx`。
- **运行前提**：目标 ECS 可由 default.ssh 跳板机 direct-tcpip 隧道到达；config.yaml 登记 master/node IP。
- **完成判据**：脚本与用例通过全部静态 gate；断言清单逐条可追溯期望值来源；写死值零命中；远端行为一律标注【未运行验证】。
- **禁区**：远端环境已释放，不做任何真实连接或系统修改；不写/删共享库数据；不改 `--allow-mutate` 门控与 `.baseline-protected` 清单。

用户拍板（已闭环，不再问）：
1. 交付形态 = 通用脚本 + pytest 用例；
2. 版本范围 = 只做 1.33 + CentOS Stream 9；
3. 验证级别 = 静态分析，不实际验证；
4. 拓扑 = 1 master + 1 node，脚本上传 ECS 执行；
5. 脚本形态 = master/node 双脚本；
6. 用例结构 = master/node 两个用例（**无执行顺序依赖**：node 用例现场从 master 重新获取 join token，只依赖"master 已就绪"这一环境事实；master 不可达 → SKIP）；
7. 产物落点 = pytest 仓内。

## 1. 流程步骤拆解（数据流推演）

| 步骤 | 输入 | 产生者 | 输出 | 验证方式 | 缺口 |
|---|---|---|---|---|---|
| S1 读取目标机配置 | master_ip / node_ip | config.yaml 顶层 `k8s_install` 段（新增） | 两台目标地址 | 空值 SKIP 前置检查 | 段不存在 → 本次新增（A 类自取） |
| S2 建立 SSH 会话 | default.ssh 凭据 | `ssh_config` fixture（既有） | SSHExecutor（跳板隧道） | 未运行验证（环境释放） | 无（复用先例） |
| S3 上传脚本 | 本地 scripts/k8s-install/*.sh | 仓库资产 | 远端 `/root/sdp/k8s-install/*.sh` | scp_via_jump 返回码 | 无 |
| S4 master 装集群 | 上传的 master 脚本 | 用例执行 | kubeadm init 完成，集群可用 | 未运行验证 | 无（join 命令不在此产出） |
| S5 node 加入 | master_ip（配置） | node 用例连 master 执行 `kubeadm token create --print-join-command` 现场取 join 命令 | kubectl get nodes 两节点 Ready | 未运行验证 | master 不可达/未 init → SKIP 兜底（无 pytest-dependency，也不需要） |
| S6 断言集群就绪 | kubectl / helm 查询 | 只读探针 | 协议真值 | 未运行验证 | 无 |

## 2. 维度检查清单（补漏）

- **环境/账号/数据**：目标机需 CentOS Stream 9、root 可登、跳板可达——均为【未运行验证】；配置空值 SKIP 避免假绿。
- **调用顺序/隐含前置**：两用例无执行顺序依赖——node 现场从 master 取 join token（token 可重复生成）；唯一环境前提是 master 集群已就绪，不满足则 SKIP，不用 pytest-dependency。
- **凭据**：v1.23 华为云 SWR 账号密码硬编码（明文）是必须清除的写死值；1.33 已不用 SWR，但镜像仓库仍需可配置（registry 参数化）。
- **版本/分支**：只做 1.33 + Stream9，不做旧版兼容（用户拍板）。
- **副作用**：脚本会 stop firewalld、setenforce 0、改 sysctl、yum install、kubeadm init、helm install——重破坏性，必须 `destructive` marker + `--allow-mutate` 门控。
- **清理策略**：kubeadm reset 不在脚本内（避免误删）；用例失败保留现场（skip_cleanup_on_failure 语义）。
- **oracle 独立性**：断言期望值取自协议真值（节点 Ready / CNI pod Running / kubeadm version），不取自脚本自己打印的成功信息。

## 3. 缺口表（分流结果）

| 编号 | 缺口 | 类别 | 处置 |
|---|---|---|---|
| G1 | 目标 ECS 地址与凭据 | B | 真源消解：config.yaml 顶层 `k8s_install.master_ip/node_ip` + default.ssh 共用凭据；空则 SKIP。用户已确认拓扑，不再问。 |
| G2 | 脚本形态（单/双） | B | 已拍板双脚本。 |
| G3 | 用例结构（单/分/fixture） | B | 已拍板两个用例；用户补充裁定：token 可重新生成，故**无执行顺序依赖**，node 现场取 token。 |
| G4 | 产物落点 | B | 已拍板 pytest 仓内。 |
| G5 | join 命令如何传给 node | C→设计裁定 | node 用例连 master 现场执行 `kubeadm token create --print-join-command`（token 可重复生成、24h 过期问题自然消解），拿到 join 命令后在 node 执行；不落盘、不共享用例状态。 |
| G6 | 远端实际行为（OS/网络/kubeadm/CNI） | C | 环境释放 → 全部降级为静态探索，标【未运行验证】，不假装跑通。 |
| G7 | pytest-dependency 依赖 | A | 检索确认本仓无先例、pyproject 无依赖 → 不引入；因无执行顺序依赖，天然不需要。 |
| G8 | 部署节点当前不可达 | 环境 | connect.py 两次 SSH_BANNER_FAILED；环境已释放，属预期，不再重试。 |

## 4. B 类集中提问

已于本轮前完成三轮集中提问，7 项全部拍板，无遗留 B 类待确认项。

## 5. 回填台账（Phase 1–3 暴露但本表没预见的）

- **回填-1（用户补充裁定）**：join token 可单独重新获取 → 撤销"master 落盘 join 文件 + 顺序依赖"设计，改为 node 用例现场 `kubeadm token create --print-join-command`。影响：G3 / G5 / S4 / S5、§2 调用顺序条、exploration 差异表与执行方案对应条目全部同步。类别 = B（用户语义裁定），非阻塞，已闭环。
- **回填-2（Phase 4 写死值 gate）**：master 脚本原给 cidr 设了默认网段，被写死值扫描判为内网 IP 候选 → 改为必填参数（用例本就从 config 显式传），扫描清零。类别 = A（机械核对驱动），已闭环。
- **回填-3（Phase 4 自检）**：原设计假设 `hostname -s` == k8s 节点名，该假设不成立会导致 B3 误报 → 改为 join 前后 master 侧节点集差集识别 worker，重复执行时按 hostname/IP 后缀匹配，匹配不到 FAIL。类别 = A（逻辑自检），已闭环。

## 6. 已采用的默认假设（D 类，不阻塞）

- D1：远端脚本目录 `/root/sdp/k8s-install/`（对齐 `node.remote_work=/root/sdp/` 与 basic-services 自持路径约定）。
- D2：k8s 版本锁定 v1.33.x、OS CentOS Stream 9、CNI = Cilium（kube-proxy-free）+ Hubble + Prometheus（对齐 v1.33 脚本）。
- D3：service-cidr `10.247.0.0/16`、pod-cidr `10.0.0.0/16`（对齐原脚本，参数可覆盖）。
- D4：镜像源 `https://pkgs.k8s.io`、containerd 源 `https://download.docker.com`（对齐 v1.33 脚本，参数可覆盖）。
- D5：断言期望值来源为协议真值（kubelet/kubeadm 版本、节点 Ready、system pod Running、CNI daemonset Ready）。
- D6：所有远端命令执行结论标【未运行验证】，静态 gate 只保证语法/导入/收集/常量一致性。

## 7. B/D 类裁决记录

按 skill 可选启用双向正反论证。本轮 B 类由用户直接拍板，D 类为低风险默认值，不做额外论证——裁决理由即"对齐原始脚本 + 对齐仓库既有先例"，推翻条件：用户重新指定版本/OS/CNI 或目标路径。
