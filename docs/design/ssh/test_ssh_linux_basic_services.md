# test_ssh_linux_basic_services.py 设计文档

## 设计目的

把 linux 基础服务（yum/nfs/ntp/dns）的安装固化进测试仓：安装真源 =
`scripts/linux-basic-services/`（env 仓 `linux-basic-services/install_services.py`
md5 同源拷贝 + 环境化 config.yaml），用例负责「上传 → 校验配置 → 单服务安装 →
服务行为断言」的端到端闭环。目标机为**独立测试节点**（独立于 SDP 部署节点——
安装器会改系统：yum 用例迁移 `/etc/yum.repos.d/*.repo` 到 `.bk` 不恢复、
每次运行先关 firewalld/iptables）。

**核心方案**：oracle 分层判定权独立——安装器 config 是**部署输入**（用例运行时从环境事实权威渲染上传，两个角色永不共享一份入库文件），断言期望值按权威分四层：协议真值（天然独立）→ 规格权威（`web_base_url`）→ 实测现实（节点与集群测量）→ installer fidelity（渲染输入）。dns 两参数缺省时从平台权威派生，config 零参数即可安装并测试。

## 运行前提

- config.yaml 顶层 `basic_services` 段登记目标测试机与安装器原版参数；
  连接只需一个 `node_ip`：`basic_services_executor` fixture 经 default.ssh 跳板机
  隧道（SSHExecutor direct-tcpip）直达目标机，认证凭据与跳板机共用同一套
  （凭据二态：配置密码走密码认证；免密环境由 SSH 客户端默认发现 agent / `~/.ssh/id_*`）。
- 节点安装器路径：`/root/sdp/basic-services/`（用例上传，节点自持，不经 node.remote_work）。
- yum 用例额外要求节点上存在发行版 ISO（`basic_services.iso_path`），缺失即 SKIP。

### 判定权独立性（oracle 分层，本设计的核心原则）

断言期望值必须独立于被测行为的输入。安装器 config 是**部署输入**，由用例运行时从
**环境事实唯一权威**（测试 config.yaml 顶层 `basic_services` 段，
模型 `BasicServicesConfig`）渲染上传——两个角色永不共享一份入库文件（仓内仅留
`config.yaml.example` 人用模板）。断言按权威分四层：

| 层 | 权威 | 断言 |
|---|---|---|
| 协议真值（天然独立） | 协议/系统事实 | systemd active、HTTP 200、ntpdate 应答、showmount/exportfs |
| 规格权威 | `web_base_url`（平台入口域名单一真源） | 显式登记的 `dns_domain` 必须是入口 host 的后缀（配置漂移在此 FAIL——安装器永远看不见这类错误）；**未登记时 domain 直接派生自该真源** |
| 实测现实 | 节点测量值 + 集群测量值 | 显式登记的 `dns_map_ip` 必须是集群侧平台入口真实地址（部署节点 kubectl 读 sdp-gateway status，独立于 config 输入路径）；**未登记时 map_ip 直接派生自该测量**；yum 对外地址必须是节点存活 IPv4（虚构占位值在此 FAIL） |
| installer fidelity | 渲染输入 | dnsmasq 对 domain 与完整入口 host 均应答 map_ip（通配子域语义） |

`domain`/`map_ip` 允许不配置：安装前置检查（`_precheck_effective_config`）从
平台权威**派生**可行子集——dns 安装器 `check_dns` 必填两参数，派生使 config
零参数即可安装并测试；测量不可得（gateway 无地址）→ 渲染关闭 dns 并 SKIP。
显式登记的值承担全部断言（派生值来自同一权威，断言退化恒真）。

未配置字段（空值）/服务 `enable: false` SKIP 并提示，**不发明默认占位值**
（唯一例外：dns 两参数按权威派生，见上）。
`node_ip` 为空 → 连接 fixture 在建连前 SKIP（连跳板都不建立，部署节点零接触）。

## 接口定义

```python
def _render_installer_config(cfg: BasicServicesConfig) -> str
    """从环境事实权威（config.yaml 顶层 basic_services 段）渲染安装器 config 文本。"""

def _upload_installer(executor, cfg, timeout, common_config=None, ssh_executor=None) -> BasicServicesConfig
    """前置检查派生 → 上传 install_services.py + 渲染 config 到 REMOTE_DIR；返回生效配置；本地资产缺失 raise（防假绿）。"""

def _precheck_effective_config(cfg, common_config=None, ssh_executor=None, timeout=30.0) -> BasicServicesConfig
    """dns domain/map_ip 缺失时从平台权威派生（规格权威 + 集群实测）；测量不可得 → 渲染关闭 dns。"""

def _require_redhat_node(executor, timeout) -> None
    """yum/systemd/PID1=systemd 三探测；非 RedHat 系 SKIP。"""

def _run_installer(executor, service, timeout) -> SSHResult
    """先 --validate --service <name>（60s，校验面=影响面）后 --service 真装（1800s）；validate 失败 raise 带全量输出。"""

def _node_ipv4s(executor, timeout) -> set[str]
    """节点全部存活 IPv4（实测现实 oracle；hostname -I / ip -4 -o addr）。"""

def _node_ip(executor, timeout) -> str
    """主用对外 IPv4（ip route get 1.1.1.1 src；失败退 127.0.0.1）。"""

def _assert_service_active(executor, unit, timeout) -> None
    """systemctl is-active == active，否则 raise 带 stdout/stderr。"""

fixtures: basic_services_config（顶层段加载）、basic_services_executor（node_ip 空 → 建连前 SKIP；jump=default.ssh）、common_config（web_base_url 规格权威）。
```

