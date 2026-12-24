# ssh 部署用例（test_ssh_deploy_sdp）设计文档

## 1. 设计目的

生产发布链「大版本软件包从跳板机工作目录取出 → 镜像推送 → helm 提交 → 集群真实 Ready」缺少用例侧独立验证时，部署正确性只能由执行方自证，无法独立回答「包是否能部署、部署后环境是否正确」。

设计目标：`TestCase/ssh/test_ssh_deploy_sdp.py` 在真实跳板机环境上完整执行这条链，用 helm release 与 Pod Ready 证明部署结果；命令执行与状态收敛两阶段分离，失败可归因到具体远端命令。在此之上覆盖发布的全部四种部署形态（自建/外部 DB × 外部/自建 harbor 仓库），并支持断点续跑——重跑时不再重复部署已验证过的组合。

目标类型：**新功能**（用例层部署验证），复用已有 `SSHExecutor` / `WaitHelper` / conftest fixtures 与三层边界约定（`docs/conventions/CASE-DESIGN.md`）。

**核心方案**：部署语义由用例内 Python 函数以原子命令承载（解压 → load/tag/push → `helm upgrade --install`，与任何部署脚本零调用关系），提交与收敛两阶段分离——命令链失败归因提交阶段、环境不健康归因收敛阶段。组合矩阵 = `db_mode` × `registry_mode` 四具名用例函数 + `artifact-nfs` 存储正交轴；`--resume` 以 journal 包指纹只跳「已验证」组合，安装前清理永远全做。

起点状态：

- `config.yaml` 的 `version_registry` 段登记三组件包路径（远端 glob），顶层键即目标版本身份；本文档中的 `<version>` 是版本身份占位符，后续版本变化只改配置与包路径，不改本文档结构。
- `node_pool.yaml` 的 `environments.<name>.ssh` 登记目标跳板机，`default.ssh` 恒为 SDP 部署节点（api 域名与 PG 直查锚定它）；`--testkit-env=<name>` 由 conftest 深合并只覆盖 ssh 段。
- 部署链语义（解压 → load/tag/push → `helm upgrade --install`）以本用例为真源（原 env 仓 run.sh 固化的语义已由本用例 Python 函数经 SSH 执行同构原子命令承接，见 §2.5；env 仓已退役）。
- 运行期开关：`clean_before_install`（安装前清理）、`helm_extra_sets`（环境级附加 `--set`）；组合矩阵为四个具名用例函数（不经配置开关）；`--resume` 为 CLI 选项。证书 secret 重建恒执行、自建 PG 探针地址与 gateway/harbor 安装参数均由代码派生/常量（不进配置）。

## 2. 设计逻辑

### 2.1 概念空间

| 概念 | 定义 | 与已有概念的关系 |
| --- | --- | --- |
| 版本身份 | `<version>`（形如 `YY.MM.PATCH`），标识一次大版本发布；三组件同车同号 | 来自 docs 仓 `shared/VERSIONING.md`；实际值取 `version_registry` 顶层键 |
| 制品身份 | 完整包名 `{组件}_{<version>}_{amd64\|arm64}_{北京时间秒级时间戳}.tar.gz`，标识一次具体构建 | 同一版本身份可对应多个制品身份（同版本多次构建） |
| 包候选集 | 跳板机工作目录中匹配 `version_registry` glob 的远端路径集合 | 由制品身份构成；glob 按版本+架构收敛，仍可能多候选 |
| 组合（combo） | `db_mode` × `registry_mode` 的一个取值对；token 形如 `database-local_registry-remote`，local=随平台部署的自建实例、remote=外部托管实例 | token 即具名用例函数名后缀（四函数=全矩阵排定，不经配置开关），ASCII 单一真源（中文对照仅存于常量注释）；另有正交的存储对接后缀 `_artifact-nfs`（见 §2.6） |
| bootstrap 仓库 | harbor 组合安装 harbor 之前用于拉取 chart 镜像的外部仓库（common 层 `registry_addr`/`registry_project`） | 不能按 `registry_mode` 解析：local 模式解析结果就是 harbor 自身，拿安装目标当 bootstrap 是鸡生蛋 |
| 安装前清理 | 卸载三组件 release → 删 5 个 TLS/CA secret → 删非保护 PVC 的收敛动作 | 语义固化于本用例 `clean_sdp`；postgres 数据卷（`postgres-data`、`data-postgres-*`）在保护名单 |
| 原子命令 | 经 `SSHExecutor.execute()` 单条下发、产出 `SSHResult` 的远端命令 | 单条命令是失败归因与 evidence 的最小单位 |
| 部署提交 | 包解压 → 镜像 load/tag/push → `helm upgrade --install` 的命令链 | 不含网关/cert/清理（各自独立阶段承接） |
| 运行收敛 | 提交后 helm release 存在、镜像 tag 正确、Pod Ready 的可观测状态 | 与「部署提交」分离：提交 exit 0 不等于环境可用 |
| 续跑日志 | evidence 根目录下 `.journal-<combo>.json`，内容 `{passed, stamp}`；stamp 为三组件 `component:build_stamp` 包指纹 | 挂 `evidence_writer.root`（跨运行稳定）；`--resume` 的跳过判据 |

### 2.2 功能视图

```mermaid
sequenceDiagram
    participant T as test_ssh_deploy_sdp
    participant C as config.yaml
    participant X as SSHExecutor（跳板机）
    participant R as Registry
    participant K as K8s

    T->>C: combo_token / resolve_db_config / resolve_registry_targets
    opt registry_mode=local
        T->>X: harbor 前置三层核验（文件→已就绪复用→镜像枚举）
    end
    T->>X: check_prerequisites（登录态/helm/kubectl/runtime/三包）
    T->>T: --resume 命中 journal → SKIP
    T->>X: clean_sdp（release/secret/非保护 PVC 清理收敛）
    T->>X: create_certs（5 个 TLS/CA secret 幂等重建）
    opt registry_mode=local
        T->>X: deploy_harbor（chart 安装+网关+节点 DNS/login+project）
        X->>R: harbor 就绪（A-harbor）
    end
    T->>X: ensure_pull_secret（docker-registry secret；不 patch default SA）
    T->>X: keycloak/PG 第三方镜像在位（包内 tar 或 pull 备货）
    opt db_mode=local
        T->>X: deploy_postgresql → A-pg
    end
    T->>X: check_database_ready（集群内一次性 pg client pod 探针）
    loop 每个组件
        T->>X: verify_package（tar -tzf）→ build_deploy_plan → commit_deployment
        X->>R: 推送 <registry>/<longname>:<version> → helm 提交
    end
    T->>X: wait_converged（helm list / get values / kubectl get pods）
    K-->>T: A4-A6 断言 → evidence 落盘 → 记续跑 journal
```

### 2.3 状态视图

```mermaid
stateDiagram-v2
    [*] --> 组合解析: 配置可解析
    组合解析 --> SKIP_notactive: combo 不在 active_combos
    组合解析 --> 前置检查
    前置检查 --> SKIP_prereq: harbor 文件缺失 / 登录态、helm/kubectl、runtime、三包任一缺失
    前置检查 --> SKIP_resume: --resume 且 journal 命中（已 PASS 且包指纹未变）
    前置检查 --> 清理收敛
    清理收敛 --> 清理失败: release/secret/非保护 PVC 有残留（A0 FAIL）
    清理收敛 --> 证书就绪: 三组 leftover 均为空
    证书就绪 --> 平台面部署: 5 secret 幂等重建完成
    平台面部署 --> 数据面就绪: harbor 就绪(A-harbor)与/或 PG 就绪(A-pg)按组合执行
    数据面就绪 --> SKIP_db: DB 探针不通
    数据面就绪 --> 部署提交: 包校验通过(A2)且逐组件命令链 exit 0(A3)
    部署提交 --> 提交失败: 任一命令非 0（含 helm template 预检）
    部署提交 --> 运行收敛
    运行收敛 --> [*]: A4-A6 全过 → PASS + 记 journal
    运行收敛 --> 收敛失败: 超时（A4-A6 FAIL）
```

### 2.4 核心取舍

1. **包选择采用「候选集 + build_stamp 降序取最新」，不依赖 `find_package()` 的第一个匹配。** `SSHExecutor.find_package()` 返回 `sftp.listdir()` 顺序下的首个匹配，顺序不确定；同一版本多次构建会产生多个候选。用例按包名时间戳降序选最新，并把实际选中路径写入 evidence——选择可解释、可复现。

2. **部署语义由用例层原子命令承载，不调用任何部署脚本。** 调脚本会引入与验证目标无关的前置条件，且脚本「不等待、不验证安装结果」与用例目标冲突。因此用 Python 函数在跳板机执行同构的原子命令，只保留 `helm template` 确定性预检；退役脚本（run.sh / deploy-without-harbor.sh）的部署职责由本用例承接，节点运维职责由 hub 仓 `scripts/sdp-node-ops.sh` 承接。

