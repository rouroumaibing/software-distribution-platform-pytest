# 探索记录 — ECS 通用 k8s 安装用例（1.33 / CentOS Stream 9）

> 阶段：Phase 1（静态探索，环境已释放）｜上游：gap-analysis｜下游：execution-plan
>
> 本记录所有"实际行为"均为**脚本静态阅读 + 仓库先例代码阅读**所得，远端未执行，一律【未运行验证】。

## 0. 探索对象

- 真源脚本：`/Users/rouroumaibing/Downloads/k8s-install/v1.33/install_master_k8sv1.33_centosStream9.sh`（199 行）、`install_node_k8sv1.33_centosStream9.sh`（73 行）。
- 对照脚本：v1.23 / v1.25 master+node（仅用于识别版本差异，不纳入本次交付）。
- 仓库先例：`TestCase/ssh/test_linux_basic_services.py`（上传 + 幂等 + SKIP 模式）、`TestCase/ssh/test_deploy_sdp.py`（destructive marker + scp_via_jump + kubectl 断言）。
- 连接真源：`~/.workbuddy/skills/troubleshooting/config.yaml`（跳板 1.92.124.255:30033 / 私网 192.168.0.2）+ pytest `config.yaml` 的 `default.ssh`。
- 环境状态：`connect.py` 两次 `SSH_BANNER_FAILED`；用户确认远端环境已释放，转静态分析。

## 1. 请求与响应对照表

本任务非 HTTP 接口，改用"脚本步骤 → 静态可观测行为 → 期望断言"对照（全部【未运行验证】）。

| 步骤 | 脚本原文（节选） | 静态可观测行为 | 期望断言（期望值来源） |
|---|---|---|---|
| prepare | `systemctl stop firewalld` / `swapoff -a` / `setenforce 0` / `sysctl -p kubernetes.conf` | 关闭防火墙、禁用 swap、SELinux permissive、bridge-nf 转发开启 | 协议真值：`getenforce` = Permissive；`sysctl net.ipv4.ip_forward` = 1（脚本明示目标值） |
| installContainerd | `yum install -y containerd.io` + `SystemdCgroup = true` | containerd 安装并启用 systemd cgroup | 协议真值：`systemctl is-active containerd` = active；config.toml 含 `SystemdCgroup = true` |
| installKubeadm | `baseurl=https://pkgs.k8s.io/core:/stable:/v1.33/rpm/` + `yum install -y kubelet kubeadm kubectl --disableexcludes=kubernetes` | 安装 1.33 最新版 kubeadm/kubelet/kubectl | 协议真值：`kubeadm version -o short` 匹配 `v1.33.`（脚本 repo 锁定 v1.33 通道） |
| pullK8sImages | `PAUSEIMAGE=...; sed -i sandbox_image=...; kubeadm config images pull` | sandbox_image 与 kubeadm 要求版本对齐，镜像预拉 | 协议真值：`grep sandbox_image /etc/containerd/config.toml` 含 `pause:`（脚本 sed 目标） |
| installK8s (master) | `kubeadm init --apiserver-advertise-address=$IPA ... --skip-phases=addon/kube-proxy` | master 初始化，kube-proxy 由 Cilium 替代 | 协议真值：`kubectl get nodes` 本节点 Ready（kubeadm init 成功语义） |
| installHelm/RepoInit | `get-helm-3` + `helm repo add cilium/kube-prometheus-stack` | helm 与两个 chart repo 就绪 | 协议真值：`helm version` / `helm repo list` 含两 repo |
| installCilium | `helm install cilium ... --set kubeProxyReplacement=true ...` | Cilium 接管 kube-proxy，Hubble 三件套启用 | 协议真值：`kubectl -n kube-system get ds cilium` Ready（helm install 语义） |
| printJoinCommand（master 脚本） | `kubeadm token list` + `kubectl get ep kubernetes` | 输出 join 地址与 token 供人手工复制 | 用例不消费此输出；node 用例另走 `kubeadm token create --print-join-command` 现场获取 |
| installCilium/updateCilium | Prometheus + Hubble ServiceMonitor + Grafana dashboard 导入 | 监控面就绪 | 弱断言：`kubectl -n monitoring get pods` Running（helm --wait=false，就绪有延迟） |
| node pullK8sImages | 仅 sed sandbox_image + restart containerd | node 侧镜像由 join 时 kubelet 拉取 | 不单独断言镜像（脚本未 pull node 镜像） |

