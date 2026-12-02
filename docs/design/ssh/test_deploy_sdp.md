# ssh 部署用例（test_deploy_sdp）设计文档

## 1. 设计目的

本仓 ssh 层现有用例只验证远端静态状态，没有用例证明「大版本软件包从跳板机工作目录取出 → 镜像推送 → helm 提交 → 集群真实 Ready」这条发布链可用。缺少该用例时，生产发布只能依赖 env 仓 `prod-deplyment/run.sh` 的执行结果自证，用例侧无法独立回答「包是否能部署、部署后环境是否正确」。

设计目标：新增 ssh 层用例 `TestCase/ssh/test_deploy_sdp.py`，在配置完整的环境上真实执行一次部署，用 helm release 与 Pod Ready 证明部署结果；命令链执行与状态验证分离，失败可归因到具体远端命令。

目标类型：**新功能**（用例层新增部署验证），复用已有 `SSHExecutor` / `WaitHelper` / conftest fixtures 与三层边界约定（`docs/conventions/CASE-DESIGN.md`）。

起点状态：

- `config.yaml` 的 `version_registry` 段登记三组件包路径（远端 glob），顶层键即目标版本身份；本文档中的 `<version>` 是版本身份占位符，后续版本变化只改配置与包路径，不改本文档结构。
- `envs.<name>.ssh` 登记目标跳板机，`default.ssh` 恒为 SDP 部署节点（api 域名与 PG 直查锚定它）；`--testkit-env=<name>` 深合并只覆盖 ssh 段。
- env 仓 `run.sh` 固化部署链语义（解压 → load/tag/push → `helm upgrade --install`）并支持新旧两种包名；本用例与它无调用关系，以 Python 函数经 SSH 执行同构的原子命令（见 §2.5）。
- registry 取 `common_config.registry_addr` + `common_config.registry_project`，namespace 取 `api_config.namespace`，容器运行时取 `node_runtime`；用例不执行 registry login，凭据由跳板机环境提供。

## 2. 设计逻辑

### 2.1 概念空间

| 概念 | 定义 | 与已有概念的关系 |
| --- | --- | --- |
| 版本身份 | `<version>`（形如 `YY.MM.PATCH`），标识一次大版本发布；三组件同车同号 | 来自 docs 仓 `shared/VERSIONING.md`，与制品身份分离；实际值取 `version_registry` 顶层键 |
| 制品身份 | 完整包名 `{组件}_{<version>}_{amd64|arm64}_{北京时间秒级时间戳}.tar.gz`，标识一次具体构建 | 同一版本身份可对应多个制品身份（同版本多次构建） |
| 包候选集 | 跳板机工作目录中匹配 `version_registry` glob 的远端路径集合 | 由制品身份构成；glob 按版本+架构收敛，仍可能多候选 |
| 原子命令 | 经 `SSHExecutor.execute()` 单条下发、产出 `SSHResult` 的远端命令 | 复用已有执行通道；单条命令是失败归因与 evidence 的最小单位 |
| 部署提交 | 包解压 → 镜像 load/tag/push → `helm upgrade --install` 的命令链 | 对应 run.sh 阶段 1-3 的最小子集，不含网关/cert/清理 |
| 运行收敛 | 提交后 helm release 存在、镜像 tag 正确、Pod Ready 的可观测状态 | 与「部署提交」分离：提交 exit 0 不等于环境可用 |

### 2.2 功能视图

```mermaid
sequenceDiagram
    participant T as test_deploy_sdp
    participant C as config.yaml
    participant X as SSHExecutor（跳板机）
    participant R as Registry
    participant K as K8s namespace

    T->>C: 读版本身份、包路径 glob、registry / namespace
    T->>X: get_architecture() → amd / arm
    T->>X: 列举包候选集（远端 ls + fnmatch）
    X-->>T: 候选路径（按包名时间戳取最新）
    T->>X: tar -tzf 校验 chart 与 image tar
    loop 每个组件
        T->>X: mktemp + tar -zxf
        T->>X: runtime load → tag → push
        X->>R: 推送 <registry>/<longname>:<version>
        T->>X: helm template 预检 → helm upgrade --install
        X->>K: 提交 release（image.imageAddr=镜像引用）
    end
    T->>X: WaitHelper 轮询 helm list / get values / kubectl get pods
    K-->>T: release + 镜像引用 + Pod Ready 状态
    T->>T: 断言 A1-A6，命令结果落 evidence
```