3. **提交与收敛分两阶段，收敛阶段用 `WaitHelper` 轮询。** 提交成功不等于环境可用；判据是真实运行状态，提交后独立轮询 `helm list`、`helm get values` 与 `kubectl get pods`。收敛总超时取 `ssh.wait_resources_timeout`，命令超时取 `ssh.wait_command_timeout`，间隔取 `wait_timing.interval`。两阶段分离给出清晰归因：命令链失败落在提交阶段，环境不健康落在收敛阶段。

4. **用例独立性优先：清理永远全做，续跑只跳「已验证」。** 部署用例之间必须状态隔离——`clean_sdp`（A0）不因续跑跳过；`--resume` 仅跳过「journal 记录已 PASS 且包指纹（`component:build_stamp`）未变」的组合，失败组合从干净状态全量重跑，新包上传自动失效旧记录。journal 挂 evidence 根目录而非带 run stamp 的运行目录，保证跨运行稳定。

5. **harbor 三层前置 guard，且 guard 与安装共享同一份 values。** 文件前置（chart tgz + harbor.crt/key）→ 已就绪复用探针（`_harbor_already_ready` 锚定 helm release 本体存在，kubectl apply 的孤儿网关 Deployment 不构成「已部署」）→ 安装前镜像枚举核验（缺镜像带清单 SKIP，不等到 ImagePullBackOff 轮询超时）。guard 若只核 `--set imageRegistry` 而不带安装同款 values，核验的将是 chart 默认 ref 而非安装对象，因此收敛为共享 helper `render_harbor_values`（repository 覆盖 + `global.security.allowInsecureImages` + imageRegistry + pullSecrets）。

### 2.5 层边界

| 本用例负责 | 不负责 |
| --- | --- |
| 远端包定位与结构校验、第三方镜像备货、helm 提交、环境 Ready | UI 展示（ui/ 层）、Hub API 编排逻辑（api/ 层） |
| 安装前清理、证书 secret 重建、平台入口网关部署、自建 harbor/集群内 PG 部署 | 外部部署工具的调用（本用例直接执行原子命令） |
| 部署动作的可观测证据与失败归因 | release 回滚（不可逆，越界） |
| 破坏性开关门控与环境缺失时显式 SKIP | registry login（凭据由跳板机环境或 deploy_harbor 内部提供） |

全量执行顺序由 `conftest.py` 的 `pytest_collection_modifyitems` 按 marker 分层：周边服务安装（`mutating`）→ SDP 部署（`destructive`）→ 其余验收层；层内保留收集顺序。`--allow-mutate` 与否均生效。

用例与任何部署脚本**无调用关系**：两者共享的是包结构与命令语义。节点初始化、镜像备货与清理等运维动作真源在 hub 仓 `scripts/sdp-node-ops.sh`；大版本聚合包由 hub 仓 `scripts/release.sh` 产出。

### 2.6 存储对接场景（artifact-nfs 组合）

hub 制品 PVC 挂**外部 NFS 静态 PV**（形态 A，设计真源=docs 仓 `shared/features/object-storage-switch.md` §6：客户已有 RWX 存储 → 制品 PVC 直接挂载，零新组件）。与 db×registry 维度正交：具名用例 `test_deploy_sdp_database_local_registry_remote_artifact_nfs` 与 `test_deploy_sdp_database_local_registry_local_artifact_nfs`（环境部署默认组合：全自建形态，token 带 `_artifact-nfs` 后缀），内部复用 `_run_deploy_combo(artifact_nfs=True)`。

```mermaid
sequenceDiagram
    participant T as _run_deploy_combo(artifact_nfs=True)
    participant C as config.yaml common.artifact_nfs
    participant N as NFS 服务端（测试机）
    participant K as K8s

    T->>C: server/path/storage/pv_name
    T->>N: A-nfs 前置：部署节点 → 2049 TCP 探测（部署节点与集群同 VPC，节点侧可达是集群侧挂载必要前提）
    T->>N: ensure_nfs_utils（mount.nfs 预检 + 自举安装）+ 真实 mount 预检（PV 同款 mountOptions）
    T->>K: clean_sdp（删 PVC）
    T->>K: helm --set artifact.source=nfs / artifact.nfs.{server,path,storage,pvName} / pvcEnabled=true（同键覆盖环境级 extras，仅 hub 计划）
    T->>K: chart 渲染预置静态 PV/PVC（volumeName 绑定、RWX、Retain + helm.sh/resource-policy: keep）
    T->>K: wait_converged（挂载失败 → hub 副本起不来，A6 兜底）
    T->>K: get_artifacts_pvc：Bound + volumeName==pv_name + 含 ReadWriteMany（A-nfs）
```

设计约束与取舍：

1. **PV 由 chart 渲染（形态 A 产品化，2026-12-07）**：hub chart `templates/artifacts-pvc.yaml` 按 `artifact.source=nfs` 交付预置静态 PV/PVC——server/path/pvName 与 config 对齐，volumeName 绑定、不做动态供给、不按副本建卷，多副本共享同一 PVC；PV 带 `helm.sh/resource-policy: keep` 与 `reclaimPolicy=Retain`，删 release 不连带删 PV、制品数据真身（NFS 服务端目录）不受影响。
2. **用例只做预检与断言**：2049 连通探测、`ensure_nfs_utils`（mount.nfs 预检 + 自举安装，缺失 fail 不 SKIP）、部署节点真实 mount 预检（PV 同款 mountOptions `vers=4.1`）——挂载能力问题在安装前确定性早失败，省掉整轮半程部署。
3. **挂载面只走 2049**：mountOptions `vers=4.1`，不依赖 rpcbind/mountd 端口面；NFS 导出面为任意主机可挂载。
4. **helm 五键同键覆盖**：`artifact.source=nfs` + `artifact.nfs.*` 四键 + `artifact.pvcEnabled=true` 追加在环境级 `helm_extra_sets`（云上默认 `pvcEnabled=false` 关制品面）之后，仅 hub 计划注入——RWX 静态 PV 满足多副本 filesystem 的 chart 护栏、开 PVC 挂载。
5. **绑定锚定**：A-nfs 断言 PVC `volumeName == pv_name`——证明绑的是 NFS 那块盘而非任意可用卷；配合 A6（挂载失败副本起不来）构成"供给正确 × 消费可用"双面闭环。

## 3. 核心数据结构

| 结构 | 关键成员 | 用途 |
| --- | --- | --- |
| `PackageCandidate` | `path`、`component`、`version`、`arch`、`build_stamp` | 包候选集元素；`build_stamp` 从完整包名解析，用于确定性选取与包指纹 |
| `DeployPlan` | `component`、`package`、`image_ref`、`chart_dir`、`namespace`、`helm_sets` | 单组件部署计划；`helm_sets` 按追加序组装（后者覆盖同键） |
| `DeployEvidence` | `steps: list[SSHResult]`、`workdir: str` | 一次提交的全部原子命令结果；`workdir` 用于 `finally` 回收临时目录 |
| `CleanEvidence` | `steps`、`leftover_releases`、`leftover_secrets`、`leftover_pvcs` | 清理阶段证据与收敛探针结果，直接产出 A0 断言 |
| `CertEvidence` | `steps` | 5 个 secret 重建的命令证据 |
| `ConvergeState` | `releases`、`image_refs`、`ready`（均 `dict[str, …]`） | 收敛阶段观测快照；与期望值比对产出 A4-A6 |
| `_PhaseClock`（非 dataclass） | `start`/`stop`/`summary`；每阶段 `{started, finished, wall_seconds}` | 阶段级墙钟：`SSHResult.duration` 只覆盖单条命令，phases 补齐轮询等待、本地构造与并行 overlap；证据 JSON 顶层 `phases` 段（含 `total`） |
| 续跑日志（JSON） | `{passed: bool, stamp: str}` | `.journal-<combo>.json`；非 dataclass，读写即校验，损坏按未记录处理 |

```mermaid
classDiagram
    class PackageCandidate {
        path: str
        component: str
        version: str
        arch: str
        build_stamp: str
    }
    class DeployPlan {
        component: str
        package: PackageCandidate
        image_ref: str
        chart_dir: str
        namespace: str
        helm_sets: list
    }
    class DeployEvidence {
        steps: list
        workdir: str
    }
    class CleanEvidence {
        steps: list
        leftover_releases: set
        leftover_secrets: set
        leftover_pvcs: set
    }
    class ConvergeState {
        releases: dict
        image_refs: dict
        ready: dict
    }
    PackageCandidate --> DeployPlan: 组装
    DeployPlan --> DeployEvidence: 执行产出
    CleanEvidence --> DeployPlan: 清理收敛后提交
    DeployEvidence --> ConvergeState: 提交后轮询
```

## 4. 接口定义

函数均实现在用例文件内，按执行链顺序分组；内部 helper（`_run_step`、`_pods_ready`、`render_pg_manifest`、`render_harbor_values`、`_harbor_already_ready`、`_harbor_missing_images`、`ensure_harbor_node_access`、`_find_harbor_chart`、`_gateway_helm_version`、`_extra_sets_value`、`_pvc_protected`、`_resource_names`、`_helm_release_names`）不单独列签名。均使用 conftest 提供的 `ssh_executor`（随 `--testkit-env` 切换）与 `wait_timing`。

