# ssh 部署用例（test_deploy_sdp）设计文档

## 1. 设计目的

本仓（`main@77c2913`）ssh 层现有用例只验证远端静态状态，没有用例证明「大版本软件包从跳板机工作目录取出 → 镜像推送 → helm 提交 → 集群真实 Ready」这条发布链可用。缺少该用例时，生产发布只能依赖 env 仓 `prod-deplyment/run.sh` 的执行结果自证，用例侧无法独立回答「包是否能部署、部署后环境是否正确」。

设计目标：新增 ssh 层用例 `TestCase/ssh/test_deploy_sdp.py`，在配置完整的环境上真实执行一次部署，用 helm release 与 Pod Ready 证明部署结果；命令链执行与状态验证分离，失败可归因到具体远端命令。

目标类型：**新功能**（用例层新增部署验证），复用已有 `SSHExecutor` / `WaitHelper` / conftest fixtures 与三层边界约定（`docs/conventions/CASE-DESIGN.md`）。

起点状态：

- `config.yaml` 的 `version_registry` 段登记三组件包路径（远端 glob），顶层键即目标版本身份；本文档中的 `<version>` 是版本身份占位符，后续版本变化只改配置与包路径，不改本文档结构。
- `envs.<name>.ssh` 登记目标跳板机，`default.ssh` 恒为 SDP 部署节点（api 域名与 PG 直查锚定它）；`--testkit-env=<name>` 深合并只覆盖 ssh 段。
- env 仓 `run.sh` 固化部署链语义（解压 → load/tag/push → `helm upgrade --install`）并支持新旧两种包名；本用例与它无调用关系，以 Python 函数经 SSH 执行同构的原子命令（见 §2.5）。
- 本用例依赖的 `deploy` 配置段（registry / namespace / runtime / 凭据）在 config.yaml 中尚不存在，见 §5 待确认项。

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

    T->>C: 读版本身份、包路径 glob、deploy 段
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
    T->>X: WaitHelper 轮询 helm list / kubectl get pods
    K-->>T: release + Pod Ready 状态
    T->>T: 断言 A1-A6，命令结果落 evidence
```

### 2.3 状态视图

```mermaid
stateDiagram-v2
    [*] --> 配置就绪: 配置可解析 + SSH 可达 + 开关已授权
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

3. **提交与收敛分两阶段，收敛阶段用 `WaitHelper` 轮询。** run.sh 的 `helm upgrade --install` 不加 `--wait`、提交成功即返回；用例的判据是真实运行状态，必须在提交后独立轮询 `helm list` 与 `kubectl get pods`，超时取 `wait_resources_timeout`。两阶段分离同时给出清晰归因：命令链失败落在提交阶段，环境不健康落在收敛阶段。

### 2.5 层边界

| 本用例负责 | 不负责 |
| --- | --- |
| 远端包定位与结构校验、镜像推送、helm 提交、环境 Ready | UI 展示（ui/ 层）、Hub API 编排逻辑（api/ 层） |
| 部署动作的可观测证据与失败归因 | cleanup / PVC 删除 / release 回滚（不可逆，越界） |
| 破坏性开关门控与环境缺失时显式 SKIP | run.sh / deploy-without-harbor.sh 的调用与脚本内部副作用 |

用例与 `run.sh` **无调用关系**：run.sh 是 env 仓的生产部署脚本（含证书/网关/清理等前置与副作用），在跳板机本地读包目录、自行匹配包名；本用例只读取 config 中登记的包路径，经 SSH 执行自己的原子命令链。两者共享的是包结构与命令语义（`deploy-without-harbor.sh` 委托 run.sh 的事实对本用例无约束），因此 run.sh 的包名解析兼容性修复属独立的消费链闭环，不是本用例的前置条件。

## 3. 核心数据结构

只定义承载设计逻辑的关键成员，编码阶段再补细节。

