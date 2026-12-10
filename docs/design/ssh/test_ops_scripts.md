# test_ops_scripts — 运维脚本验收（backup / cert / alerting）

> 用例真源：`TestCase/ssh/test_ops_scripts.py`；脚本真源：hub 仓 `scripts/<comp>/`（随版本包发布）。
> 缺口分析与推演：`docs/automation/capability-migration-gap-analysis.md`。

## 1. 设计目的

运维配套脚本（backup.sh / cert-build 四脚本 / alerting 两 yaml）2026-12-09 起真源迁 hub 仓 `scripts/`、随版本包发布，三仓副本布局（hub=发布真源、pytest=测试副本、env=执行现场）下**副本漂移成为首要失效模式**。本套用例把三类运维能力纳入 pytest 验收：副本一致性、backup 真跑、alert 规则官方校验器验证、cert 续期检查行为。

## 2. 设计逻辑

三仓副本对账是「守护者用例」：sha256 逐资产断言三仓一致，任何一侧单边修改立刻 FAIL 并指认漂移资产（首跑即抓到 cert-renew.sh 单边改动，验证有效）。行为用例按「判定权独立」分层——脚本退出码是对集群真实状态的裁决（cron 语义），用例断言**裁决过程完备性**（逐 secret 判定行、CA key 在位行）而非强制退出码 0；行为真源=脚本头注定义的语义（备份三段标记 / check-only 判定清单）。

## 3. 用例清单

| 用例 | 层 | 断言 | 前置/SKIP |
| --- | --- | --- | --- |
| `test_ops_packaged_assets_identical_across_hub_pytest_env_repos` | 本地 | 7 资产三仓 sha256 一致 | 兄弟仓不在则 SKIP |
| `test_ops_scripts_pass_bash_syntax_check[3]` | 本地 | bash -n 语法门 | 无 |
| `test_backup_dry_run_prints_all_phase_markers_without_disk_writes` | ssh | 退出码 0 + 备份开始/DRY-RUN/备份完成三段标记 | 部署节点不可达 SKIP |
| `test_backup_secrets_real_run_writes_staging_manifest_and_self_cleans`(mutating) | ssh | staging+manifest+≥4 secret yaml+整包 tar.gz；跑后自清理本 stamp | 同上 |
| `test_alerting_rules_yaml_syntax_valid_and_alerts_fire_as_expected` | 本地 | promtool check rules + test rules 退出码 0（规则语法合法 + 告警按预期触发） | 本地无校验器 SKIP（docker daemon 或 promtool 二进制，后者经 scripts/alerting/install-promtool.sh 安装） |
| `test_cert_renew_check_only_reports_every_secret_verdict_and_ca_key_presence` | ssh | 4 secret 判定行齐全 + CA key 行；退出码不强制（cron 告警语义） | 同上 |

## 4. 核心数据结构 / 接口

- 对账清单 `RECONCILED_ASSETS`（7 项）与部署节点自持路径 `/root/sdp/ops-scripts/`；上传走 `scp_via_jump`（linux-basic-services 同型）。
- cert-renew.sh 2026-12-09 加 `CERTPATH` 环境变量覆盖（默认 `${WORKPATH}/certs` 不变，self-signed-ca-cert.sh 同约定）。

## 5. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 「真源/副本/执行现场」三角色命名统一；对账清单与 hub release 打包 scripts/ 机制对齐 |
| 状态完备性 | SKIP 语义全部带原因（仓缺失/节点不可达/本地无校验器）；secrets 真跑自清理不累积节点盘 |
| 接口完备性 | 上传/执行/探测全走 SSHExecutor 既有接口；无新 fixture |
| 层次一致性 | 本地断言不碰集群；ssh 断言不碰本地仓 |
| 可靠性 | dry-run 无副作用先行；promtool 双后端（docker 同源镜像优先 → promtool 二进制兜底）探测显式 SKIP 而非 setup error |
| 可测试性 | 用例乱序独立（stamp 自清理 + 自持目录）；对账用例纯本地 |
| 可调试性 | 失败信息携带完整 stdout/stderr 与漂移资产清单 |

## 6. 边界与非目标

- `--renew`（重 apply secret + 滚动重启）不在本期：destructive 动作，随证书真实到期窗口设计专项用例。
- promtool 校验被测对象是静态规则文件，与执行现场解耦：本地执行（三仓 sha256 对账保证本地=部署副本）。节点侧多运行时适配（docker→nerdctl→ctr，复用 detect_runtime 链）延后至集群存在实际生效的 PrometheusRule 可校验时再做——集群已装 prometheus-operator 基础设施（monitoring ns），规则未下发（`alerting.rules.enabled` 默认 false）。
- `scripts/alerting/install-promtool.sh` 是测试环境准备工具（pytest 仓自持，不进三仓对账清单）；版本默认与用例 PROMETHEUS_IMAGE 同源（v3.4.1）。
- e2e 场景转用例（smoke/canary/cancel-rerun 等）独立推进，见 gap-analysis §5.1。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：三仓副本对账 + backup dry-run/secrets 真跑 + promtool 官方校验 + cert check-only | 运维配套资产迁移裁定（真源 hub 仓随版本包发）；云环境可用，dry-run/secrets/check-only 实跑验证 |
| 2026-12-09 | promtool 用例本地化（原节点侧 docker 探测在 CCE 节点永久休眠）：双后端本地校验 + 用例改名 + install-promtool.sh | 钢人论证推翻节点侧方案（单运行时探测在异构环境对称休眠；静态文件校验与现场无关）；用户装 CCE 云原生监控插件（prometheus-operator 就位、PrometheusRule 未下发）后层 2 触发条件保持「存在实际生效的 PrometheusRule」 |
| 2026-12-10 | backup 远程形态真跑补齐：`--remote ssh`（对端=节点自连回环，免密自举+测后回收，manifest sha256 逐字节比对）+ `--remote s3`（对端=节点本地 SeaweedFS 短生命周期 S3 网关，真源=本仓 `scripts/backup/s3-endpoint-ephemeral.sh`，aws cli 自举，桶对象断言后回收）；副本对账 env 可选化（env 在=三仓、缺=hub↔pytest 恒对账，env 仓退役不哑掉） | 用户裁定（backup 远程形态补测 + env 仓完全移除不影响）；S3 对端选型说明：MinIO 开源版已归档停发（dl.min.io 410、镜像代理 403），改用 SeaweedFS 单二进制；backup.sh 头注 `--s3-endpoint` 参数未实现、endpoint 实走 `S3_ENDPOINT` 环境变量（文档/实现差异，以实际行为为准）；【未运行验证】项：无（ssh/s3 两形态均云上真跑 PASSED） |