```python
# ---- 组合解析：把 combo token 收敛为生效连接信息 ----

def combo_token(db_mode: str, registry_mode: str, artifact_nfs: bool = False) -> str:
    """拼 ASCII combo token（database-<mode>_registry-<mode>[_artifact-nfs]），token 即用例 id。"""

def resolve_db_config(common_config, db_mode: str) -> DbConfig:
    """按 db_mode 取生效 DB 连接信息（remote=外部托管 PG，RDS 语义）。"""

def resolve_registry_targets(common_config, registry_mode: str) -> tuple[str, str]:
    """按 registry_mode 取生效仓库地址与项目（local=自建 harbor）。"""

def db_helm_sets(db: DbConfig) -> list[str]:
    """外部 DB 的 chart 注入键：postgres.* / keycloak.database.*（bitnami externalDatabase 同构）。"""


# ---- harbor 前置与安装（仅 registry_mode=local） ----

def check_selfhosted_harbor_prerequisites(executor, harbor_cfg, bootstrap_base, storage_class, timeout) -> None:
    """三层 guard：文件前置（chart tgz + harbor.crt/key）→ 已就绪复用探针（锚定 helm
    release 本体）→ 安装前镜像枚举核验；缺失/缺镜像时 SKIP 并带具体清单。"""

def render_harbor_values(harbor_cfg, bootstrap_base, storage_class) -> list[str]:
    """guard 与安装共享的 values 单一真源：repository 覆盖（bitnamilegacy）+
    allowInsecureImages + imageRegistry + pullSecrets。"""

def deploy_harbor(executor, runtime, harbor_cfg, bootstrap_base, storage_class, timeout, interval, poll_timeout) -> dict:
    """自建 harbor 全流程：helm install（含残留 PVC 名单清理）→ 安装收口
    （helm 安装 + pods 收敛 + 网关 apply + envoy svc 发现 + Gateway Programmed
    真源=scripts/harbor/install-harbor.sh，上传节点执行）→ 节点 DNS/login
    （DaemonSet 证明）→ admin 口令取回 → project 创建；
    已就绪则复用探针早退，DNS/login/project 幂等收尾。"""


# ---- 通用前置检查：只读探测，任一缺失即 SKIP ----

def ensure_node_tools(executor, arch, timeout) -> None:
    """部署链硬依赖工具（nerdctl/helm）预检查与自举安装。节点 command -v 在位即过；
    缺失则从本地 sdp-pytest/scripts/<tool>/ 取对应架构官方二进制 tar
    （<tool>-*-linux-<amd64|arm64>.tar.gz，版本通配不写死，多版本自然序取最新）
    经 scp 上传安装（nerdctl tar 根下即二进制；helm tar 内嵌 linux-<arch>/helm）；
    本地包也没有 → FAIL（硬依赖不得降级 SKIP）。安装验收以 version 命令输出为准。"""

def ensure_certs(executor, namespace, domainname, timeout) -> None:
    """证书在位保证（生成真源=本仓 scripts/cert-build）：required 文件探测
    （CERT_DIR=/root/sdp/certs 唯一产物目录，ca.key 是 CA 存在性判定的输入）
    → 任一文件缺失即对全部四组件跑 self-signed-ca-cert.sh（CERTPATH=CERT_DIR，
    SAN 覆盖 <svc>.<ns>.svc.cluster.local 链与 *.<domainname>）→ 复测；补签失败
    SKIP 不假绿。全量重签语义：脚本对缺失 ca.key/ca.crt 会重建 CA——只补缺的
    部分会留下「新 CA × 旧组件证书」混合体，BackendTLSPolicy 以各 secret 的
    ca.crt 验证组件证书即 CERTIFICATE_VERIFY_FAILED（入口 503）。"""

@dataclass
class Prereqs:
    """check_prerequisites 的探测结果（version/arch/runtime/packages）。"""


def check_prerequisites(executor, registry, registry_addr, registry_project, namespace, timeout, registry_login_probe: bool = True, domainname: str = "") -> Prereqs:
    """校验部署链硬依赖工具（ensure_node_tools，arch 解析后即查）、kubectl（CCE
    节点自带件，缺失 SKIP）、registry 登录态、容器运行时、三包就位、证书在位
    （ensure_certs，缺失按组件自动补签）；返回 Prereqs（调用方按属性取，不记元组顺序）。
    登录态读 ${DOCKER_CONFIG:-$HOME/.docker}/config.json 的
    auths/credHelpers/credsStore（credential helper 场景不验秘钥，push 自证）；
    registry_login_probe=False 用于 harbor 组合——登录发生在 deploy_harbor 内；
    domainname = 证书 SAN 公开域名（入口 URL host 去 www. 前缀）。"""


# ---- 续跑：完成判据载体与跳过判定 ----

def _packages_stamp(packages: dict[str, PackageCandidate]) -> str:
    """包指纹：三组件 component:build_stamp，排序后 | 拼接。"""

def _combo_passed_before(evidence_writer, combo: str, packages) -> bool:
    """journal 存在且 passed 且 stamp 与当前包指纹一致才允许跳过。"""

def _record_combo_passed(evidence_writer, combo: str, packages) -> None:
    """收敛断言全过后写 .journal-<combo>.json（挂 evidence_writer.root）。"""


# ---- 安装前清理与证书重建：全新安装的闭合动作 ----

def clean_sdp(executor, namespace, timeout, interval, poll_timeout) -> CleanEvidence:
    """卸载 console/runner/hub release（hub 连带 keycloak 子 chart）→ 删 5 个
    TLS/CA secret → 删 ns 内全部非保护 PVC（postgres 数据卷受保护）。
    uninstall 不带 --wait（SSH 命令超时装不下 helm 默认 5m 等待），收敛由轮询
    探针证明；超时残留留在 evidence 交 A0 断言。namespace 不存在＝全新集群，
    直接返回空 evidence。T2R+T2U 清理计划，本用例为清理真源。"""

def create_certs(executor, namespace, timeout) -> CertEvidence:
    """按 CERT_SECRET_PLAN（secret 名 × 类型 × key↔文件映射，真源=本用例常量；
    证书文件真源=cert-build 产物 /root/sdp/certs）把证书文件幂等重建为
    console-ingress-tls/console-tls/hub-tls/hub-keycloak-tls/sdp-ca。
    每条 kubectl create secret --dry-run=client -o yaml | kubectl apply -f -；
    前置探针拒绝缺失/空文件，尾部 get secret 验证。与 clean_sdp 配对闭环。"""


# ---- 拉取凭据与第三方镜像备货 ----

def ensure_pull_secret(executor, namespace, registry_addr, timeout) -> dict:
    """平台 ns 拉取凭据收敛：docker-registry secret（不 patch default SA——平台不拥有该身份）；
    凭据全程留在节点（docker config.json 或 harbor-core-envvars Secret），
    命令串无凭据。真源：env pg_phase 的 SA patch 语义。"""

def ensure_registry_image(executor, runtime, image_ref, registry_base, stock, timeout) -> list[SSHResult]:
    """单镜像在位保证：pull 探针兼存在性证明，缺失时按 sdp-node-ops.sh stock 语义备货。"""

def ensure_bundle_images(executor, runtime, hub_package, registry_base, timeout, include_components=False) -> list[SSHResult]:
    """包内镜像 tar 全量备货：repo/tag 从文件名解析（支持嵌套 repo 路径
    images/sdp/busybox-1.36.tar → repo sdp/busybox，与 build.sh/chart/运行时
    引用同源），pull 探针命中跳过，缺失 load→tag→push（load 输出解析实际引用）。
    include_components=True 不跳过组件自身 tar 且不做 pull 探针（runner exec 镜像：
    节点本地缓存命中会让探针误判 registry 已有，无条件 push 幂等）。"""

def stock_registry_images(executor, runtime, images, registry_base, timeout) -> list[SSHResult]:
    """第三方镜像批量备货（pull/load → tag → push），ensure_registry_image 的底层。"""


# ---- 数据面：集群内 PG 与 DB 探针 ----

def deploy_postgresql(executor, namespace, image_ref, pull_secret, storage_class, timeout, poll_timeout) -> DeployEvidence:
    """内嵌 PG manifest 渲染（render_pg_manifest 占位符替换）+ 安装动作
    真源=scripts/postgresql/install-postgresql.sh（apply + rollout 收敛 +
    超时诊断，上传节点执行）；脚本超时不硬失败，终态留 A-pg 断言兜底。"""

def check_database_ready(executor, pg_image_ref, namespace, host, port, user, timeout) -> None:
    """集群内一次性 pg client pod 探针（kubectl run --rm，探针 Pod spec 经
    --overrides 显式挂 imagePullSecrets 保证拉取，不依赖 default SA）：探针 pod 位于消费者 pod 网络——*.svc 经集群
    DNS 原生解析、外部地址走 pod 网络 SNAT 路径，均无需节点侧绕行；覆盖
    集群内（db_mode=local）/外部（db_mode=remote）地址。"""


# ---- 包定位与部署提交 ----

def resolve_target_version(registry: VersionRegistry, requested: str = "") -> str:
    """从 version_registry 顶层键解析目标版本身份；多版本时要求显式指定。"""

def resolve_arch(executor) -> str:
    """get_architecture() 的 x86_64/aarch64 映射为 amd/arm；未知架构报错。"""

def list_package_candidates(executor, glob_pattern: str) -> list[PackageCandidate]:
    """列远端目录并按 fnmatch 过滤；解析包名得到制品身份，按 build_stamp 降序返回。"""

def verify_package(executor, pkg, longname: str, version: str) -> SSHResult:
    """远端 tar -tzf 校验包内 charts/<longname>/ 与 images/<longname>-<version>.tar。"""

def build_deploy_plan(pkg, registry_addr, registry_project, namespace) -> DeployPlan:
    """拼装镜像引用、chart 路径与 helm --set 基础两键。"""

def commit_deployment(executor, plan, runtime, timeout) -> DeployEvidence:
    """mktemp → tar -zxf → load/tag/push → helm template 预检 → helm upgrade
    --install；任一步非 0 立即中止并保留全部已执行命令，finally 回收临时目录。"""


# ---- 运行收敛 ----

def wait_converged(executor, namespace, components, timeout, interval) -> ConvergeState:
    """WaitHelper.until 轮询 helm list / get values 与 kubectl get pods，
    超时返回最后一次快照。"""


# ---- 部署面核验补充 ----

def check_storage_class(executor, storage_class, timeout) -> SSHResult:
    """helm_extra_sets 指定 artifact.storageClassName 时部署前只读校验该 SC 存在
    （云上部署前置预检；缺失属确定性错误，变更动作前早失败）。"""

def ensure_platform_gateway(executor, namespace, hostname, timeout, poll_timeout, interval) -> dict:
    """平台入口网关部署动作：GatewayClass/控制器探测（CCE 插件预装形态直接命中）
    → 缺失即调 pytest/scripts/gateway 三脚本安装（是否安装由探测结果决定：class 在=复用环境控制器；安装参数为代码常量 GATEWAY_CLASS/GATEWAY_ELB_ID_FILE，EG 版本从仓内 chart 资产文件名派生
    SKIP 带指引）：preload-gateway-images.sh（SWR 拉取 + ctr retag 节点预载，
    覆盖 EG v1.6.1 消费的 gateway/envoy/ratelimit 三镜像）→ install-gateway.sh
    （x-k8s.io 扩展 CRDs 幂等预应用 + helm --skip-crds 装 controller + 控制器
    available 等待 + GatewayClass 兜底声明）→ Gateway 幂等 apply（内嵌云上形态
    模板，https listener 引 console-ingress-tls）→ envoy 数据面资源收敛
    500m/512Mi（EnvoyProxy CR 优先、CCE envoy-gateway-config 兜底）→ 安装形态
    wire-gateway-elb.sh（CCE 云供应商要求 Service 显式 elb.id 注解，裸
    LoadBalancer 不自动建 ELB；elb_id_file 留空 = 环境自行管理 ELB）→ Gateway
    address 出来后幂等写节点 /etc/hosts（Envoy 按 SNI 路由必须保留域名）。"""

def probe_ingress_gateway(executor, namespace, api_base_url, timeout) -> dict:
    """平台入口网关探针（A-gateway 验证侧；部署侧见 ensure_platform_gateway）：
    HTTPRoute 在位（chart 自带 hub/console 路由）+ 入口域名 HTTP 可达
    （api_base_url 取自配置，200/401/404 均判链路存活；留空则只查 HTTPRoute）。"""


# ---- 集群监控栈与告警下发（monitoring ns） ----

def detect_prometheus_operator(executor, timeout) -> bool:
    """集群已有 prometheus-operator 判定：CRD 与 operator deployment 双条件
    （只查 CRD 会被旧栈残留误报——CRD 在而 deployment 不在即残留态）。"""

def wire_sdp_alerts_helm_sets(plan: DeployPlan, labels: str) -> None:
    """平台告警规则的 helm 参数（alerting.rules.* 通道）：两条集群形态路径共用，
    同时开 hub /metrics 抓取（alerting.metrics.*，与 PrometheusRule 同一 operator 前提）。"""

def ensure_cluster_monitoring_stack(executor, timeout, chart_version="") -> dict:
    """路径二：集群无 prometheus 时自装 kube-prometheus-stack 全栈（评估+Alertmanager）。
    驱动侧 ghcr OCI pull → scp 上节点 → server-side apply CRD → helm install 本地
    tgz（镜像全走 m.daocloud.io 代理，admissionWebhooks 与 operator tls 双关，
    rule/SM/AlertmanagerConfig selector 全捡）；安装前 purge 残留 CRD（旧 field
    manager 持有会冲突），失败态 release 先卸保幂等。"""

def wire_sdp_alert_delivery(executor, namespace, webhook_url, timeout) -> dict:
    """告警投递目标接线（AlertmanagerConfig CR，severity 单通道全路由）：消费 config
    `alerting_delivery_webhook_url`（空则不调用），manifest 驱动侧生成、节点 apply
    幂等；CR 经 operator 消费（selector 约定见 hub 仓 scripts/alerting/
    alertmanager-config.example.yaml），真实投递以目标系统收到为准。"""


# ---- 存储对接场景（artifact-nfs 组合） ----

def check_artifact_nfs_reachable(executor, server: str, timeout) -> tuple[bool, str]:
    """只读探测：部署节点 → NFS 服务端 2049 TCP 可达（节点与集群同 VPC，
    节点侧可达是集群侧挂载必要前提；不通为确定性错误，早失败）。"""

def check_artifact_nfs_real_mount(executor, server: str, path: str, timeout) -> None:
    """部署节点真实 mount 预检（PV 同款 mountOptions vers=4.1，只走 2049）：
    目录不存在 / 权限不通在此确定性早失败，省掉整轮半程部署。"""

def get_artifacts_pvc(executor, namespace, timeout) -> dict:
    """读制品 PVC 绑定态（kubectl get pvc -o json，按 *-artifacts 后缀唯一匹配）：
    {bound, volume_name, access_modes, detail}，产出 A-nfs 断言与 evidence。"""
```

