# 用例设计约定

## 三层边界

| 层 | 验证什么 | 不负责什么 |
|---|---|---|
| `api/` | 编排、执行、异常、多环境的逻辑正确性 | 界面显示 |
| `ssh/` | 服务器与集群的真实环境状态 | UI 展示 |
| `ui/` | 点击后请求正确、状态真实变化、界面正确反映 | 穷举组合逻辑 |

UI 只证明「人能走通」，组合穷举归 API 层。

## 三段判据

每个写操作必须同时满足：

1. `requestOk`：捕获到正确的 `/api/*` 请求；
2. `backendChanged`：Hub API 或 PG 独立核对确认后端状态按请求改变；
3. `uiReflected`：界面正确反映新状态。

`common/op_harness.py` 固化了 S/A/B 分类：

- `S` 同步落库：三段全真；
- `A` 半异步：同步记录 + 入队三段全真，异步回流另行等待并记入 evidence；
- `B` 纯 broker-only：只断请求 2xx 且无 JS 异常，禁止用 UI 或 DB 变化证明下发成功。

## 判据与判定权

- `common/criteria.py` 是 38 条 UI 用例的判据唯一来源，移植自 `console/scripts/criteria.mjs`；
- 测试代码只产出 `text/url/apiCalls/flags/counts/meta` 等观测事实；
- `common/contract_runner.py` 是唯一判定点，观测里出现 `ok/spec/target/positive/forbidden/reason` 直接拒绝；
- `knownGap` 是状态标记，不是 PASS，也不能把失败洗成 PASS。

## 运行方式

```bash
pytest api
pytest ssh -m ssh
pytest ui
pytest -m "api or ui"
pytest ssh --allow-mutate    # 显式允许破坏性部署/清理用例
```

## 环境前置

配置统一走仓库根 `config.yaml`（入库文件，密码只写 `${VAR:-}` 引用，真值放
gitignored 的 `.env`；字段映射与注释即权威说明）。`default.ssh` 是 SDP 部署
节点：默认跑用例的目标，api 域名与 PG 直查都锚定它。多环境在顶层 `envs:`
下按名字登记其他环境的跳板机（软件发布过去之后上去查进展），只覆盖 `ssh`
段：

- Hub 登录凭据：`api.user` / `api.password`
- PG 独立核对：SSH 到部署节点（恒为 `default.ssh`）执行 `kubectl exec` 进
  PG pod（`api.pg_pod` 留空自动发现）；节点没装 kubectl 时报错
- SSH 环境部署：`ssh.public_host` / `ssh.public_port` / `ssh.private_host` /
  `ssh.username` / `ssh.password`（公网优先，私网固定 22 端口）
- 环境选择：`--testkit-env=<name>` 取顶层 `envs.<name>` 覆盖 `ssh` 段（查
  其他环境发布进展），api/node 段与 PG 直查仍锚定部署节点；env 未登记时
  直接报错（列出可用名），缺省读 `default`

前置不满足时相关 fixture 明确 SKIP，不产生假绿。