### 2.3 状态视图

```mermaid
stateDiagram-v2
    [*] --> 前置检查: 配置可解析 + SSH 可达 + 开关已授权
    前置检查 --> 配置就绪: registry 登录 + helm/kubectl + runtime + 三包就位
    前置检查 --> SKIP: 任一前置项缺失
    配置就绪 --> 包已定位: 候选集非空且包结构校验通过
    包已定位 --> 部署已提交: 三组件命令链 exit 0
    部署已提交 --> 运行已收敛: release/tag/Pod 全部满足
    部署已提交 --> 提交失败: 任一命令非 0（含 helm template 预检）
    运行已收敛 --> [*]: PASS
    提交失败 --> [*]: FAIL，归因到 SSHResult
    配置就绪 --> SKIP: SSH 未配置/不可达/未加 --allow-mutate
    包已定位 --> SKIP: 候选集为空（不假绿）
```

### 2.4 核心取舍

1. **包选择采用「候选集 + 时间戳取最新」，不依赖 `find_package()` 的第一个匹配。** `SSHExecutor.find_package()` 返回 `sftp.listdir()` 顺序下的首个匹配，顺序不确定；而 `version_registry` 的 glob 按版本+架构收敛，同一版本多次构建会产生多个候选。用例按包名中的北京时间秒级时间戳降序选最新，并把实际选中路径写入 evidence——保证「同一版本多次构建」场景下的选择可解释、可复现。

2. **部署语义复刻 run.sh 阶段 1-3，但职责归用例层。** run.sh 承担发布执行（含 cert、网关、可选清理等前置与副作用），用例层承担验证；调脚本会引入与验证目标无关的前置条件，且脚本「不等待、不验证安装结果」与用例目标冲突。因此用 Python 函数在跳板机执行同构的原子命令（相同的 `load/tag/push` 顺序与 `helm --set image.imageAddr/namespace`），只保留 `helm template` 确定性预检，不执行 cleanup、不删 PVC、不改 Hub DB。

3. **提交与收敛分两阶段，收敛阶段用 `WaitHelper` 轮询。** run.sh 的 `helm upgrade --install` 不加 `--wait`、提交成功即返回；用例的判据是真实运行状态，必须在提交后独立轮询 `helm list`、`helm get values` 与 `kubectl get pods`。收敛总超时取 `ssh.wait_resources_timeout`，命令执行超时取 `ssh.wait_command_timeout`，轮询间隔取 `wait_timing.interval`。两阶段分离同时给出清晰归因：命令链失败落在提交阶段，环境不健康落在收敛阶段。

### 2.5 层边界

| 本用例负责 | 不负责 |
| --- | --- |
| 远端包定位与结构校验、镜像推送、helm 提交、环境 Ready | UI 展示（ui/ 层）、Hub API 编排逻辑（api/ 层） |
| 部署动作的可观测证据与失败归因 | cleanup / PVC 删除 / release 回滚（不可逆，越界） |
| 破坏性开关门控与环境缺失时显式 SKIP | run.sh / deploy-without-harbor.sh 的调用与脚本内部副作用 |
| 镜像 load/tag/push | registry login（凭据由跳板机环境提供） |

用例与 `run.sh` **无调用关系**：run.sh 是 env 仓的生产部署脚本（含证书/网关/清理等前置与副作用），在跳板机本地读包目录、自行匹配包名；本用例只读取 config 中登记的包路径，经 SSH 执行自己的原子命令链。两者共享的是包结构与命令语义（`deploy-without-harbor.sh` 委托 run.sh 的事实对本用例无约束），因此 run.sh 的包名解析兼容性修复属独立的消费链闭环，不是本用例的前置条件。

## 3. 核心数据结构

只定义承载设计逻辑的关键成员，编码阶段再补细节。