**执行链协作总结**（`test_ssh_deploy_sdp` 主体的阶段顺序）：

1. `resolve_db_config` / `resolve_registry_targets` 收敛生效连接信息（db_mode=local 的探针地址派生 `postgres.<ns>.svc`，对接 chart 默认 value，不进配置）。
2. harbor 组合先过 `check_selfhosted_harbor_prerequisites` 三层 guard（bootstrap 仓库取 common 层，鸡生蛋消解）。
3. `check_prerequisites` 只读前置检查（harbor 组合 `registry_login_probe=False`），任一缺失即 SKIP，不假绿。
4. `--resume` 且 journal 命中（已 PASS 且包指纹一致）→ SKIP。
5. `clean_before_install` → `clean_sdp` → A0 断言（清理永远全做，不因续跑跳过）。
6. `create_certs`（5 个 TLS/CA secret 幂等重建，恒执行——测试环境统一 cert-build 证书）
7. 平台入口网关 `ensure_platform_gateway`（GatewayClass 探测 + 缺失时 scripts/gateway 三脚本安装（ELB ID 文件=节点固定路径 /root/elb-id.txt）+ Gateway apply + envoy 资源收敛 + ELB 绑定 + 节点 hosts 固化）→ controller/applied/address/hosts 四断言。
8. harbor 组合 `deploy_harbor` → A-harbor 三项断言（pods ready / node login / 节点访问 DaemonSet）。
9. `ensure_pull_secret`（docker-registry secret；PG manifest 与 kubectl run 探针经 Pod spec 显式引用，任务 Job 经 chart 键 `execJob.taskImagePullSecrets` 引用；不 patch default SA）。
10. 第三方镜像在位：`ensure_bundle_images`（枚举 hub 包内非组件 `images/**.tar` 全量备货，repo/tag 从文件名解析与 build.sh/chart/agentops 运行时引用同源；含嵌套 repo 路径）+ `ensure_registry_image`（PG 走节点 tar 兜底）+ runner 包备货（`include_components=True`，exec 镜像无条件 load→tag→push——hub 的 `EXEC_IMAGE` 指向此 tag，仓库缺它则 exec Pod ImagePullBackOff）。
11. `db_mode=local` → `deploy_postgresql` → A-pg 断言。
12. `check_database_ready`（集群内一次性 pg client pod 探针；selfhosted 在 PG 部署后、external 在部署前）；`db_mode=remote` 且全量部署再执行 `reset_artifact_store_identity`（先 `to_regclass` 探测 `platform_settings` 表是否存在，表缺失视为已复位——全新空库首次部署的正常路径；表存在才 DELETE `artifact_fs_identity`，clean 换盘后 hub 重新登记；增量跳过 clean 不换盘，无需复位）。
13. 逐组件 `verify_package`（A2）→ `build_deploy_plan`：`helm_extra_sets` 环境级附加 → hub 组件按 `detect_prometheus_operator` 结果分两路 wire 告警规则（路径 b 置 `monitoring_stack_install_needed`，components 前先 `ensure_cluster_monitoring_stack` 自装全栈）→ remote 组合追加 `db_helm_sets`（`postgres.*`/`keycloak.database.*`）→ local 组合追加 `keycloak.image.repository` 指自建仓库；追加序保证同键后者覆盖。
14. `alerting_delivery_webhook_url` 非空且监控栈在位 → `wire_sdp_alert_delivery`（alert_delivery 阶段，AlertmanagerConfig CR 幂等 apply；URL 空 = 不触碰集群监控栈，收发层用例门控不变）。
15. 逐组件 `commit_deployment`（A3）。
16. `wait_converged` → 逐组件 A4（release 存在）/ A5（running 镜像 == 包内 chart 声明）/ A6（Pods Ready）。
17. `probe_ingress_gateway` 探针 → A-gateway 判活 evidence。
18. evidence 落 `deploy-sdp-<combo>.json`（多次运行互不覆盖，含 `phases` 分段墙钟与 `monitoring`/`alert_delivery` 段）→ 记续跑 journal。