| 结构 | 关键成员 | 用途 |
| --- | --- | --- |
| `PackageCandidate` | `path`、`component`、`version`、`arch`、`build_stamp` | 包候选集元素；`build_stamp` 从完整包名解析，用于确定性选取 |
| `DeployPlan` | `component`、`package`、`image_ref`、`chart_dir`、`namespace`、`helm_sets` | 单组件部署计划；`image_ref = <registry>/<longname>:<version>` |
| `DeployEvidence` | `steps: list[SSHResult]`、`workdir: str` | 一次部署的全部原子命令结果；`workdir` 用于 `finally` 回收临时目录 |
| `ConvergeState` | `releases: dict[str, str]`、`ready: dict[str, bool]` | 收敛阶段观测快照；与期望值比对产出 A4-A6 |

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
        ready: dict
    }
    PackageCandidate --> DeployPlan: 组装
    DeployPlan --> DeployEvidence: 执行产出
    DeployEvidence --> ConvergeState: 提交后轮询
```

## 4. 接口定义

函数实现在用例文件内，按「一个函数一类职责」拆分；均使用 conftest 提供的 `ssh_executor`（随 `--testkit-env` 切换）与 `wait_timing`。

```python
# ---- 解析与定位：把配置 + 远端事实收敛为唯一包 ----

def resolve_target_version(config: CommonConfig) -> str:
    """从 version_registry 顶层键解析目标版本身份；多版本时要求用例显式指定。"""


def resolve_arch(executor: SSHExecutor) -> str:
    """get_architecture() 的 x86_64/aarch64 映射为 amd/arm；未知架构报错。"""


def list_package_candidates(executor: SSHExecutor, glob_pattern: str) -> list[PackageCandidate]:
    """列远端目录并按 fnmatch 过滤；解析包名得到制品身份，按 build_stamp 降序返回。"""


def verify_package(executor: SSHExecutor, pkg: PackageCandidate, longname: str, version: str) -> SSHResult:
    """远端 tar -tzf 校验包内 charts/<longname>/ 与 images/<longname>-<version>.tar。"""


# ---- 部署提交：把 DeployPlan 变成可归因的原子命令序列 ----

def build_deploy_plan(pkg: PackageCandidate, deploy_cfg: DeployConfig, namespace: str) -> DeployPlan:
    """拼装镜像引用、chart 路径与 helm --set 参数；registry/namespace 来自 deploy 段。"""


def commit_deployment(executor: SSHExecutor, plan: DeployPlan) -> DeployEvidence:
    """mktemp → tar -zxf → load/tag/push → helm template 预检 → helm upgrade --install；
    任一步非 0 立即中止并在 evidence 保留全部已执行命令，finally 回收临时目录。"""


# ---- 运行收敛：把集群现状变成可断言快照 ----

def wait_converged(
    executor: SSHExecutor, namespace: str, components: list[str], timing: WaitTiming
) -> ConvergeState:
    """用 WaitHelper.until 轮询 helm list 与 kubectl get pods，超时返回最后一次快照。"""
