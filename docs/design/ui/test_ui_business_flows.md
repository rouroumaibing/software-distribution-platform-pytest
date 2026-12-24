# test_ui_business_flows — UI 六条业务场景（S4 / P1-P2）

> 用例：`TestCase/ui/test_ui_business_flows.py`（**已落地**，缺口 N6 收口；playwright 为可选驱动，不可用整模块 SKIP）；
> 判据唯一来源：`common/criteria.py` UI-F01–F06（`SUITES` UI-F=6，`spec` 指向 `console-ui-verification-testcases.md` §六）；
> 三段判据与 S/A/B 分类：`docs/conventions/CASE-DESIGN.md`、`common/op_harness.py`；
> 判定权：`common/contract_runner.py`（唯一判定点）。

## 1. 设计目的

把用户描述的六条前端业务场景，落到已就位的 UI-F01–F06 判据上。当前 `common/criteria.py` 已定义 38 条判据、
其中 UI-F 六条正好覆盖「组件环境→日常流水线→版本归档→转测消费→生产审批多环境→异常分支」，但 `TestCase/ui/` 为空——
判据就位、用例缺位，是本规划中性价比最高的落点。本模块不新增判据、不改 `criteria.py`。

## 2. 设计逻辑

- **落地形态 = 每场景一个 test 函数**（设计期计划 parametrize，实现时改为独立函数：六条操作链差异过大，
  parametrize 会把全部分支塞进单个 observe，可读性反降；ids 语义由函数名承载，`ui_suite` 夹具统一持 ContractSuite）。
  `FLOW_IDS` 常量仍以 ASCII token 固化六条与判据的映射（`-k` 过滤/报告工具兼容不受影响）。
- **驱动降级策略**：playwright 是可选依赖——未安装 → 模块级 SKIP（`pytest.skip`，环境缺失 skip 而非 setup error，
  九对账第 6 项）；console 不可达 → 同样 SKIP；凭据未配 → SKIP。
- **隧道开关（与 api 层共用 `SDP_E2E_API_TUNNEL=1`）**：本机无公网路径时 console 443 直连被拒，UI 隧道
  （本地 8444 → 跳板机 → 域名:443）承接传输可达性；Playwright `ignore_https_errors=True`（私有 CA 证书 +
  本地端口不匹配，与 api 层 `verify_tls=false` 裁定一致）。隧道不可达 SKIP，不影响 CI 直连形态。
- **N1 已落地使 UI-F05 可真验**：console TriggerRunDialog 已改多目标 checkbox 勾选走 `targetIds`（本次 console 交付），
  UI-F05 场景在 UI 层即可勾选两个目标并观察「已扇出触发 2 条运行」——不再如设计期标注的「多目标勾选 UI 缺失」。
- **观测与判定分离**：测试代码只产出 `text/url/apiCalls/flags/counts/meta` 观测事实；
  观测里出现 `ok/spec/target/positive/forbidden/reason` 字段直接被 `contract_runner.py` 拒绝（判定污染防护）；
  断言由判据的 `positive` 逐条比对（`EVIDENCE_KEYS`：`flag` 读 `flags[name] is True`、`api` 读捕获请求、
  `url` 读当前 URL、`text` 读页面文本）。**不允许测试代码自报 PASS**。
- **三段判据**：每条写操作同时满足 `requestOk`（ApiCapture 捕获正确 `/api/*` 请求）+ `backendChanged`（Hub API 或 PG 独立核对）
  + `uiReflected`（界面反映新状态）；S/A/B 分类由 `op_harness.py` 固化：S 同步三段全真、A 同步三段+异步回流另记 evidence、
  B 纯 broker-only 只断请求 2xx 且无 JS 异常，禁止用 UI/DB 变化证明下发。
- **knownGap 不是 PASS**：UI-F02 `knownGap=True`——状态标记照记，不能洗失败。
- **失败传播用红/绿双跑对照**（UI-F06）：注入失败的一次断言整 run 终态 Failed、下游保持 Pending（从未调度）与重试入口可见；
  另跑成功路径对照，避免把「本来就没调度」误判为「跳过生效」。失败语义见 hub `exec-architecture.md` §3.2
  （fail = 整 run 终态 Failed，无部分失败语义，下游不派发）。

## 3. 用例清单（前置 / 操作 / 断言）

> ids 与判据一一对应。每条 target/positive 引自 `common/criteria.py`，不在本表重复；操作列写 UI 走查路径，断言列写判据 flag 与三段证据。