**增量部署语义**（由既有开关 `clean_before_install` 派生，不设独立旋钮；evidence 顶层带 `incremental` 布尔）：

- `clean_before_install=true` = 上述执行链全量。
- `clean_before_install=false`（迭代增量）：跳过 clean；stock 恒执行（ensure_* pull 探针幂等备货——增量部署新包也必须备货，在位秒回成本仅探针）；certs/gateway/PG 改在位断言（A-inc：certs 五 secret 在位、Gateway `sdp-gateway` 有 status address、节点 hosts 固化在位、PG pods ready + database ready）；prerequisites/pull_secret/harbor（already-ready 早退）/组件 helm upgrade/converge/post_verify 不变。前提 = 同环境全量成功跑过一次；环境漂移由 A-inc 断言 FAIL 暴露，改回 true 重跑即自愈。

**函数 → 真源映射**（env 仓 2026-12-10 裁定退役：原 env 仓真源已内嵌本用例或迁 hub 仓）：

| 函数 | 真源 |
| --- | --- |
| `clean_sdp` | 本用例（T2R+T2U 清理计划；语义固化自原 env 仓 clean-without-harbor.sh，该脚本随 env 仓退役） |
| `create_certs` | 本用例 CERT_SECRET_PLAN（证书文件真源=cert-build 产物） |
| `deploy_postgresql` | 安装真源=本仓 `scripts/postgresql/install-postgresql.sh`（apply + 收敛等待 + 超时诊断）；manifest 模板内嵌本用例 |
| `deploy_harbor` | 安装收口真源=本仓 `scripts/harbor/install-harbor.sh`；values/gateway 真源=本用例内嵌模板（`render_harbor_values`/`HARBOR_GATEWAY_TEMPLATE`，语义固化自原 env 仓 harbor/values.yaml + harbor-gateway.yaml） |
| `ensure_platform_gateway` | 安装真源=本仓 `scripts/gateway/` 三脚本 + chart tgz（镜像预载/安装/ELB 绑定）；Gateway 本体为本用例内嵌模板 |
| `ensure_pull_secret` | pg_phase 的 SA patch 语义 |
| `ensure_registry_image` / `stock_registry_images` | hub 仓 `scripts/sdp-node-ops.sh` stock |
| `ensure_certs` | 生成真源=本仓 `scripts/cert-build/`（self-signed-ca-cert.sh 单组件补签；cert-create.sh 四组件一次性编排，节点手工初始化用；hub 仓为脚本真源随版本包发布） |

**内部约定**：远端临时目录用 `mktemp -d` 创建、命令链以绝对路径引用其内文件；`SSHResult.exit_code` 是提交阶段的唯一成功判据，`helm template` 预检失败视为确定性错误立即中止。证据经 `evidence_writer` 落 evidence，字段为 command/stdout/stderr/exit_code/duration；顶层另含 `phases` 分段墙钟（prerequisites/clean/harbor/certs/gateway_setup/pull_secret/stock/postgres/package_verify/components_commit/converge/post_verify + total，各段 started/finished 为 UTC ISO、wall_seconds 为墙钟秒；harbor 段跨 P-9 后台线程区间）。

## 5. 一致性校验

| 维度 | 检查项 | 结论 |
| --- | --- | --- |
| 概念一致性 | 版本身份与制品身份全文分离；combo token 全文单一词形（`database-*_registry-*[_artifact-nfs]`）；amd/arm 与包名 amd64/arm64 的映射只在 `resolve_arch` 与 `PackageCandidate` 出现 | 闭环 |
| 状态完备性 | 状态机每个驻留态有后继；SKIP 分支覆盖 combo 未激活/harbor 文件缺失/前置缺失/resume 命中；清理残留、提交失败、DB 探针不通、收敛超时均 FAIL 不假绿 | 闭环 |
| 接口完备性 | 执行链协作总结中的每个阶段都有对应函数；guard 与安装共享 `render_harbor_values`，无「核验对象 ≠ 安装对象」错位 | 闭环 |
| 层次一致性 | 用例承担部署组合编排（含平台入口网关、集群内 PG/自建 harbor 的部署函数）与状态验证；combo 选择属运行期语义；DNS/ELB/CCE 插件等集群共享基础设施属环境前置；release 回滚不在本层 | 闭环 |
| 安全性 | 凭据全程留在节点（pull secret 远端组装，命令串无凭据、无回显）；harbor admin 口令由 chart 随机生成、只在远端 shell 变量内流转；外部 DB 密码经 `helm --set` 注入（与 env 真源同型，落 release Secret） | 闭环 |
| 可靠性 | 失败立即中止 + `finally` 回收临时目录；`helm upgrade --install` 幂等；包候选多值按时间戳确定性选取；清理收敛有轮询探针 + A0 断言兜底；未做 release 回滚（不可逆、越界） | 闭环 |
| 可测试性 | 每步 `SSHResult` 落 evidence；提交/收敛分阶段可独立定位失败；combo 间状态隔离可独立复跑；`--resume` 支持断点续跑 | 已实测 |
| 可调试性 | evidence 保留 command/stdout/stderr/exit_code/duration，失败归因到具体命令；SKIP 消息携带具体缺失清单 | 闭环 |

**断言与期望值来源**（承接三层边界与三段判据：动作成功 + 环境真实变化；ssh 层不要求 `uiReflected`）：

| # | 断言 | 期望值 | 来源 | 验证状态 |
| --- | --- | --- | --- | --- |
| A0 | `clean_before_install=true` 时清理收敛：release/secret/非保护 PVC 全部消失 | 探针快照三组 leftover 均为空；postgres 数据卷在 protected 清单 | 本用例 clean_sdp 清理计划 + 内嵌 PG manifest（保护名单） | 已实测（四组合） |
| A1 | 三组件包候选集非空，选中路径匹配 glob | hub/console/runner 各 1 条非空路径 | 配置 `version_registry` + 远端事实 | 已实测（四组合） |
| A2 | 每包含 `charts/<longname>/` 与 `images/<longname>-<version>.tar` | `tar -tzf` exit 0 且列表含两条 | 本用例包结构约定（verify_package 常量） | 已实测（四组合） |
| A3 | 每条部署命令链 exit 0 | `SSHResult.exit_code == 0` | 原子命令语义 | 已实测（四组合） |
| A4 | 三个 helm release 存在 | `helm list -n <ns>` 含 hub/runner/console | 配置 namespace | 已实测（四组合） |
| A5 | running 镜像 == 包内 chart `imageAddr` 声明（不可变 tag=版本+构建时间戳） | 解包后从 chart values 解析引用，与 kubectl 实测镜像等值比较 | docs 仓 VERSIONING.md §3 | 解析/断言已实现；新 tag 形态真跑【未运行验证】（云重建后） |
| A6 | 三组件 Pods Ready | 全 Running/Ready，轮询不超 `ssh.wait_resources_timeout` | 配置项 | 已实测（四组合） |
| A-pg | 集群内 PG 就绪（仅 `db_mode=local`） | `deploy/postgres` 全 replica Ready | 本用例内嵌 PG manifest | 已实测（local 两组合） |
| A-harbor | 自建 harbor 就绪（仅 `registry_mode=local`） | harbor pods 全 Ready + 节点 login 成功 + 节点访问 DaemonSet ready + project API 可达 | 本仓 scripts/harbor/install-harbor.sh | 已实测（local 两组合） |
| A-sc | helm_extra_sets 指定 storageClassName 时该 SC 在集群中存在 | `kubectl get storageclass` 命中；缺失在变更动作前 FAIL | 云上部署前置预检 | 已实测（配置未指定时不触发） |
| A-nfs | 制品 PVC 绑定静态 NFS PV 且带 RWX（仅 artifact-nfs 组合） | `*-artifacts` PVC 唯一且 phase=Bound、`spec.volumeName == artifact_nfs.pv_name`、accessModes 含 ReadWriteMany；前置：2049 可达探测 + PV apply exit 0 | config `common.artifact_nfs`（配置权威）+ chart 制品 PVC 命名契约 | 冒烟【未运行验证】（组合首跑待执行；探测/PV 渲染已离线核验） |
| A-gateway | 平台入口网关部署 + 链路存活 | 部署侧：控制器在位（或按开关安装）+ Gateway applied + status address 非空 + 节点 hosts 固化；验证侧：hub/console HTTPRoute 在位 + `<api_base_url>/users` 返回 200/401/404 | ensure_platform_gateway + e2e-smoke 先例 | 部署侧【未运行验证】（云环境重建后真跑）；验证侧已实测（四组合，entry 404 判活） |
| A-runner-online | runner 注册链路端到端（console 同款 API 全链路：① join-bundle 取凭证/注册地址（ensure_runner_enroll_secret，helm 前置）→ ② runner helm 部署消费 → ③ GET /targets 查状态） | ③ 段：probe_runner_online 轮询（8 轮 × 15s，总窗 120s）末轮 `status=="online"` 且 `lastHeartbeatAt` 距今 ≤120s；① 段：join-bundle 响应 gatewayUrl/caFingerprint/apiBaseUrl 非空 + expiresIn=="24h" | hub models TargetStatusOnline + runner 心跳 15s（client.go:327）+ e2e-verify.sh:55 心跳新鲜窗口先例；console 判据 = TriggerRunDialog `status==='online'` | 已实现【未运行验证】（真集群首跑采证：实际转 online 时延、节点与 hub 时钟偏差对 age 的影响） |