## 执行链与断言表

```mermaid
flowchart LR
    FIX["basic_services_executor<br>node_ip 空 → 建连前 SKIP<br>（default.ssh 跳板 direct-tcpip 隧道）"]
    RH["_require_redhat_node<br>非 RedHat 系 SKIP"]
    PC["_precheck_effective_config<br>dns domain/map_ip 从平台权威派生<br>测量不可得 → 渲染关闭 dns SKIP"]
    UP["_upload_installer<br>渲染 config 上传节点"]
    VAL["--validate --service X<br>校验面 = 影响面（60s）"]
    INST["--service X 真装<br>安装器幂等清理后重装（1800s）"]
    ORC{"断言按权威分层"}
    O1["协议真值：systemd active /<br>HTTP 200 / ntpdate / showmount"]
    O2["规格权威：domain ⊂<br>web_base_url host 后缀"]
    O3["实测现实：map_ip ∈ gateway<br>地址集 / baseurl host ∈ 节点 IPv4"]
    O4["fidelity：domain 与入口<br>host 均应答 map_ip"]
    FIX --> RH --> PC --> UP --> VAL --> INST --> ORC
    ORC --> O1 & O2 & O3 & O4
```

四个用例独立、乱序安全（安装器托管标记幂等清理后重装）：

| 用例 | 安装 | 断言（按权威分层） |
|---|---|---|
| `test_yum_server_converges` | `--service yum`（ISO 前置探测，缺失 SKIP） | 协议：httpd active、`repodata/repomd.xml` HTTP 200；实测：`Base.repo` baseurl host ∈ 节点存活 IPv4 |
| `test_nfs_server_converges` | `--service nfs` | 协议：rpcbind/nfs active、`exportfs -v` 含导出项、`showmount -e localhost` 列出；实测：data_path 为节点真实目录 |
| `test_ntp_server_converges` | `--service ntp` | 协议：ntpd active、`ntpdate -q <node_ip>` 90s 轮询硬断言（安装器自检仅告警，此处强化；stratum 10 启动初期可能短时不可用） |
| `test_dns_server_converges` | `--service dns` | 规格：domain ⊂ web_base_url host 后缀；实测：map_ip ∈ sdp-gateway status 地址集（kubectl 经部署节点，缺 gateway SKIP）；fidelity：domain 与完整入口 host 均应答 map_ip（python3 原生 UDP 查询，rcode=0，不依赖 dig） |

副作用声明（不断言为期望值）：每次安装器运行都会 `disable_firewall`
（firewalld/iptables stop + disable）——四个用例任意执行均触发，幂等。

## 状态与证据

- 安装后**保留服务运行**（拍板：linux-basic-services 定位就是搭环境服务），用例不 cleanup；
  重复执行走安装器幂等清理重装，断言仍成立。
- 证据策略：每条远端命令的完整 stdout/stderr 嵌入失败消息（pytest 捕获输出即证据）；
  单阶段用例，无需 deploy 用例的多阶段续跑 journal。
- SKIP 语义：节点未配置（fixture 层）、非 RedHat 系、yum ISO 缺失、服务在 config 中
  `enable: false`——均为环境缺失 SKIP 并给提示，不 setup error。

## 真源映射

| 用例环节 | 真源 |
|---|---|
| 安装动作/自检语义 | 本仓 `scripts/linux-basic-services/install_services.py`（env 仓 md5 同源：`da60a0a2b308e5522107ab9d7cc47cc0`） |
| 环境事实与断言期望值 | 测试 config.yaml 顶层 `basic_services` 段（`BasicServicesConfig`，唯一权威） |
| 安装器 config | 用例运行时渲染上传（仓内 `config.yaml.example` 仅供人单跑安装器参考，不被用例消费） |
| 平台入口域名 | `web_base_url`（既有单一真源，dns 规格权威断言的消费方） |

## 变更历史

