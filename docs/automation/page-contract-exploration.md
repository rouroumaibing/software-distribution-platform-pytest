# PAGE-CONTRACT-EXPLORATION：场景脚本转 api 用例探索记录

> **Phase 1 产物**（automation-task-execution）。契约真源=`env/test/e2e-smoke.sh`（活 trace：云上 PASS=15 记录见 docs `plans/DONE.md`）；客户端先例=`common/clients.py` HubClient；探索日期 2026-12-09。

## 1. 请求与响应对照（契约快照，来源=e2e-smoke.sh 逐行 + 探针实测）

| # | 请求 | 断言（jqf 提取路径=隐含契约） | 探针实测 |
| --- | --- | --- | --- |
| 1 | POST /orgs `{name,slug}`（slug 时间戳唯一） | `data.id` 非空 | 探针实测 OK（create/get/service-tree/delete 全通形态） |
| 2 | GET /orgs?page&pageSize | `data.items` 列表 | — |
| 3 | GET /orgs/{id} | 详情 | payload keys 实测含 id/name/slug |
| 4 | GET /orgs/{id}/service-tree | `data.id`=TREE | 实测 OK |
| 5 | GET /service-trees/{TREE}/services?page&pageSize | 列表 | — |
| 6-10 | POST /services → GET → GET components → POST /components → GET /components/{id} | `data.id` 链 | 同构链，凭 smoke 真跑记录 |
| 11-13 | GET /targets → GET /components/{id}/environments → POST /environments `{componentId,key,name,envType,targetId,namespace}` | targetId 取 items[0].id | target 为环境前置（无 online target → SKIP） |
| 14-19 | POST /pipelines → POST stages → POST tasks → PUT tasks（args e2e→e2e-v2） | id 链 | 同构链 |
| 20-22 | POST /pipelines/{id}/runs `{}` → **data 是数组取 [0].id**（Created(runs) 契约）→ GET /runs/{id} → GET /runs/{id}/tasks | run.phase 终态轮询（24×5s） | run 触发即真实派发 runner（mutating） |
| 23-26 | GET /releases → POST /releases `{taskRunId,workloadRef,phase}` → GET/PUT/DELETE | 需真实 TaskRun FK | run 无 taskRun 时跳过创建（转译为 SKIP） |
| 27-30 | GET /pipelines 全局列表 4 筛选变体（page/componentId/kind/name） | 2xx | — |
| 31-32 | GET /roles、GET /components/{id}/role-bindings | 2xx | — |
| 33 | GET /users → 404（信息性探针，不计数） | 404 预期 | 转译为显式断言（意图：hub 无用户表） |

清理段（smoke 中非计数）：DELETE tasks→pipelines→environments→components→services→orgs 逆序。转译为 fixture finally（容忍单删失败——run 未终态时父资源删除属环境性）。

## 2. 与文档/脚本的差异与踩坑

| 现象 | 归因 | 处置 |
| --- | --- | --- |
| 本机直连 `www.sdpworkflow.com` → 127.0.0.1（connection refused） | **`/etc/hosts` 第 10-11 行 kind 时代残留**（`harbor/www.sdpworkflow.com`→127.0.0.1）；真实公网 DNS 已漂移（config.yaml helm_extra_sets 注释佐证），部署节点 hosts 固化到真实 ELB | 用户裁定（2026-12-09）：本机无公网路径，只能经跳板机 → `common/api_tunnel.py` SSH direct-tcpip 隧道（SDP_E2E_API_TUNNEL=1），传输可达性与契约语义解耦 |
| 本机走代理 → Tunnel 502 | 代理不通该域名 | HubClient `session.trust_env=False`（e2e-smoke 内置 no_proxy 同语义） |
| 裸 ssh 探针 Authentication failed | 探针脚本手动 `yaml.safe_load` **未走 conftest 占位符注入**（`${SDP_SSH_PASS:-}` 未从 `.env` 填充）——脚本错误非环境问题 | 探针/用例一律经 pytest 运行器（conftest `load_env_file`+`substitute_placeholders`）；ops 用例同通道通过即证通道正常 |
| `GET /runs/{id}/tasks` 的 data 是**数组**（非分页 `{items}`）——smoke jqf 假设分页同样取空 | 文档/脚本过时（实际行为为准，非产品缺陷） | 用例兼容两形状并以数组为实测真值；release 用例因此得以走通 |
| login 401：realm CM 渲染密码=SDP_E2E_PASS 但 KC 内是旧值 | realm 已存在 → helm 更新 CM 后 `--import-realm` skip（CM 更新不重导） | 2026-12-09 用户授权：master admin token reset-password 对齐真源；verify-login 200。**长期缺口：realm 密码漂移无检测**（部署更新 CM 后需重导或重置），已登记 |
| 4 个历史 run 卡 Running（pipeline f4de9565） | 既有脏数据（非本套用例产生，本次 pipeline=01e42c63 Succeeded） | 不处置（cancel-rerun 场景转译时作素材） |

## 3. 前提清单

- 云上 API 可达（B 类：本机 hosts 待裁决；部署节点通道已证可用）。
- `SDP_E2E_PASS` 于 `.env`（conftest 注入）；admin 档登录。
- 至少一个 online target（POST /environments 的 FK；无则 env 段用例 SKIP）。
- runner online + busybox 镜像可拉（run 触发真实执行；轮询上限 150s）。

## 4. C 类探针结论（已真实执行）

1. 登录/cookie/401 重登录兜底：HubClient 先例代码路径有效（探针 login OK）。
2. envelope：`data` 包装统一（`HubClient.data()` 处理）；org payload keys 实测=id/name/slug 等。
3. 探针自造 org 创建/获取/service-tree/删除全链真实走通（自清理无残留）——fixture 链形态验证成立。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：契约快照 33 步 + 三项差异归因 + 前提清单 | e2e-smoke.sh 真源 + 探针实测 |