| A-inc | 增量模式环境在位（仅 `clean_before_install=false`）：certs 五 secret 存在、Gateway `sdp-gateway` 有 status address、节点 hosts 固化、（db_mode=local）PG pods ready + database ready | 在位探针 exit 0 / jsonpath 非空 / `_pods_ready` True | `common.clean_before_install` + 前提「同环境全量成功跑过一次」 | 已实现【未运行验证】（下次增量部署真跑） |

当前验证状态：A0-A6、A-pg、A-harbor 已在四组合真跑中全部实测通过；`--resume` 的跳过（journal 命中）与全量重跑（journal 删除/包指纹变化）两条路径均已实测。

**实现裁定**：

1. 不建 `deploy` 配置段：registry 取 `common_config.registry_addr` + `common_config.registry_project`，namespace 取 `api_config.namespace`，容器运行时用 `node_runtime` 探测；harbor/PG 备选实例的连接信息按 combo token 从 common 段解析。
2. 用例不执行 registry login（harbor 组合的登录发生在 `deploy_harbor` 内部，凭据由节点环境提供）。
3. `version_registry` 多版本时由用例显式指定版本；单版本时取唯一顶层键。
4. harbor 组合的 bootstrap 仓库恒取 common 层（`registry_addr`/`registry_project`），不按 `registry_mode` 解析——拿安装目标当 bootstrap 是鸡生蛋。

## 6. 变更历史

