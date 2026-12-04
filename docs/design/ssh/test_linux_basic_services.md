# test_linux_basic_services.py 设计文档

## 设计目的

把 linux 基础服务（yum/nfs/ntp/dns）的安装固化进测试仓：安装真源 =
`scripts/linux-basic-services/`（env 仓 `linux-basic-services/install_services.py`
md5 同源拷贝 + 环境化 config.yaml），用例负责「上传 → 校验配置 → 单服务安装 →
服务行为断言」的端到端闭环。目标机为**独立测试节点**（独立于 SDP 部署节点——
安装器会改系统：yum 用例迁移 `/etc/yum.repos.d/*.repo` 到 `.bk` 不恢复、
每次运行先关 firewalld/iptables）。

## 运行前提

- config.yaml 登记 `envs.basic-services.ssh`（RedHat 系节点：systemd + yum，root 可登）；
  用 `pytest --testkit-env=basic-services` 执行，`ssh_executor` fixture 自动切到该节点。
  **不带该参数会落在 SDP 部署节点上——这些用例绝不该碰部署节点。**
- 节点安装器路径：`/root/sdp/basic-services/`（用例上传，节点自持，不经 node.remote_work）。
- yum 用例额外要求节点上存在发行版 ISO（config `yum.iso_path`），缺失即 SKIP。

## 接口定义

```python
def _load_installer_config() -> dict
    """读 scripts/linux-basic-services/config.yaml；其值是断言期望值来源。"""

def _upload_installer(executor, timeout) -> None
    """上传 install_services.py + config.yaml 到 REMOTE_DIR；本地资产缺失 raise（防假绿）。"""

def _require_redhat_node(executor, timeout) -> None
    """yum/systemd/PID1=systemd 三探测；非 RedHat 系 SKIP。"""

def _run_installer(executor, service, timeout) -> SSHResult
    """先 --validate（60s）后 --service <name> 真装（1800s）；validate 失败 raise 带全量输出。"""

def _node_ip(executor, timeout) -> str
    """节点对外 IPv4（ip route get 1.1.1.1 src；失败退 127.0.0.1）。"""

def _assert_service_active(executor, unit, timeout) -> None
    """systemctl is-active == active，否则 raise 带 stdout/stderr。"""
```

## 执行链与断言表

四个用例独立、乱序安全（安装器托管标记幂等清理后重装）：

| 用例 | 安装 | 断言（期望值来源） |
|---|---|---|
| `test_yum_server_converges` | `--service yum`（ISO 前置探测，缺失 SKIP） | httpd active；`/etc/yum.repos.d/Base.repo` baseurl 含 `/repo/`；对外 `repodata/repomd.xml` HTTP 200（安装器 `_verify_yum_repo` 同路径） |
| `test_nfs_server_converges` | `--service nfs` | rpcbind/nfs 双单元 active；`exportfs -v` 含 data_path；`showmount -e localhost` 列出导出项 |
| `test_ntp_server_converges` | `--service ntp` | ntpd active；`ntpdate -q <node_ip>` 可应答——安装器自检失败仅告警，本用例以 90s WaitHelper 轮询**强化为硬断言**（stratum 10 本地时钟启动初期可能短时不可用，窗口耗尽仍无应答即 FAIL） |
| `test_dns_server_converges` | `--service dns` | dnsmasq active；python3 原生 UDP A 查询应答——**比安装器自检更强**：安装器只验"有应答"，用例校验 A 记录值 == config `map_ip` 且 rcode=0（不依赖 dig） |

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
| 安装动作/自检语义 | 本仓 `scripts/linux-basic-services/install_services.py`（env 仓 md5 同源：`948578552f7b145964724de5b95156a0`） |
| 断言期望值（domain/map_ip/data_path/iso_path） | 本仓 `scripts/linux-basic-services/config.yaml`（环境参数，随环境修订） |
| 服务行为语义 | install_services.py 各 deploy_* 函数与 README（README 未随迁，安装器 docstring 已自含） |

## 变更历史

| 日期 | 变更 | 依据 |
|---|---|---|
| 2026-12-04 | 初版：迁移安装器（md5 同源）+ 环境化 config + 四用例（yum/nfs/ntp/dns）+ `envs.basic-services` 登记表条目；yum 无 ISO 即 SKIP（拍板）；安装后保留服务运行（拍板）；目标机=独立测试节点（拍板，节点凭证待填） | 用户指令 + 三项拍板 |