| 日期 | 变更 | 依据 |
|---|---|---|
| 2026-12-04 | 初版：迁移安装器（md5 同源）+ 环境化 config + 四用例（yum/nfs/ntp/dns）+ `envs.basic-services` 登记表条目；yum 无 ISO 即 SKIP（拍板）；安装后保留服务运行（拍板）；目标机=独立测试节点（拍板，节点凭证待填） | 用户指令 + 三项拍板 |
| 2026-12-04 | oracle 独立性重构：安装器 config 从入库真源改为运行时渲染（仓内留 `config.yaml.example` 人用模板）；环境事实收口测试 config `envs.basic-services.basic_services`（`BasicServicesConfig` 模型 + conftest 注册 + fixture，default 缺段 SSH 前 SKIP）；断言按权威分四层，新增规格权威（domain ⊂ web_base_url host 后缀）与实测现实（map_ip/baseurl host ∈ 节点存活 IPv4）断言——配置漂移与虚构占位值从恒假绿变为必 FAIL | 用户指出 config 字段对测试库明显有问题，要求第一性原理 + 跨域分析找最优解 |
| 2026-12-04 | 连接与配置形态重整（用户三点拍板）：①`basic_services` 从 `envs.basic-services` 子段改为 default 顶层独立段（`--testkit-env` 不再需要）；②连接信息收敛为一个 `node_ip`——`basic_services_executor` fixture 经 default.ssh 跳板机 direct-tcpip 隧道直达目标机，凭据共用跳板机配置；③安装器 config.yaml 原版字段（yum/nfs/ntp/dns 四段含 enable）原样进测试 config，渲染链按嵌套模型直出 | 用户拍板（独立段 / 单 IP 跳板连接 / 原版字段复制） |
| 2026-12-04 | SSH 认证改为客户端语义：删除代码内私钥路径约定，凭据二态收敛——配置密码走密码认证，免密环境由 SSH 客户端默认发现（agent / `~/.ssh/id_*`）完成认证；testkit executor 按凭据在场派生 `allow_agent`/`look_for_keys` | 用户指出私钥路径不应落代码（换环境即失效；有密码或已免密即无需该字段） |
| 2026-12-04 | basic_services 配置装载修复：顶层段脱离 ConfigRegistry（后者只读 default/envs 叠加层，注册路径永远读不到顶层段，四用例以误导理由 SKIP），fixture 改同 version_registry 直读 YAML + 模型校验；真源表与接口注释同步纠正残留的 `envs.basic-services.*` 旧引用 | 真跑冒烟暴露的潜伏装载缺陷（node_ip 填值后首次触发） |
| 2026-12-04 | dns 实测现实断言改挂平台入口：map_ip 从「节点存活 IPv4」改为「集群侧 sdp-gateway status 地址集」（部署节点 kubectl 独立测量，与 config 输入路径分离；gateway 无 IPAddress SKIP）——云上语义下入口是 ELB 地址而非测试机自身地址 | 用户指出 map_ip 应为部署 SDP 的 gateway 访问地址 |
| 2026-12-04 | dns domain/map_ip 允许不配置：预检查从平台权威派生（domain=web_base_url host 规格权威，map_ip=集群实测入口地址，测量不可得渲染关闭 dns → SKIP）；显式登记值承担全部断言，config 零参数即可安装并测试 | 用户裁定两参数非必须、config 不配置 |
| 2026-12-04 | 安装器校验面与影响面对齐（env 仓 + 本仓 md5 同源双改）：`--service X` 路径只校验 X（`_validate` 增 keys 集合，main 先算执行范围再校验），全量安装仍校验整份；yum iso_path 与 dns 空参数连坐其余服务为同一根因（整份校验否决单服务执行）的两症状，用例侧预检查连带分支随之收缩为纯 dns 派生；用例 `--validate` 命令同步带 `--service`；另修 ntp 收敛窗口（undisciplined local clock 需 3~4 个 64s 轮询，90s→420s 实测收敛）、dns fidelity 探测 DNS 应答解析偏移（type/class/TTL/rdl 字段错位致 A 记录恒不进 answers）与 `_node_ip` 取 `$NF` 被 route get 尾部 `uid 0` 破坏（改显式取 src 后继字段） | 用户第一性原理追问定位根因 + 授权双仓修改（env 仓单独 commit） |
| 2026-12-04 | nfs 导出客户端面参数化：安装器 nfs 段新增 `allow_net`（空 = `*` 任意主机原版行为），exports 行改 `<allow_net|*>(rw,no_root_squash,sync,no_subtree_check)`；env 真源 + 本仓 md5 同源双改，两仓 config 登记 CCE 集群网段 192.168.0.0/24；真源表 md5 同步 | 测试机 NFS 兼任云上制品存储服务端（artifact-nfs 组合），全开放导出不再可接受 |
| 2026-12-04 | 撤销 nfs 导出面收紧：`allow_net` 参数与配置字段全部移除，exports 行恢复 `*(rw,no_root_squash,sync,no_subtree_check)`；正文与真源表同步回退，md5 恢复 `da60a0a2…`（artifact-nfs 组合本身不变） | 用户裁定不需要网段限制，NFS 就是任意主机可挂载 |