| 日期 | 变更内容 | 原因 |
| --- | --- | --- |
| 2026-12-16 | runner 注册链路端到端验证（A-runner-online）：新增 `probe_runner_online` 探针（console 同款 GET /targets，KC Bearer JWT，解析 status + lastHeartbeatAt）+ post_verify 轮询段（8 轮 × 15s，总窗 120s，认证类失败 fail-fast）；`ensure_runner_enroll_secret`（本表前轮欠账补记：runner chart 消费 enroll-token 的 helm 前置编排，KC 授权 → targets 查重/创建 → join-bundle → patch Secret，RUNNER-ENROLL-ONLY-2026-12-16）增强 join-bundle 响应字段校验（gatewayUrl/caFingerprint/apiBaseUrl 非空 + expiresIn=="24h"，失败标记 FIELD-FAIL:<field>）；修复 `pick_id` 的 targets 列表解析（GET /targets 响应为 `{data:{items:[...]}}`（OKPaged），原实现把 data 当 list 迭代，真集群首跑必挂——本地 stub 按 list 回掩盖） | 用户拍板补「console 同款链路」部署验证（取凭证/地址 → 部署 runner → console API 查状态，status==online + 心跳<120s）；落点经对抗分析裁定并入 post_verify（runner 是 COMPONENTS 之一，功能面存活属部署验收应有之义；「幂等放行 × 一次性 token 串行必挂」攻击前提被证伪——ensure 无条件重签 token、hub GenerateEnrollToken 每次替换 EnrollToken 字段）；items 解析 bug 由契约矛盾检索暴露（e2e-verify.sh 用 data.items vs ensure 用 data=list，真源=common/response.go OKPaged） |
| 2026-12-10 | 新增具名用例 `test_deploy_sdp_database_local_registry_local_artifact_nfs`（自建 PG × 自建 harbor × NFS 制品盘，环境部署默认组合）；§2.6 时序图与设计约束对齐形态 A 产品化现状（PV 由 chart 渲染、用例只做预检、helm 五键同键覆盖），修正残留的 `apply_artifact_nfs_pv` 旧版叙述 | 用户拍板环境部署默认组合=全自建形态（云中立：registry_local 免外部仓库依赖、artifact-nfs 免云厂商 CSI）；漂移修正遵循"修一类缺陷顺手扫掉文档同型写法"（2026-12-07 形态 A 产品化时正文未同步） |
| 2026-12-09 | 组件 helm upgrade 加 `--force-conflicts`：节点 helm v4.3 默认 server-side apply，升级 E2E 等带外 kubectl set/patch（container-1 image、package-versions CM）在 live 对象残留字段所有权，helm 改同字段即 SSA conflict（UPGRADE FAILED 实测） | 部署是期望态权威，所有权冲突应由部署强制收敛；节点 kubectl 过老不支持 `apply --server-side`，无法带外抢所有权，helm 原生旗标是唯一收敛口 |
| 2026-12-09 | 增量模式保留 stock：备货段移出 `not incremental` 门控恒执行（ensure_* pull 探针幂等，在位秒回） | 增量部署新包同样需要第三方镜像备货——跳过 stock 省不了时间（探针秒级）却断新代码增量部署的路；组件镜像由 commit 阶段 push 不受影响 |
| 2026-12-09 | 撤销独立 `deploy_mode` 旋钮：增量语义改由既有 `clean_before_install` 派生（false=增量：跳过 clean/stock、certs/gateway/PG 改 A-inc 在位断言），evidence 顶层 `deploy_mode` 改 `incremental` 布尔 | 用户裁定：不引入新默认/新词汇——「是否保留旧部署面」本就是 clean_before_install 的意图分界，配置不携带环境已知状态的第二份拷贝 |
| 2026-12-09 | postgres 阶段 remote 分支修复：`check_database_ready` 恢复为 local/remote 共享（d70bb8f 重排缩进时被吞进 local 分支，remote 组合一度失去部署前 DB 探针）；`reset_artifact_store_identity` 移出死分支，落在 `elif db_mode == "remote"` 且仅全量部署执行（增量跳过 clean 不换盘） | 第一性原理修复：postgres 阶段语义=local 部署+探针、remote 探针+换盘复位，代码与设计文档（第 12 步/时序图共享探针）漂移，以文档意图为准复位代码 |
| 2026-12-09 | 新增 `deploy_mode` 运行期语义（QW-1）：`common.deploy_mode=incremental` 迭代增量——跳过 clean/stock（phases 记 `skipped`），certs/gateway/PG 改在位断言（A-inc：五 secret 在位 / Gateway status address / 节点 hosts / PG pods+database ready），prerequisites/pull_secret/harbor 早退/组件 helm/converge/post_verify 不变；config 与 config_models 增 `deploy_mode`（默认 full 不改现行为） | 用户拍板 QW-1（迭代部署省环境准备三段，收益最大）；kubectl 出包（QW-2①）探索发现与 G-7 已拍板设计冲突且 DefaultKubectlImage 不在部署链备货清单，转做 QW-1 |
| 2026-12-09 | 证据 JSON 新增顶层 `phases` 分段墙钟（`_PhaseClock`：prerequisites/clean/harbor/certs/gateway_setup/pull_secret/stock/postgres/package_verify/components_commit/converge/post_verify + total；started/finished=UTC ISO、wall_seconds=墙钟秒），harbor（P-9 后台线程）跨非连续区间显式 start/stop 打点 | 部署耗时分析需要分段报表：`SSHResult.duration` 只覆盖单条命令，轮询 sleep、本地构造与并行 overlap 不落任何命令；分段计时是验收其它部署优化项的前置数据源 |
| 2026-12-04 | 修正制品静态 PV 重跑策略：`reclaimPolicy` 由 Delete 改 Retain，apply 前主动 force delete 同名旧 PV（清 Released/Failed 与旧 claimRef）再建全新 Available 态；`helm_sets` 三键覆盖改为扁平字符串序列 | 组合全量首跑暴露：NFS 无 deleter 插件，Delete 在 clean 删 PVC 时把 PV 打成 Failed（`no deletable volume plugin matched`），同名 re-apply 因 spec 未变不清状态 → PVC 永久 Pending、hub 副本 Pending；另 artifact-nfs 的 `--set` 被写成嵌套 tuple，`shlex.quote` 报 TypeError |
| 2026-12-04 | 全量执行顺序按 marker 分层固化：周边服务（mutating）→ SDP 部署（destructive）→ 其余验收层，层内保留收集顺序，两种门控模式下均生效 | 用户要求周边依赖服务先跑、SDP 部署后跑 |
| 2026-12-04 | registry 登录态维持环境预配置：用例只读检查 `~/.docker/config.json` 的 host 条目存在性，不读取节点凭据文件、不代做登录；曾新增 `ensure_registry_login` 消费 `/root/dockerlogin.txt` 的方案已整体撤销 | 用户裁定登录步骤就要配置好，用例不接管登录 |
| 2026-12-04 | 新增存储对接场景（artifact-nfs 组合，§2.6）：具名用例 `…_artifact_nfs` + `_run_deploy_combo(artifact_nfs=)` 正交轴；新增 `check_artifact_nfs_reachable` / `apply_artifact_nfs_pv` / `get_artifacts_pvc` 三 helper 与 A-nfs 断言（PV 幂等 apply + helm 三键同键覆盖 + PVC volumeName/RWX 锚定）；config 增 `common.artifact_nfs`（server/path/storage/pv_name，server 空 = 组合 SKIP）；PV 用例内嵌渲染（SSOT 不下沉），reclaimPolicy=Delete 支撑组合独立重跑 | 用户裁定 hub 制品盘对接部署节点侧 NFS 服务（形态 A；postgres 留 EVS、制品功能从 pvcEnabled=false 关闭态转 NFS 承接）；探针证实 2049 集群侧已可达 |
| 2026-12-04 | config 字段裁撤（用户逐条拍板）：删 `db_host/db_port/db_user`（自建 PG 按 chart 默认 value 对接，探针地址派生 `postgres.<ns>.svc`）、`create_cert_secrets`（恒执行）、`active_combos`（parametrize 改四个具名用例函数，组合排定不经配置）、gateway 四键（是否安装由 GatewayClass 探测决定；class/ELB 文件路径为代码常量，EG 版本从仓内资产文件名派生）、registry_harbor 五键（chart 路径在节点 remote_work find 查找、证书目录并入 CERT_DIR 常量、bootstrap 仓库恒用 registry_addr/project、envoy 镜像常量定版 v1.36.3）、`ssh.key_filename`（测试环境密码认证） | 用户拍板（配置只留环境事实；安装形态决策归代码与脚本） |
| 2026-12-04 | SSH 认证改为客户端语义：删除代码内私钥路径约定，凭据二态收敛——配置密码走密码认证，免密环境由 SSH 客户端默认发现（agent / `~/.ssh/id_*`）完成认证；testkit executor 按凭据在场派生 `allow_agent`/`look_for_keys` | 用户指出私钥路径不应落代码（换环境即失效；有密码或已免密即无需该字段） |
| 2026-11-30 | 首版：三段式设计（前置条件 / 操作 / 断言），登记四项用户裁定与 G1-G7 缺口 | 用户要求先生成设计文档 |
| 2026-11-30 | 按 software-story-design 重构：补概念空间、功能/状态视图、核心取舍、数据结构、接口定义与一致性校验；断言 A1-A6 收口至 §5 | 用户要求梳理逻辑重新生成 |
| 2026-11-30 | 文档通用化：版本身份/制品身份改为 `<version>` 占位表达；新增用例与 run.sh 无调用关系的边界说明 | 用户要求通用版本 |
| 2026-12-01 | 新增 `clean_sdp` 安装前清理与 `clean_before_install` 开关；断言新增 A0 | 用户需求：部署前自动清理旧环境，全新安装 |
| 2026-12-01 | 新增 `create_certs` 证书 secret 重建与 `create_cert_secrets` 开关（CERT_SECRET_PLAN 数据化映射） | 用户需求：复刻手工建 secret 步骤，与 clean_sdp 闭环 |
| 2026-12-01 | 裁定不建 `deploy` 段并消解 `DeployConfig` 悬空签名：registry/namespace/runtime 改取现有配置段与 fixture | 缺口分析 A 类真源消解与用户 R1 裁决 |
| 2026-12-01 | 新增 `check_prerequisites` 前置检查函数：远端执行前提收敛为单一函数，缺失 SKIP | 用户要求 |
| 2026-12-01 | 部署组合矩阵：parametrize 2×2 生成 4 个独立用例 + `active_combos` 激活；新增 `deploy_postgresql` / `deploy_harbor` / `ensure_pull_secret` / `stock_registry_images` / `ensure_registry_image` / `check_selfhosted_harbor_prerequisites` / `check_database_ready`；新增 A-pg/A-harbor 断言 | 用户需求：自建/外部 DB × 外部/自建 harbor 四组合全覆盖 |
| 2026-12-01 | parametrize id 改 ASCII combo token 并两轮裁定词形：`<database-local\|database-remote>_<registry-local\|registry-remote>`；`db_mode`/`registry_mode` 值域对称对齐 local/remote | 用户不接受中文 id；local/remote 词形裁定 |
| 2026-12-01 | harbor SKIP-guard 三层化；guard 与安装收敛为同一份 values（`render_harbor_values`，bitnamilegacy repository 覆盖 + allowInsecureImages） | 用户要求安装前提前核验；bitnami 归档镜像源迁移 |
| 2026-12-01 | `ensure_pull_secret` heredoc 起始行接管道修复；`check_database_ready` 节点探针两处适配（ClusterIP 换算 + --net=host） | 真跑首轮暴露的执行链缺陷 |
| 2026-12-01 | `helm_extra_sets` 增 `image.pullPolicy=Always` | 同 tag 重推 × IfNotPresent：kubelet 只判 tag 存在不校验 digest，节点旧缓存顶掉新镜像（真跑证据链坐实） |
| 2026-12-02 | 新增 `--resume` 续跑：`.journal-<combo>.json`（evidence 根，`{passed, stamp}` 包指纹），仅跳已 PASS 且指纹未变的组合，清理永远全做；`deploy_harbor` already_ready 探针锚定 helm release 本体（孤儿 Deployment 不构成已部署）+ install 分支残留 PVC 名单清理；keycloak 镜像改从 hub 包内 tar 备货（`ensure_keycloak_from_bundle`，消解 quay 依赖） | 用户裁定用例独立性优先 + 真跑排障（PVC 残留密码错位 / 孤儿 Deployment 误判 / quay 抖动） |
| 2026-12-03 | `check_database_ready` 探针迁集群内：`kubectl run --rm` 临时 pod（消费者 pod 网络=权威探针位置，*.svc 集群 DNS 原生解析、外部地址走 SNAT 路径），删除 svc→ClusterIP 换算与 `--net=host` 两处节点侧绕行；签名去 `runtime` 参数 | 第一性原理=探针须回答「消费者网络位置能否到达 DB」，宿主机探针属网络位置错放（补 CNI 属改造被测环境，反向动作） |
| 2026-12-03 | 不可变 tag 落码：镜像 tag=版本+构建时间戳（build.sh 派生），`commit_deployment` 从包内 chart values 解析 imageAddr（真源=包内容，plan 期不再拼 version）；A5 升级为 running 镜像==包内声明；config `helm_extra_sets` 退役 `image.pullPolicy=Always`（IfNotPresent 回归正确契约）；keycloak 备货通用化为 `ensure_bundle_images`（枚举包内非组件 tar、文件名解析 tag，删除 KEYCLOAK_IMAGE_TAG 硬编码，消 chart 升级漂移） | 用户裁定（B7 + keycloak tar 通用化）；第一性原理=引用须唯一确定内容，身份唯一性由构造保证而非纪律 |
| 2026-12-03 | 新增 `ensure_node_tools` 工具自举预检查：check_prerequisites 在 arch 解析后调 ensure_node_tools（nerdctl/helm 缺则从本地 `scripts/<tool>/<tool>-*-linux-<arch>.tar.gz` 版本通配取最新上传安装，本地也没有 pytest.fail——硬依赖不降级 SKIP）；原 helm skip 探针退役，kubectl 探针保留（CCE 节点自带件无本地包语义） | 用户裁定（本地 scripts/ 二进制包替代 GitHub 下载自举；远端缺软件先查本地包，都没有报失败） |
| 2026-12-03 | gateway 安装沉淀为 `scripts/gateway/` 三脚本真源（install-gateway.sh：x-k8s.io CRDs 预应用 + helm --skip-crds + GatewayClass 兜底；preload-gateway-images.sh：SWR 拉取 + ctr retag 节点预载 EG v1.6.1 三镜像；wire-gateway-elb.sh：数据面 Service 绑 elb.id），`ensure_platform_gateway` 安装分支改调脚本并新增资产上传；`create_certs` 前置幂等建 ns（全新集群首暴露）；config 增 `gateway_elb_id_file`、`gateway_helm_chart` 改指节点上传路径；charts/镜像依赖实证校准（EG v1.6.1 envoy 数据面默认 distroless-v1.36.3、自有 CRDs 并入 x-k8s.io 实验通道命名、certgen 复用主镜像） | 用户拍板（非核心部署软件沉淀 scripts 按需安装）+ 全新集群真跑暴露四处首跑缺陷（CRD 准入拦截/GatewayClass 缺失/controllerName 词形/CCE 裸 LoadBalancer 不自动建 ELB） |
| 2026-12-03 | harbor/postgresql 安装沉淀为 `scripts/` 脚本真源（install-harbor.sh：helm upgrade --install + pods 收敛 + 网关 apply + envoy svc label 发现 + Gateway Programmed；install-postgresql.sh：apply + rollout 收敛 + 超时诊断），`deploy_harbor` 步骤 4-6 与 `deploy_postgresql` apply/轮询改调脚本（`_upload_script` 统一上传，缺本地资产硬失败）；manifest/values/chart 等可变输入仍由用例渲染上传 | 用户拍板（非核心部署软件沉淀 scripts 按需安装，同 gateway 模式） |
| 2026-12-03 | cert-build 证书生成沉淀 `scripts/cert-build/`（self-signed-ca-cert.sh：CERTPATH 环境变量可覆盖产物目录，其余原样同源；cert-create.sh：CERT_OUTPUT_DIR 参数化 + 四组件编排）；新增 `ensure_certs`——证书前置从「缺失即 SKIP 指路手工备货」改为缺失自动全量重签（拍板废弃「生产部署流程不生成私钥」约定），补签失败仍 SKIP 不假绿；required 清单纳入 harbor.crt/key 与 ca.key；证书产物双源收敛：harbor `ca_cert_dir` 与前置检查统一为 `/root/sdp/certs`，`domainname` 由入口 URL host 去 www. 前缀推导；PG 收敛窗口取 max(资源窗口, 300s)（首启实测超默认窗口）；harbor 数据面 envoy 引用固定 v1.36.3（gateway 预载 DS 全节点缓存命中，消 quay 401） | 用户拍板（脚本同步沉淀 + 自动生成 + 统一 /root/sdp/certs）；run9-11 真跑排障（OCI index load 输出多引用、EG 数据面 svc 落控制器 ns、ca.key 缺失触发 CA 重建导致新旧 CA 混合 → BackendTLSPolicy CERTIFICATE_VERIFY_FAILED 503） |
| 2026-12-02 | 全文重梳：接口定义按当前执行链重写（初版骨架 + 补丁堆叠 → 完整函数面 + 分步协作总结）；功能/状态视图补清理/证书/harbor/备货/PG/续跑阶段；断言验证状态回填实测结果；概念空间补 combo/bootstrap 仓库/续跑日志 | 用户反馈文档堆叠补丁过多不可读，按 software-story-design 迭代原则以最新实现为基线重构 |
| 2026-12-03 | A-images 断言退役（`check_job_images` 删除 + evidence `job_images_missing` 键移除）：Job 镜像统一为 runner 自身镜像（工具内置，chart 模板 default 取 image.imageAddr），runner 镜像在位由 A5 等值断言覆盖，独立四镜像核验失去对象；对应备货入口 `sdp-node-ops.sh --only job-images` 同步退役 | 用户拍板 Job 镜像收敛到 runner 镜像（第一性：Job 镜像的必要性只有"shell+工具二进制"，四镜像收敛到一个载体） |
| 2026-12-02 | 集成 prod-deplyment 覆盖缺口三项：A-sc StorageClass 预检（变更动作前早失败）、A-images harbor 组合 job 四镜像在位核验（缺失带清单 SKIP）、A-gateway 平台入口网关探针（HTTPRoute 在位 + 入口域名判活）；runner 独立任务 ns 拉取凭据裁定不集成（目标 ns 运行期由 TaskRun 指定，默认投平台 ns 已被 ensure_pull_secret 覆盖） | 用户选定集成范围；缺口分析对照 deploy-without-harbor.sh 阶段清单 |
| 2026-12-02 | prod-deployment 退役：新增 `ensure_platform_gateway` 平台入口网关部署动作（控制器探测/config 开关 helm 安装/Gateway 幂等 apply/envoy 资源收敛/节点 hosts 固化，config 增 gateway_class/gateway_install/gateway_helm_chart/gateway_helm_version 四键）；退役脚本职责迁至 hub 仓 `scripts/sdp-node-ops.sh`（节点运维）与 `scripts/release.sh`（聚合打包），部署链真源收敛到本用例 | 用户拍板三落点（CI→hub scripts / 用例集成 / 单脚本合并）；云环境回收中，网关部署侧断言待重建后真跑 |
| 2026-12-09 | 平台告警规则下发集成（按集群形态分两函数）：`detect_prometheus_operator` 探测 CRD → a) 已有 operator（CCE 监控插件）走 `wire_sdp_alerts_helm_sets` 只下发规则（`alerting.rules.enabled` + `alerting.rules.labels` 通道，标签值经 config `alerting_rule_labels` 注入，CCE 实测要求 role=operator-prometheus）；b) 集群无 prometheus 走 `ensure_cluster_monitoring_stack` 在 components 前自装 kube-prometheus-stack 全栈（monitoring_setup 阶段，复刻 k8s-install install_prometheus 约定，release=kube-prometheus-stack 标签派生），config 增 `alerting_rules_enabled`/`alerting_rule_labels`/`monitoring_stack_chart_version` 三键。增量部署真跑验证路径 a（evidence.monitoring=None、无 monitoring_setup 阶段）；路径 b【未运行验证】待裸集群 | 用户裁定（分两分支保留无 prometheus 自装场景）；CCE 插件全栈模式开放后 5 条 sdp 规则实测全部 health=ok（prometheus-server 加载 sdp-workflow-sdp-alerts rulefile） |
| 2026-12-09 | 告警投递目标接线：config 增 `alerting_delivery_webhook_url` 键（空=只测告警收发层），非空时部署主流程 `wire_sdp_alert_delivery` apply AlertmanagerConfig CR（severity 单通道全路由，environment 级配置不进 chart）；自装 kps 安装 sets 补 alertmanagerConfigSelector/namespaceSelector 全捡；evidence 增 `alert_delivery` 段。该 URL 分支【未运行验证】（当前 config 留空，待用户填真实 webhook 目标后随部署验证） | 用户裁定：测试环境地址落 sdp-pytest config.yaml，生产环境从 console 前端配置落 hub 数据库（链路设计见 docs 仓 shared/alerting-rules-design.md §2.4）；三组件同车发版延后统一发布 |
| 2026-12-09 | 投递目标语义收敛：hub 通知中枢落地（第二档）——`alerting_delivery_webhook_url` 可填 hub 公网投递端点 `POST /api/v1/alerts/webhook`（免 JWT + 可选共享 token）形成平台内闭环，站内铃铛 + 订阅外发承接；本用例代码零改动，仅语义注记 | 用户拍板第二档（hub 中枢，N+M 模式）；URL 分支【未运行验证】状态不变 |
| 2026-12-10 | `ensure_bundle_images` 支持嵌套 repo 路径（`images/sdp/<name>-<tag>.tar` → repo `sdp/name`）：hub build.sh 新增 agentops 运行时镜像随包备货（exec busybox 必备 fail-closed + k8s.io ns 缓存兜底；自升级 kubectl 尽力备货），此前 agentops 默认镜像不在任何备货链，exec op ImagePullBackOff（claim 轨 E2E 实测） | agentops 执行体镜像与 keycloak 同属「不在本组件 Dockerfile 构建链上的运行时依赖」，须进包内备货闭环；文件名=目标引用 repo/tag 同源消双源漂移 |
| 2026-12-10 | 部署链真源自持化（env 仓退役裁定）：内嵌 PG manifest / harbor values / harbor-gateway / harbor-ca-trust DaemonSet 四组模板真源声明由「env 仓」改「本用例内嵌」（原 env 仓脚本语义已由本用例承接）；`ensure_certs` 脚本真源指向 hub 仓 `scripts/cert-build/`（随版本包发布）；PG 兜底 tar 改节点本地执行现场表述（tar 是 ensure_registry_image 的离线备货源：registry-local 全量部署已将 postgres:16-alpine 备进 Harbor、pull 探针命中，无外部凭证依赖——先前「SWR 凭据 401 需恢复后迁移」为误判） | 用户裁定 env 仓完全移除不影响；代码层 env 引用清零（grep 复核），注释/文档层仅存历史溯源表述 |
| 2026-12-24 | 部署链三缺口修复（云上真实部署暴露）：a) `reset_artifact_store_identity` 全新外置库无 `platform_settings` 表时误判失败 → 先 `to_regclass` 探测表存在性，表缺失视为已复位（pytest#31）；b) 部署计划只设 `execJob.taskImagePullSecrets`（任务 Job 凭据），漏 `execJob.imagePullSecrets`（exec Job 自身拉 executor 镜像的凭据）→ 补齐，exec Pod 不再 ImagePullBackOff（pytest#32）；c) 部署流程不备货 runner exec 镜像（`EXEC_IMAGE` 指向仓库不存在的 tag）→ 备货阶段新增 runner 包 stock，且组件自身 tar 无条件 push（pull 探针命中节点本地缓存会误判 registry 已有，pytest#33/#34）。连带 hub#98：chart 模板对字符串形态 `execJob.imagePullSecrets` 渲染成裸字符串致 `applyContract` 反序列化失败 → 改显式 `- name:` 渲染 | 云上部署 + Release run 端到端验证：exec/任务 Job Pod spec 均含 `sdp-registry-auth`，default SA 保持为空（用户指令），run Succeeded |
