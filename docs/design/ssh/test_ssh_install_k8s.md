# test_ssh_install_k8s.py 设计文档

## 设计目的

把 ECS 上安装最小 Kubernetes 集群的流程固化进测试仓：1 master + 1 node，安装脚本上传到目标 ECS 后执行。真源脚本 = `scripts/k8s-install/`（由 `Downloads/k8s-install/v1.33/` 通用化而来：去硬编码、参数化、幂等、修 bug），用例负责「上传 → 执行 → 协议真值断言」闭环。版本锁定 k8s v1.33 + CentOS Stream 9，CNI = Cilium（kube-proxy-free）+ Hubble。

**核心方案**：两用例**无执行顺序依赖**。join 命令在 node 用例运行时从 master 现场取（`kubeadm token create --print-join-command`，token 可重复生成），因此 node 用例的前提是「节点池中申请到空闲机器」与「master 集群已就绪」这一环境事实，而非 master 用例在本次会话跑过。master 不可达/未 init → SKIP，不误报 FAIL；不引入 pytest-dependency（本仓无先例、pyproject 无依赖）。机器由 `node_pool.yaml` 按 `type` 申请，session 级占用（`status: allocated`），退出释放回 `free`。节点全忙时**等待而非跳过**：循环 200 次、每次间隔 `common.wait_timeout`（默认 30s），期间轮询原子申请；耗尽仍无空闲 → FAIL 暴露容量不足；类型未登记或 IP 全空（配置缺失）→ SKIP。

## 运行前提

- `node_pool.yaml` 登记 `nodes`（ip/type/os/arch/vip/status）与 `environments`（发布环境对接信息）；用例按 `type=master/node` 申请 `status=free` 的机器，无空闲机器 → SKIP，部署节点零接触。连接凭据沿用 `default.ssh` 跳板（direct-tcpip 隧道到目标机）。
- config.yaml 顶层 `k8s_install` 段只登记安装参数（pod/service cidr、repo、monitoring）。
- 目标 ECS：CentOS Stream 9、root 可登、systemd、yum/dnf；`pkgs.k8s.io` 与 `download.docker.com` 可达。非 Stream 9 → SKIP。
- 远端脚本目录 `/root/sdp/k8s-install/`（用例上传，节点自持；不经 `node.remote_work`）。
- 执行需 `--allow-mutate`：用例标 `destructive`，`conftest.py` 门控默认 SKIP。
- 本次交付远端环境已释放，所有远端行为【未运行验证】；仅跑静态 gate。

## 判定权独立性（oracle 分层）

| 层 | 权威 | 断言 |
|---|---|---|
| 协议真值（天然独立） | 系统/kubectl 事实 | `getenforce`=Permissive、`sysctl ip_forward`=1、`systemctl is-active containerd`=active、`kubeadm version`=v1.33.x、节点 Ready、节点数≥2 |
| 规格权威 | config.yaml `k8s_install` | pod/service cidr 传入脚本（不回读自证） |
| installer fidelity | 脚本明示目标 | helm repo 含 cilium 与 kube-prometheus-stack |

无「实际行为」来源的断言，不存在把缺陷固化成期望值的风险。Hubble dashboard 导入结果非集群可用前提，脚本只提示不阻断断言。

## 接口定义

```python
class K8sInstallConfig(BaseModel):
    pod_cidr / service_cidr: str
    k8s_repo / containerd_repo: str
    monitoring: bool

@pytest.fixture(scope="session") def k8s_install_config() -> K8sInstallConfig
    """直读顶层 k8s_install 段（ConfigRegistry 只见 default/envs，同 version_registry）。"""

@pytest.fixture(scope="session") def master_node() -> Iterator[NodeEntry]
@pytest.fixture(scope="session") def worker_node() -> Iterator[NodeEntry]
    """从 node_pool.yaml 原子申请 free 节点，忙则等待 200×wait_timeout，超时 FAIL；退出释放。"""

@pytest.fixture(scope="session") def master_executor() -> Iterator[SSHExecutor]
@pytest.fixture(scope="session") def node_executor() -> Iterator[SSHExecutor]
    """经 default.ssh 跳板 direct-tcpip 到申请到的节点 IP；不可达 SKIP。"""

def test_install_k8s_master_converges(master_executor, k8s_install_config) -> None
def test_install_k8s_node_joins(node_executor, master_executor, worker_node, k8s_install_config) -> None
```

## 脚本契约

### install_master.sh

参数：`--pod-cidr` / `--service-cidr` / `--k8s-repo` / `--containerd-repo` / `--iface` / `--monitoring`。
流程：`prepare → containerd → kubeadm → sandbox_image 对齐 → kubeadm init（skip kube-proxy）→ helm → Cilium → [Prometheus + Hubble]`。token 现场生成打印。
幂等：containerd/kubeadm/helm 存在即跳过安装；用例侧 `kubectl get nodes` 非空则跳过整个安装直接断言。

### install_node.sh

参数：`--k8s-repo` / `--containerd-repo`。
流程：`prepare → containerd → kubeadm → sandbox_image 对齐`。**不做 join**（join 由用例现场取命令执行）。

### 相对原脚本的改动

- 去除一切硬编码：无凭据、无仓库私有地址、无写死 IP；全部参数化。
- 修 v1.33 脚本 bug：dashboard 导入赋值 `http_code` 却判断 `$http_status` → 统一为 `http_code` 并与 `200` 比较；HTTP 非 200 降级为非阻断告警。
- 去除 master 里 `kubectl create namespace cilium`（Cilium 实际装 `kube-system`，原脚本留了个空 namespace）。
- 幂等改造：重复执行不重装已有组件；不内置 `kubeadm reset`（避免误删集群）。

## 节点名识别（B3 判据）

不假设 `hostname -s` 等于 k8s 节点名。join 前从 master 侧 `kubectl get nodes -o name` 取节点集，join 后取差集，新增节点名即 worker 的断言目标；若集群已有 ≥2 节点（重复执行），按 hostname/IP 后缀在已注册节点名中匹配。匹配不到 → FAIL 并列出实际节点名，不静默通过。节点 Ready 与节点数 ≥2 均从 master 侧查询（独立 oracle）。

## 状态隔离与清理

- 两用例不共享用例状态；join token 现场生成、不落盘、不过期风险。
- 失败保留现场（skip_cleanup_on_failure 语义）；上传脚本留在远端目录，不删除。
- 乱序执行：任一用例单独可判定；node 只认集群环境事实，不认前序用例痕迹。

## 当前验证级别

远端环境释放 → 不真实执行。静态 gate：`bash -n`（两脚本）、`py_compile`、`pytest --collect-only`（2 用例）、`ruff`、写死值扫描、九对账。所有远端结论标注【未运行验证】。

## 变更历史

| 日期 | 变更 |
|---|---|
| 2026-12-04 | 初版：1.33/Stream9 安装脚本 + 双用例 + 设计文档；join token 现场获取裁定（用户补充） |