| 结构 | 关键成员 | 用途 |
| --- | --- | --- |
| `PackageCandidate` | `path`、`component`、`version`、`arch`、`build_stamp` | 包候选集元素；`build_stamp` 从完整包名解析，用于确定性选取 |
| `DeployPlan` | `component`、`package`、`image_ref`、`chart_dir`、`namespace`、`helm_sets` | 单组件部署计划；`image_ref = <registry>/<longname>:<version>` |
| `DeployEvidence` | `steps: list[SSHResult]`、`workdir: str` | 一次部署的全部原子命令结果；`workdir` 用于 `finally` 回收临时目录 |
| `ConvergeState` | `releases: dict[str, str]`、`image_refs: dict[str, str]`、`ready: dict[str, bool]` | 收敛阶段观测快照；与期望值比对产出 A4-A6 |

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
        helm_sets: list[str]
    }
    class DeployEvidence {
        steps: list[SSHResult]
        workdir: str
    }
    class ConvergeState {
        releases: dict
        image_refs: dict
        ready: dict
    }
    PackageCandidate --> DeployPlan: 组装
    DeployPlan --> DeployEvidence: 执行产出
    DeployEvidence --> ConvergeState: 提交后轮询
```

## 4. 接口定义

函数实现在用例文件内，按「一个函数一类职责」拆分；均使用 conftest 提供的 `ssh_executor`（随 `--testkit-env` 切换）与 `wait_timing`。

```python
# ---- 前置检查：只读探测，任一缺失即 SKIP ----

def check_prerequisites(
    executor: SSHExecutor,
    registry: VersionRegistry,
    registry_addr: str,
    registry_project: str,
    timeout: float,
) -> tuple[str, str, str, dict[str, PackageCandidate]]:
    """校验 registry 登录、helm/kubectl、容器运行时、三包就位；返回 (version, arch, runtime, packages)。
    登录态读 ${DOCKER_CONFIG:-$HOME/.docker}/config.json 的 auths/credHelpers/credsStore（credential helper 场景不验秘钥，push 自证）。"""


# ---- 解析与定位：把配置 + 远端事实收敛为唯一包 ----

def resolve_target_version(registry: VersionRegistry, requested: str = "") -> str:
    """从 version_registry 顶层键解析目标版本身份；多版本时要求显式指定。"""


def resolve_arch(executor: SSHExecutor) -> str:
    """get_architecture() 的 x86_64/aarch64 映射为 amd/arm；未知架构报错。"""


def list_package_candidates(executor: SSHExecutor, glob_pattern: str) -> list[PackageCandidate]:
    """列远端目录并按 fnmatch 过滤；解析包名得到制品身份，按 build_stamp 降序返回。"""


def verify_package(
    executor: SSHExecutor, pkg: PackageCandidate, longname: str, version: str
) -> SSHResult:
    """远端 tar -tzf 校验包内 charts/<longname>/ 与 images/<longname>-<version>.tar。"""


# ---- 部署提交：把 DeployPlan 变成可归因的原子命令序列 ----

def build_deploy_plan(
    pkg: PackageCandidate,
    registry_addr: str,
    registry_project: str,
    namespace: str,
) -> DeployPlan:
    """拼装镜像引用、chart 路径与 helm --set 参数；registry 取 common 段，namespace 取 api 段。"""


def commit_deployment(
    executor: SSHExecutor, plan: DeployPlan, runtime: str, timeout: float
) -> DeployEvidence:
    """mktemp → tar -zxf → load/tag/push → helm template 预检 → helm upgrade --install；
    任一步非 0 立即中止并在 evidence 保留全部已执行命令，finally 回收临时目录。
    timeout 取 ssh.wait_command_timeout。"""


# ---- 安装前清理：清掉旧部署面，保证全新安装 ----

def clean_sdp(
    executor: SSHExecutor,
    namespace: str,
    timeout: float,
    interval: float,
    poll_timeout: float,
) -> CleanEvidence:
    """卸载 console/runner/hub release（hub 连带 keycloak 子 chart）→ 删 5 个 TLS/CA
    secret → 删 ns 内全部 PVC（保护 postgres 数据卷，周边服务不动）。
    uninstall 不带 --wait（SSH 命令超时装不下 helm 默认 5m 等待），收敛由轮询探针证明：
    release/secret/非保护 PVC 全部消失；超时残留留在 evidence 交 A0 断言。
    namespace 不存在＝全新集群，直接返回空 evidence。
    真源：env 仓 clean-without-harbor.sh 的 T2R+T2U。"""


# ---- 证书 secret 重建：把 /root/sdp/certs 证书文件变成 chart 期望的 5 个 secret ----

