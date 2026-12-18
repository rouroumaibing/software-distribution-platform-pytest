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

## 命名约定

### 函数名公式

`test_<被测对象>_<场景/条件>_<预期结果>`，英文 snake_case；名字超过约 50 字符即信号——多出的维度应改为 parametrize 参数，不是名字的一部分。中文说明落 docstring 第一行（pytest 用它作报告标题）；parametrize `ids` 一律用 ASCII 英文 token（与配置键/过滤词共用同一真源，`-k` 过滤、终端与各报告工具兼容），中文对照写进 ids 旁的注释，不进 id 本身。禁止中文函数名与中文 id；test 函数不返回值（返回值触发 PytestReturnNotNoneWarning）。

全链路场景用例（一个模块对应一份 `design/<层>/<同名>.md` 设计文档）以模块名承载场景，函数名允许只含对象与预期（如 `test_deploy_sdp`）；命名公式约束新增用例，存量不改名（文件名 / 设计文档 / 证据键已绑定）。

### 命名 lint gate

公式与词表由 `scripts/check_test_naming/check_test_naming.py` 机械执行，CI（`.github/workflows/ci.yml`）在 ruff 步骤后挂载，本地可直接运行。规则三级：硬失败（非 snake_case ASCII / 双下划线 / 长度 >72 / 同名 `and` ≥2 / 模糊词黑名单 `green`、`works`、`ok` 等）、警告不失败（长度 >50、函数名以去层前缀后的模块特征段开头即前缀冗余、结尾不含动词词表动词）、基线豁免（`scripts/check_test_naming/test_naming_baseline.txt` 登记存量硬违规，逐条烧名后删行；新增违规不豁免即 CI 红）。`converges` 在动词词表内保留；`local`/`remote` 是部署组合的代码值域词形（`combo_token` / journal 文件名共用），不属命名 lint 管辖。

### 动词词表

全仓统一，不混用 check_ / verify_ / assert_：

| 意图 | 动词 |
|---|---|
| 正常路径 | connects / creates / loads / persists / pushes / converges |
| 异常路径 | raises / rejects / fails / refuses |
| 降级 / 兜底 | falls_back_to / retries / skips |
| 配置读取 | reads_from_config / loads_from_file / overrides |

### 维度与参数化

部署形态、架构（amd64/arm64）、组件等维度组合进 `parametrize` 的 `ids`，不进函数名；准备逻辑随维度变化时用 `indirect=True` 参数化把差异封进 fixture。独立行为（配置文件缺失报错、配置文件优先于环境变量之类）单独成用例，不作为维度。

### marker 与目录

marker 一律使用 `pytest.ini` 已注册集合（api / ssh / ui / baseline / readonly / requires_cloud / mutating / destructive / known_gap）；`--strict-markers` 下未注册 marker 直接报错，新 marker 先注册再用。目录分层由 `TestCase/{api,ssh,ui}` 与设计文档映射承载，不在其下再建产品维度子树。

## 运行方式

```bash
pytest api
pytest ssh -m ssh
pytest ui
pytest -m "api or ui"
pytest ssh --allow-mutate    # 显式允许破坏性部署/清理用例
pytest ssh --allow-mutate --resume   # 断点续跑：仅跳过已 PASS 且包指纹未变的组合（清理永远全做）
```

## 环境前置

配置统一走仓库根 `config.yaml`（入库文件，密码只写 `${VAR:-}` 引用，真值放
gitignored 的 `.env`；字段映射与注释即权威说明）。`default.ssh` 是 SDP 部署
节点：默认跑用例的目标，api 域名与 PG 直查都锚定它。多环境在 `node_pool.yaml`
顶层 `environments:` 下按名字登记其他环境的跳板机（软件发布过去之后上去查进展），只覆盖 `ssh`
段：

- Hub 登录凭据：`api.user` / `api.password`
- PG 独立核对：SSH 到部署节点（恒为 `default.ssh`）执行 `kubectl exec` 进
  PG pod（`api.pg_pod` 留空自动发现）；节点没装 kubectl 时报错
- SSH 环境部署：`ssh.public_host` / `ssh.public_port` / `ssh.private_host` /
  `ssh.username` / `ssh.password`（公网优先，私网固定 22 端口）
- 环境选择：`--testkit-env=<name>` 取 `node_pool.yaml` 的 `environments.<name>` 覆盖 `ssh` 段（查
  其他环境发布进展），api/node 段与 PG 直查仍锚定部署节点；env 未登记时
  直接报错（列出可用名），缺省、显式 `default` 与 `TESTKIT_ENV` 空值均读 `default`

运行目录纪律：pytest/部署命令必须从本仓库根发起（先 `cd` 到仓库根）。`config.yaml`
的 `${VAR:-}` 占位符从 `os.environ` 解析，真值依赖 `.env` 注入；testkit 的
`load_env_file` 默认参数是 cwd 相对的 `.env`，且文件不存在时静默返回空、不报错。
脱离仓库根运行时占位符可能被替换为空串（如 `auth.adminClientSecret` 为空 → hub
缺 `KEYCLOAK_ADMIN_CLIENT_SECRET` → `/api/v1/auth/*` 路由整组不挂、登录 404），
且全程无任何报错提示。

前置不满足时相关 fixture 明确 SKIP，不产生假绿。

## 变更历史

| 日期 | 变更 | 缘由 |
|---|---|---|
| 2026-12-16 | ssh 目录 6 个存量用例文件统一改名 `test_ssh_*`（alert_rules / coordination / deploy_sdp / install_k8s / linux_basic_services / ops_scripts），`docs/design/ssh/` 同名设计文档与全部交叉引用同步；api 用例 `test_upload_url_with_unknown_run_uuid_is_rejected` → `test_upload_url_with_unknown_run_uuid_is_403`（实际断言 403 + ERR.11403005，与同组 `is_400`/`is_403` 命名对齐）。属「存量不改名」的一次性例外裁定 | 存量文件名前缀三风格并存（`test_ssh_` / `test_sdp_` / 无前缀），命名公式在存量上失真；证据基线为运行时产物可重跑再生，绑定成本已同步清偿 |
| 2026-12-16 | 命名 lint gate 落地：新增 `scripts/check_test_naming.py`（硬规则 + 警告 + 基线豁免 + `--emit-baseline`）与 `scripts/test_naming_baseline.txt`（存量硬违规 7 条快照），CI `ci.yml` ruff 步骤后挂载；UI 六条用例函数去文件名冗余前缀改名（判分绑定 `criteria.py` UI-Fxx ID 与函数名解耦，已核实）；deploy 矩阵函数名维持 `local`/`remote` 不改 | 用户三拍板：① lint 先行（gate 防新增劣化是根因，改名跟上）；② `converges` 保留词表；③ deploy 矩阵经 git 考古裁定——`local`/`remote` 词形系 2026-12-01 用户裁定且为 `combo_token`/journal 代码值域真源词表，parametrize→具名系 2026-12-04 配置裁撤拍板（组合排定归代码），换词将制造名字与代码 token 双词表；UI 六条旧名 `green` 命中模糊词黑名单、前缀与文件名重复 |