```

**协作总结**：`resolve_target_version` + `resolve_arch` 确定版本/架构 → `list_package_candidates` 取唯一包 → `verify_package` 校验结构 → `build_deploy_plan` 组装计划 → `commit_deployment` 提交并返回 evidence → `wait_converged` 观测快照 → 断言 A1-A6。

**内部约定**：远端临时目录用 `mktemp -d` 创建、命令链以绝对路径引用其内文件；`SSHResult.exit_code` 是提交阶段的唯一成功判据，`helm template` 预检失败视为确定性错误立即中止（与 run.sh 一致）。证据经 `evidence_writer` 落 evidence，字段为 command/stdout/stderr/exit_code/duration。

## 5. 一致性校验

| 维度 | 检查项 | 结论 |
| --- | --- | --- |
| 概念一致性 | 版本身份（`<version>`，取配置顶层键）与制品身份（完整文件名）全文分离；`amd`/`arm` 与包名 `amd64`/`arm64` 的映射只在 `resolve_arch` 与 `PackageCandidate` 出现 | 闭环 |
| 状态完备性 | 状态机每个驻留态有后继；SKIP 分支覆盖配置/SSH/候选集为空；提交失败与收敛超时均 FAIL 不假绿 | 闭环 |
| 接口完备性 | 设计逻辑中的定位、校验、提交、轮询各操作均有对应函数；`SSHExecutor` / `WaitHelper` 为已有能力，无新增共享库接口 | 闭环 |
| 层次一致性 | 用例只做部署与状态验证；registry 认证、kubeconfig 准备属环境前置；cleanup/回滚不在本层 | 闭环（前置项待确认） |
| 安全性 | 密码仅经 `.env` 注入 `${VAR:-}` 引用，不落代码/文档；deploy 段凭据需确认是否允许用例执行 registry login | **待人工确认**（deploy 段未定义） |
| 可靠性 | 失败立即中止 + `finally` 回收临时目录；`helm upgrade --install` 幂等；包候选多值按时间戳确定性选取；未做 release 回滚（不可逆、越界） | 闭环 |
| 可测试性 | 每步 `SSHResult` 落 evidence；提交/收敛分阶段可独立定位失败；真 gate 需可部署的跳板机环境 | **待人工确认**（本机 SSH target 为空） |
| 可调试性 | evidence 保留 command/stdout/stderr/exit_code/duration，失败归因到具体命令 | 闭环 |

**断言与期望值来源**（承接三层边界与三段判据：动作成功 + 环境真实变化；ssh 层不要求 `uiReflected`）：

| # | 断言 | 期望值 | 来源 |
| --- | --- | --- | --- |
| A1 | 三组件包候选集非空，选中路径匹配 glob | hub/console/runner 各 1 条非空路径 | 配置 `version_registry` + 远端事实 |
| A2 | 每包含 `charts/<longname>/` 与 `images/<longname>-<version>.tar` | `tar -tzf` exit 0 且列表含两条 | env 仓 run.sh 包结构约定 |
| A3 | 每条部署命令链 exit 0 | `SSHResult.exit_code == 0` | 设计文档（原子命令语义） |
| A4 | 三个 helm release 存在 | `helm list -n <ns>` 含 hub/runner/console | 配置 namespace |
| A5 | release 镜像 tag = 版本身份 | `image.imageAddr` 末尾 `:${version}` | docs 仓 VERSIONING.md（镜像 tag 规范） |
| A6 | 三组件 Pods Ready | 全 Running/Ready，轮询不超 `wait_resources_timeout` | 配置项 |

当前所有「实际行为」型期望值（A1-A6 的远端观测）均【未运行验证】：本机 config.yaml 非法且 SSH target 未填，实现阶段须先完成前置修复再跑真 gate，不得把静态推演记为 PASS。

**实现前待确认**：

1. `deploy` 配置段字段与 registry 地址：`registry`（必填）、`namespace`（默认取 `api.namespace`）、`runtime`（探测或配置）、`registry_user/password`（`${VAR:-}` 引用）；是否允许用例执行 registry login。
2. 包版本来源：默认从 `version_registry` 唯一顶层键推导，配置多版本时由用例显式指定。
3. 真实 gate 环境：`envs.<name>.ssh` 填哪台跳板机、何时具备可部署条件（三包就位 + helm/kubectl 可用）。

## 6. 变更历史

| 日期 | 变更内容 | 原因 |
| --- | --- | --- |
| 2026-11-30 | 首版：三段式设计（前置条件 / 操作 / 断言），登记四项用户裁定与 G1-G7 缺口 | 用户要求先生成设计文档 |
| 2026-11-30 | 按 software-story-design 重构：补概念空间、功能/状态视图、三项核心取舍、核心数据结构、接口定义与一致性校验；断言 A1-A6 与待确认项收口至 §5；保留全部既有裁决 | 用户要求梳理逻辑重新生成 |
| 2026-11-30 | 文档通用化：版本身份/制品身份改为 `<version>` 占位表达，后继版本变化不改文档；新增用例与 run.sh 无调用关系的边界说明；config.yaml 包路径与 run.sh 包名解析按 VERSIONING.md 规范落实 | 用户要求通用版本 + 修复配置与脚本 |