def create_certs(executor: SSHExecutor, namespace: str, timeout: float) -> CertEvidence:
    """按 CERT_SECRET_PLAN（secret 名 × 类型 × key↔文件映射，真源=deploy-without-harbor.sh
    cert_phase）把证书文件幂等重建为 console-ingress-tls/console-tls/hub-tls/hub-keycloak-tls/sdp-ca。
    每条 `kubectl create secret --dry-run=client -o yaml | kubectl apply -f -`——证书文件是唯一
    真源，已存在即覆盖；前置探针 `-s` 拒绝缺失/空文件，尾部 get secret 验证创建结果。
    与 clean_sdp（删同名 5 secret）配对，闭环全新安装。"""


# ---- 运行收敛：把集群现状变成可断言快照 ----

def wait_converged(
    executor: SSHExecutor,
    namespace: str,
    components: list[str],
    timeout: float,
    interval: float,
) -> ConvergeState:
    """用 WaitHelper.until 轮询 helm list / get values 与 kubectl get pods，
    超时返回最后一次快照。timeout 取 ssh.wait_resources_timeout，interval 取 wait_timing。"""
```

**部署组合矩阵**（2×2 = `db_mode` × `registry_mode`）：`parametrize` 生成 4 个独立用例（id = combo token：`database-local_registry-remote` / `database-local_registry-local` / `database-remote_registry-remote` / `database-remote_registry-local`；维度语义 local=随平台部署的自建实例、remote=外部托管实例，ASCII 单一真源——既是 `active_combos` 配置键也是用例 id，中文对照见常量注释），每个 combo 完整执行 clean→部署→收敛（状态隔离，combo 间零依赖）；`default.common.active_combos` 控制当次真跑的 combo，未列出的 SKIP（k8s e2e focus 语义）。证据文件按 combo 命名（`deploy-sdp-<combo>.json`），多次运行互不覆盖。

**协作总结**：`combo_token`/`resolve_db_config`/`resolve_registry_targets` 解析 combo 与生效连接信息（外部 DB = 不与服务同址的任意 PG，RDS 语义）→ `check_prerequisites` 只读前置检查（registry 登录 [selfhosted harbor 组合跳过——登录发生在 deploy_harbor 内]、helm/kubectl、容器运行时、三包就位、`/root/sdp/certs` 证书就位），任一项缺失即 SKIP → `clean_sdp`（A0 断言无残留）→ `create_certs`（5 个 TLS/CA secret 幂等重建）→ `deploy_harbor`（仅 selfhosted：chart 安装 + 网关 + 节点 DNS + admin 口令取回 + 节点 login + project，A-harbor 断言）→ `ensure_pull_secret`（凭据全程留在节点：docker config.json 或 harbor-core-envvars Secret，命令串无凭据；default SA patch 与 env 真源 pg_phase 同构）→ `ensure_registry_image`（pull 探针兼存在性证明，缺失时按 stock-images.sh 语义从 quay/tar 备货）→ `deploy_postgresql`（仅 selfhosted：内嵌 PG manifest 渲染 + apply + 轮询，A-pg 断言）→ `check_database_ready`（节点一次性 pg client 容器探针，覆盖集群内/外部地址；selfhosted 在 PG 部署后、external 在部署前）→ `verify_package` → `build_deploy_plan`（external combo 追加 `postgres.*`/`keycloak.database.*` 十一键；selfhosted combo 追加 `keycloak.image.repository` 指自建仓库，追加序保证同键覆盖 `helm_extra_sets`）→ `commit_deployment` → `wait_converged` → 断言 A2-A6。

**新增函数接口**：

| 函数 | 职责 | 真源 |
| --- | --- | --- |
| `deploy_postgresql` | 集群内 PG 部署（manifest 占位符渲染 + apply + 就绪轮询） | env 仓 `prod-deplyment/postgres.yaml` |
| `deploy_harbor` | 自建 harbor 全流程（helm install + 独立网关 + 节点 DNS/login + project） | env 仓 `deploy-local.sh` harbor 段 + `harbor/values.yaml` + `harbor/harbor-gateway.yaml` |
| `ensure_pull_secret` | registry 拉取凭据收敛（docker-registry secret + default SA patch） | env 真源 pg_phase 的 SA patch 语义 |
| `stock_registry_images` / `ensure_registry_image` | 第三方镜像备货（pull/load → tag → push） | env 仓 `prod-deplyment/stock-images.sh`（本日回流产物） |
| `check_database_ready` | DB 就绪探针（节点一次性 pg client 容器，不依赖集群内 postgres pod） | `pg_isready` 语义 |

**前置检查口径**：registry 登录态读远端 `${DOCKER_CONFIG:-$HOME/.docker}/config.json` 的 `auths`/`credHelpers`/`credsStore`；credential helper 场景不读取密钥，由 `push` 命令自身证明凭据有效性。三包就位按版本+架构 glob 列远端候选，任一组件无候选即 SKIP（不假绿、不 setup error）。

**内部约定**：远端临时目录用 `mktemp -d` 创建、命令链以绝对路径引用其内文件；`SSHResult.exit_code` 是提交阶段的唯一成功判据，`helm template` 预检失败视为确定性错误立即中止（与 run.sh 一致）。证据经 `evidence_writer` 落 evidence，字段为 command/stdout/stderr/exit_code/duration。

## 5. 一致性校验

| 维度 | 检查项 | 结论 |
| --- | --- | --- |
| 概念一致性 | 版本身份（`<version>`，取配置顶层键）与制品身份（完整文件名）全文分离；`amd`/`arm` 与包名 `amd64`/`arm64` 的映射只在 `resolve_arch` 与 `PackageCandidate` 出现 | 闭环 |
| 状态完备性 | 状态机每个驻留态有后继；SKIP 分支覆盖配置/SSH/候选集为空；提交失败与收敛超时均 FAIL 不假绿 | 闭环 |
| 接口完备性 | 设计逻辑中的定位、校验、提交、轮询各操作均有对应函数；`SSHExecutor` / `WaitHelper` 为已有能力，无新增共享库接口 | 闭环 |
| 层次一致性 | 用例承担部署组合编排（含集群内 PG/自建 harbor 的部署函数）与状态验证；combo 选择属运行期语义（`active_combos`），网关/DNS/ELB 等共享基础设施属环境前置；release 回滚不在本层 | 闭环 |
| 安全性 | 凭据全程留在节点（pull secret 远端脚本读 docker config.json 或 harbor Secret，命令串无凭据、无回显）；harbor admin 口令由 chart 随机生成、只在远端 shell 变量内流转；外部 DB 密码经 `helm --set` 注入（与 env 部署真源 `postgres.pwd` 同型，落 release Secret） | 闭环 |
| 可靠性 | 失败立即中止 + `finally` 回收临时目录；`helm upgrade --install` 幂等；包候选多值按时间戳确定性选取；未做 release 回滚（不可逆、越界） | 闭环 |
| 可测试性 | 每步 `SSHResult` 落 evidence；提交/收敛分阶段可独立定位失败；真 gate 需可部署的跳板机环境 | 环境待补 |
| 可调试性 | evidence 保留 command/stdout/stderr/exit_code/duration，失败归因到具体命令 | 闭环 |

**断言与期望值来源**（承接三层边界与三段判据：动作成功 + 环境真实变化；ssh 层不要求 `uiReflected`）：

| # | 断言 | 期望值 | 来源 | 验证状态 |
| --- | --- | --- | --- | --- |
| A0 | `clean_before_install=true` 时清理收敛：release/secret/非保护 PVC 全部消失 | 探针快照三组 leftover 均为空；postgres 数据卷（`postgres-data`、`data-postgres-*`）在 protected 清单 | env 仓 clean-without-harbor.sh（T2R+T2U 真源）+ postgres.yaml（周边服务保护名单） | 【未运行验证】 |
| A1 | 三组件包候选集非空，选中路径匹配 glob | hub/console/runner 各 1 条非空路径 | 配置 `version_registry` + 远端事实 | 【未运行验证】 |
| A2 | 每包含 `charts/<longname>/` 与 `images/<longname>-<version>.tar` | `tar -tzf` exit 0 且列表含两条 | env 仓 run.sh 包结构约定 | 【未运行验证】 |
| A3 | 每条部署命令链 exit 0 | `SSHResult.exit_code == 0` | 设计文档（原子命令语义） | 【未运行验证】 |
| A4 | 三个 helm release 存在 | `helm list -n <ns>` 含 hub/runner/console | 配置 namespace | 【未运行验证】 |
| A5 | release 镜像 tag = 版本身份 | `image.imageAddr` 末尾 `:${version}` | docs 仓 VERSIONING.md（镜像 tag 规范） | 【未运行验证】 |
| A6 | 三组件 Pods Ready | 全 Running/Ready，轮询不超 `ssh.wait_resources_timeout` | 配置项 | 【未运行验证】 |
| A-pg | 集群内 PG 就绪（仅 `db_mode=local`） | `deploy/postgres` 全 replica Ready | env 仓 postgres.yaml（manifest 真源） | 【未运行验证】 |
| A-harbor | 自建 harbor 就绪（仅 `registry_mode=local`） | harbor pods 全 Ready + 节点 login 成功 + project API 可达 | env 仓 deploy-local.sh harbor 段（600s 就绪预算） | 【未运行验证】 |

当前验证状态：`registry-remote` 侧两组合（database-local/database-remote）真跑 PASSED（A0-A6 + A-pg 实测通过）；A-harbor 与两个 `registry-local` 组合待 harbor 前置（chart tgz/证书/bootstrap 备货）就绪后补跑，其余标注按实际执行面回填。

**实现裁定与后补环境事实**：

1. 不建 `deploy` 配置段：registry 取 `common_config.registry_addr` + `common_config.registry_project`，namespace 取 `api_config.namespace`，容器运行时用 `node_runtime` 探测。
2. 用例不执行 registry login，凭据由跳板机环境提供。
3. `version_registry` 多版本时由用例显式指定版本；单版本时取唯一顶层键。
4. 环境后补：`registry_addr`/`registry_project` 填 `default.common`，跳板机填 `envs.<name>.ssh.public_host`，三包就位且 helm/kubectl 可用后跑真 gate。

## 6. 变更历史

| 日期 | 变更内容 | 原因 |
| --- | --- | --- |
| 2026-11-30 | 首版：三段式设计（前置条件 / 操作 / 断言），登记四项用户裁定与 G1-G7 缺口 | 用户要求先生成设计文档 |
| 2026-11-30 | 按 software-story-design 重构：补概念空间、功能/状态视图、三项核心取舍、核心数据结构、接口定义与一致性校验；断言 A1-A6 与待确认项收口至 §5；保留全部既有裁决 | 用户要求梳理逻辑重新生成 |
| 2026-12-01 | 新增 `clean_sdp` 安装前清理函数与 `clean_before_install` 开关（release+secret+PVC 全清不保留数据；postgres/Gateway 等周边服务不动）；断言新增 A0，`wait_converged` 前插入清理阶段 | 用户需求：部署前自动清理旧环境，方便全新安装 |
| 2026-12-01 | 新增 `create_certs` 证书 secret 重建函数与 `create_cert_secrets` 开关（CERT_SECRET_PLAN 数据化文件→key 映射，幂等 apply 覆盖，证书文件为唯一真源）；协作总结插入 clean→create 链 | 用户需求：复刻手工建 secret 步骤，与 clean_sdp 闭环全新安装 |
| 2026-11-30 | 文档通用化：版本身份/制品身份改为 `<version>` 占位表达，后继版本变化不改文档；新增用例与 run.sh 无调用关系的边界说明；config.yaml 包路径与 run.sh 包名解析按 VERSIONING.md 规范落实 | 用户要求通用版本 + 修复配置与脚本 |
| 2026-12-01 | 裁定不建 `deploy` 段并消解 `DeployConfig` 悬空签名：registry/namespace/runtime 改取现有配置段与 fixture；用例不执行 registry login；收敛超时取 `ssh.wait_resources_timeout`、命令超时取 `ssh.wait_command_timeout`；断言表增验证状态列，全部标【未运行验证】；删除写死的仓库 commit 引用 | 缺口分析 §6 的 A 类真源消解与用户 R1 裁决 |
| 2026-12-01 | 新增 `check_prerequisites` 前置检查函数：registry 登录态/helm/kubectl/容器运行时/三包就位统一只读探测，缺失 SKIP；状态机增前置检查驻留态，A1 由前置检查承担；协作总结同步 | 用户要求把远端执行前提收敛为单一函数 |
| 2026-12-01 | 部署组合矩阵：parametrize 2×2（db_mode × registry_mode）生成 4 个独立用例 + `active_combos` 选择激活；新增 `deploy_postgresql` / `deploy_harbor` / `ensure_pull_secret` / `stock_registry_images` / `ensure_registry_image` / `check_selfhosted_harbor_prerequisites`；chart 开关裁决为编排层（chart 零改动，bitnami externalDatabase 同构语义）；DB 探针改节点一次性 pg client 容器（外部 DB 无集群内 postgres pod）；证据按 combo 命名；新增 A-pg/A-harbor 断言；跨领域先例（k8s e2e focus / CI matrix / bitnami enabled+external 双块结构）支撑两项裁决 | 用户需求：自建/外部 DB × 外部/自建 harbor 四组合全覆盖 |
| 2026-12-01 | parametrize id 由中文改为 combo token（删除 `COMBO_IDS` 中文展示名字典，token 即 id 单一真源，中文对照降级为常量注释）；命名约定同步（ids 一律 ASCII token） | 用户不接受中文 id（`-k` 过滤/终端/报告兼容性） |
| 2026-12-01 | combo token 词形改为 `<database-local\|database-remote>_<registry-local\|registry-remote>`（local=自建实例、remote=外部实例），拼接符 `+`→`_`；config `active_combos` 默认值与示例同步 | 用户裁定 local/remote 直观，原 selfhosted/external/pg/harbor 词形不直观 |
| 2026-12-01 | `db_mode` 值域对齐 token 词形：`selfhosted/external`→`local/remote`（3 处逻辑判断 + DB_TOKENS/COMBO_ORDER 查表键 + 模型默认值 + config.yaml + skip 消息/docstring/注释全量同步；`registry_mode` 值域未动待裁决）；`db_external.dbname` 按用户口述落 `cmdb`（本仓代码无此库，全仓 grep 零命中，真源=外部库本身，真跑 DB 探针验证） | 用户裁定 db_mode 值域对齐 local/remote；外部库信息提供 |
| 2026-12-01 | `registry_mode` 值域对称对齐：`selfhosted/external`→`local/remote`（6 处逻辑判断 + REGISTRY_TOKENS 键 + 模型默认值 + config.yaml + docstring/注释；`check_selfhosted_harbor_prerequisites` 为函数名不含值域语义，保留） | 用户确认对称对齐 |
| 2026-12-01 | harbor SKIP-guard 三层化：文件前置（chart tgz + harbor.crt/key）→ 已就绪复用探针（`deploy_harbor` `already_ready` 早退，DNS/login/project 幂等收尾保留）→ 未就绪时安装前镜像枚举核验（缺镜像带清单 SKIP，不等到 ImagePullBackOff 轮询超时） | 用户要求 harbor 安装前提前核验就绪与镜像 |
| 2026-12-01 | guard 与安装收敛为同一份 values：新增 `render_harbor_values` 共享 helper（repository 覆盖 + `global.security.allowInsecureImages` + imageRegistry + pullSecrets 全量一致）；portal/trivy 补 `bitnamilegacy/*` repository 覆盖；template 失败透传 stderr 进 SKIP 消息 | bitnami 归档 chart 镜像源迁移（harbor-portal/adapter-trivy 等在 docker.io/bitnami 已死、仅 bitnamilegacy 持有）；guard 若只 --set imageRegistry 而不带同款 values，核验的是 chart 默认 ref 而非安装对象；bitnami 防篡改校验拦截 registry 替换，须以官方旁路开关显式声明 |
| 2026-12-01 | `ensure_pull_secret` heredoc 起始行接管道修复（原写法 kubectl 读 SSH stdin 永等 EOF 超时）；`check_database_ready` 节点探针两处适配：`.svc` 地址先经 kubectl 换 ClusterIP（节点宿主机不解析集群 DNS）、容器加 `--net=host`（节点缺 CNI bridge 插件） | 真跑首轮暴露的执行链缺陷 |
| 2026-12-01 | `helm_extra_sets` 增 `image.pullPolicy=Always`（测试链路同 tag 重推必须强拉；chart values 另加防回退注释） | 同 tag 重推 × IfNotPresent：kubelet 只判 tag 存在不校验 digest，节点旧缓存顶掉新镜像（真跑证据链坐实：修复前自动建库代码不生效，修复后外部库立即建出目标库） |