| id（判据） | 前置条件 | 操作（UI 走查） | 断言（期望值来源） |
| --- | --- | --- | --- |
| `UI-F01` | 管理员会话；新建 org/service | 组件管理页建组件 → 环境 Tab 建环境并绑定 target → 返回服务树/列表 | `componentVisible` + `envVisible`；三段：POST /components、POST /environments 捕获 2xx + hub 列表可见 + 树/列表渲染。**来源**：`criteria.py` UI-F01；`spec` §六 UI-F01 |
| `UI-F02` | 组件+target 就绪；knownGap 已登记 | 流水线 Tab 编排 build 阶段 → 触发 → 监控页看阶段卡 → 日志 Tab | `stageGreen` + `deployed` + `logVisible`；B 类若 broker-only 只断请求 2xx 无 JS 异常。**来源**：UI-F02 + `spec` §六 UI-F02；knownGap 状态照记不作 PASS |
| `UI-F03` | 构建制品闭环已探针（依赖 S1 归档用例） | 建归档流水线 → 跑出版本包 → 制品库 Tab 查看 | `versionBranch` + `archived` + `artifactAvailable`；三段含制品库行可见。**来源**：UI-F03 + `spec` §六 UI-F03；制品闭环【未运行验证】 |
| `UI-F04` | 制品库已有版本包 | 转测流水线触发弹窗版本 picker 选包 → 发布到转测环境 | `versionConsumed` + `releasedToTest`。**来源**：UI-F04 + `spec` §六 UI-F04；仅 B-20 最小版（VERSION 参数 picker），无制品→发布语义联动（规划 §3.6） |
| `UI-F05` | 生产流水线含 Approval 任务；≥2 环境 target | 触发弹窗勾选两个目标 checkbox（N1 已落地）→ 触发 → 观察扇出 toast/审批门禁 | `approvalGate` + `multiEnvReleased`。**来源**：UI-F05 + `spec` §六 UI-F05；N1 多目标勾选已随本轮 console 交付落地（`TriggerRunDialog.vue` checkbox → `targetIds`），UI 层即可验证 |
| `UI-F06` | 可注入失败的任务编排 + 可灰度流水线 | 红跑：令任务失败 → 观察整 run 终态 Failed、下游保持 Pending（从未调度）→ 修复定义后新 run 恢复；绿跑对照；另跑灰度 rollback | `failureInjected` + `retried` + `rolledBack`；下游 Pending 为传播状态非人工按钮（N2 撤回）；三段按 S/A/B 分类记 evidence。**来源**：UI-F06 + `spec` §六 UI-F06 / ui-04 §6.2 + hub `exec-architecture.md` §3.2（fail = 整 run Failed，无部分失败语义） |

## 4. 一致性校验

| 维度 | 结论 |
| --- | --- |
| 概念一致性 | 六条与 UI-F01–F06 一一对应；不新增判据、不改 `criteria.py` 的 38 条固定数 |
| 状态完备性 | `api_capture` 每条用例 attach 前 clear；数据经 UI 自造，复用 S0-S3 的资源树清理；knownGap 状态如实记不洗 PASS |
| 接口完备性 | 写操作路径均来自 `console/src/api/*` 真源；判定走 `contract_runner.py` 唯一入口，测试代码不自报结论 |
| 层次一致性 | 纯 ui 层；组合穷举不在本层（归 api 层 S0-S3），本层只证「人能走通」 |
| 可靠性 | ids ASCII 防 `-k` 过滤失效；写操作三段判据统一走 `op_harness`；异步回流按 A 类另记不混入同步断言 |
| 可调试性 | 失败信息指向具体 `positive` 项与观测事实（flag/apiCalls/text），非裸断言 |
| 命名 | ids 为 ASCII 英文 token，符合 CASE-DESIGN；函数名 `test_ui_business_flows` 简短，场景由 parametrize 承载 |

## 5. 边界与非目标

- 不验证组合逻辑穷举（api 层职责）；UI 只证六条路径可走通。
- 不验证构建结果业务语义（run 终态任一即达，见 S1）；本层证「阶段卡全绿」的界面呈现。
- N1（多目标勾选 UI 缺失）、制品闭环均【未运行验证】或缺产品落地，
  不作 PASS 依据；需产品改动的缺口走 console 仓，不在 pytest 用例内绕过。

## 变更历史

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2026-12-09 | 初版：UI-F01–F06 六场景走查设计，判据哈希绑定与 S/A/B 三段判据 | 用户业务流程描述；business-scenario-plan.md §3.6；criteria.py UI-F 六条；CASE-DESIGN 三段约定 |
| 2026-12-09 | 代码落地修订：六场景独立 test 函数落地（设计期 parametrize 形态按实现校正并留痕）；playwright 可选驱动 + 三级 SKIP 降级；UI-F05 随 N1 落地可真验；gate 全绿（ruff/format/collect 6），浏览器真跑【未运行验证】 | 落地实现；CASE-DESIGN 命名约定；九对账第 6 项（环境缺失 skip） |
| 2026-12-24 | 用例 ID 与 `criteria.py` 真源对齐（旧别名 `component_env` 等全部替换为 `UI-F01`–`UI-F06`）；UI-F06 失败传播语义同步为整 run Failed + 下游 Pending | pytest #22；hub `exec-architecture.md` §3.2 |
| 2026-12-24 | UI 隧道开关落地（与 api 层共用 `SDP_E2E_API_TUNNEL=1`）：本地 8444 → 跳板机 → 域名:443，Playwright 加 `ignore_https_errors`（私有 CA + 本地端口不匹配）。UI-F 六场景从全 SKIP 变为真实执行；暴露选择器与 console 实际 DOM 漂移（无顶层「新建组件」入口，组件在组织→服务→组件层级），另立 pytest#36 跟踪重写 | 跳板机-only 环境裁定（2026-12-09）；pytest#35 |