## 2. 与文档 / 代码推测的差异表

| 项 | 原脚本 / 直觉 | 静态发现 | 处置 |
|---|---|---|---|
| Hubble dashboard 导入判定 | 原脚本"导入成功/失败"提示 | 第 161 行赋值 `http_code`，第 162 行判断 `$http_status`（变量名不一致，恒走失败分支）；判断值也未与 `200` 数值比较写法一致 | 通用脚本改为 `http_code` 一致变量并与 `200` 比较；断言仅提示、不阻断（helm --wait=false 下 dashboard 导入非集群可用前提） |
| Cilium namespace | `kubectl create namespace cilium` 后又 `helm install --namespace kube-system` | 创建了一个空 namespace `cilium` 但 Cilium 实际装在 `kube-system` | 通用脚本去掉多余 namespace 创建（静态无害但误导） |
| node join 凭证 | 原脚本打印 `kubeadm join ... --token ... --discovery-token-unsafe-skip-ca-verification`，需人手工复制到 node | token 24h 过期，但可在 master 上 `kubeadm token create --print-join-command` 随时重新生成（用户裁定） | 用例设计：node 用例连 master 现场取 join 命令再在 node 执行；两用例无执行顺序依赖，master 未就绪 → SKIP |
| pytest 依赖机制 | 计划用 pytest-dependency | 全仓检索无 `pytest.mark.dependency` / pyproject 无依赖 | 不引入新依赖；用模块级 fixture 状态 + 远端 join 文件 + SKIP 兜底 |
| destructive 门控 | 直觉只需 `pytest.mark.ssh` | `conftest.py:113` 对 destructive marker 默认 SKIP，须 `--allow-mutate` 放行；且 `pytest_collection_modifyitems` 把 mutating 排在 destructive 前 | 用例标 `ssh + destructive`；SKIP 兜底兼顾未放行与 master 未跑 |
| 凭据硬编码 | v1.23 华为云 SWR 账号密码明文 | v1.33 无 SWR 登录，但 `registry_addr` 在 config.yaml 有（不带凭据） | 通用脚本不写任何凭据；镜像仓库参数从配置注入，凭据若需 login 由 .env 提供（本次不引入 login） |
| 辅助文档 | `cilium hubble.docx` | 二进制 Word，未纳入静态文本契约 | 不读取；CNI/监控行为以 v1.33 脚本为准 |

## 3. 隐含前提清单

1. 【未运行验证】目标 ECS 为 CentOS Stream 9（yum/dnf、systemd、root）；用例做只读探测，不符合即 SKIP。
2. 【未运行验证】default.ssh 跳板机可 direct-tcpip 到两台目标机；node 用例还需从 node 侧经跳板到达 master 执行 `kubeadm token create`。当前环境已释放，不验证。
3. 【未运行验证】`pkgs.k8s.io` / `download.docker.com` 在目标机可达（原脚本用官方源）。
4. 【未运行验证】`10.247.0.0/16` 与 `10.0.0.0/16` 不与目标 ECS 现有网络冲突（保留脚本默认，参数可覆盖）。
5. 【已确认】config.yaml 是 git 跟踪文件；`.env` 被 gitignore，凭据只进 `.env`。
6. 【已确认】`.baseline-protected` 清单不含本任务产物路径，可安全新增文件。
7. 【已确认】`pytest.ini` 注册了 `destructive` / `ssh` marker，`--strict-markers` 下无需新增 marker。

## 4. 本次探索未覆盖

- 远端真实 OS / 网络 / yum 源可达性 / kubeadm init 实际耗时与失败模式（环境释放，全部【未运行验证】）。
- Hubble dashboard 导入的 Grafana 实际 HTTP 行为（只做脚本变量修正，未验证导入结果）。
- 多 master / HA 拓扑（用户只要最小 1+1，明确不覆盖）。
- v1.23 / v1.25 旧版兼容（用户拍板只做 1.33，不覆盖）。
- ARM 架构（原脚本 x86_64 repo，本次不覆盖）。
