# ssh 协调框架 HA 冒烟用例（test_sdp_coordination）设计文档

## 1. 设计目的

协调框架（共享 PG 租约两级选主：集群锁 + 实例锁）此前无任何 pytest 覆盖——hub 仓
`internal/coordination` 有实现与单测，`internal/gateway` 的 claim/pull 通道有 runner
WS 亲和闭环，但「多副本组成自洽契约组后，选主/互斥/接管/角色协议/超时回收在真实集群
里是否成立」只能靠原 env 仓 `test/e2e-coordination.sh` 手工跑。本用例把五项 HA 冒烟
（claim 三态 / 并发占坑互斥 / master 接管 / report 角色协议 / sweep 超时）转译为
pytest ssh 层断言，随部署链回归；场景真源=本文件 + 本用例（原 env 仓脚本随 env 仓
退役，五项断言语义一一对应转译）。

## 2. 设计逻辑

### 2.1 概念空间

| 概念 | 定义 | 说明 |
| --- | --- | --- |
| claim | Runner 经 `POST /gateway/ws/claims` 拉取目标名下待派发 job 的拉取通道 | 身份三态：无/bad token→401、未知 target→404、合法→200 `{jobs}` |
| 占坑互斥 | 并发 claim 对同一 pending job 只放行一路（occupancy 经共享 PG 原子结算） | job 落库 `state=dispatched`、`attempts>=1` |
| 集群锁 / 实例锁 | `coord_leases` 两行：`key='cluster'`（holder=ClusterID，任一实例续约即持有）/ `key='instance'`（holder=PodIP，唯一 master） | claim 对集群锁无角色要求（登记面多活）；report 区分 master/standby |
| master 接管 | 强杀 instance 锁持有者 pod，K8s 重建副本后租约被另一副本续约 | holder 变更 + 2 副本重建就绪 |
| report 角色协议 | 副本间 `POST :8080/internal/coordination/report`：master 200 带 `shards/mappingEpoch`，standby 409 带 `{"master":"<podIP>"}` 指路 | 期望值来源=实际行为（2026-12-10 云上探针） |
| sweep 超时 | hub 后台 sweep 把过期 Pending run 标记 Failed | `RUN_SWEEP_INTERVAL` 临时调小加速验证，测后撤销 |

### 2.2 前置与门控

- 前置（module fixture，不满足 skip 而非 error）：hub >=2 副本、`coord_leases` cluster 锁在位、claim URL / token / target / clusterId 全部运行时探测（token 缺省回落 chart 默认值）。
- `pytestmark=mutating`：并发 claim（注入 dispatch_jobs）、sweep（set env 触发 rollout）、takeover（force delete pod）。
- 强杀 master 用例默认 skip（`SDP_COORD_DISRUPTIVE=1` 显式放开，对齐 e2e 转译源 `--with-disruptive` 语义：云上默认只读）。
- 自造数据一律 `coord-smoke-` 前缀；module teardown + sweep 用例 finally 双层回收（含撤销 `RUN_SWEEP_INTERVAL`）。

### 2.3 状态与资源闭环

- job 生命周期：注入 pending → 并发 claim（恰一路）→ dispatched → teardown 删除。
- run 生命周期：注入过期 Pending → sweep 标 Failed → teardown 删除。
- env 生命周期：`RUN_SWEEP_INTERVAL` 设置 → rollout 就绪 → 验证 → finally `kubectl set env ... RUN_SWEEP_INTERVAL-` 撤销。
- 集群锁：只读探测；实例锁仅 takeover 用例变更（force delete 由 K8s 自动重建收敛）。

## 3. 核心数据结构 / 接口定义

```python
def _psql(executor, pg_pod, sql) -> str          # 集群内 PG 单语句（先例=deploy 用例探针）
def _claim(executor, claim_url, token, target) -> (code, body)   # 节点 curl POST claims
def _hub_ready_ips(executor) -> list[str]        # 活跃 RS ready pod IP（先例=e2e 脚本 hub_pod_ip）
def _wait_hub_ready(executor, want, timeout) -> bool
def _cleanup_data(executor, pg_pod)              # coord-smoke-* 回收 + RUN_SWEEP_INTERVAL 撤销

@pytest.fixture(scope="module")
def coord(deploy_ssh_executor, api_config) -> dict
    """claim_url/token/target/cluster_id/pg_pod 探测；前置缺失 skip；module 结束回收自造数据。"""
```

用例五条（命名=行为+预期）：

| 用例 | 断言 | 期望值来源 |
| --- | --- | --- |
| `test_gateway_claim_rejects_missing_or_bad_token_and_unknown_target_and_serves_known_target` | 401/401/404/200+`"jobs"` | 实际行为（云上探针）+ e2e 转译源一致 |
| `test_concurrent_gateway_claims_dispatch_injected_job_exactly_once` | 恰一路命中 + `state=dispatched` + `attempts>=1` | e2e 转译源语义 |
| `test_master_lease_takeover_after_hub_pod_force_deletion` | holder 变更 + 2 副本就绪（门控 skip 缺省） | e2e 转译源语义 |
| `test_coordination_report_returns_master_shards_and_standby_redirect` | master body 含 `shards/mappingEpoch`；standby body 含 `"master"` | 实际行为（云上探针） |
| `test_stale_pending_pipeline_run_marked_failed_by_sweep` | 窗口内 `Failed` | e2e 转译源语义 |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 五项冒烟与原 e2e 脚本一一对应；命名=行为+预期 |
| 状态完备性 | 自造数据/临时 env 双层回收（module teardown + finally），乱序执行不受影响（claim URL 等探测锚点 fixture 级共享，无顺序依赖） |
| 接口完备性 | claim/report/PG/kubectl 四通道均有 helper；破坏性动作有显式门控 |
| 层次一致性 | 只测集群面行为（租约/端点/落库），不内嵌 hub 内部实现断言 |
| 安全性 | token/target 运行时探测不写死；curl header 全部引号包裹（shell 拆词实测坑已固化在 helper） |
| 可测试性 | 前置缺失 skip；mutating 标记与现有 ssh 层先例一致 |

## 5. 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-10 | 初版：五项 HA 冒烟转译（claim 三态 / 并发占坑 / master 接管 / report 角色 / sweep 超时） | 用户裁定 e2e-coordination 转译 + env 仓完全移除不影响；claim/report 契约云上真跑探针取实际行为；4 passed + 1 门控 skip 云上真跑验证 |
