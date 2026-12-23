# 视觉基线（设计备忘，未实施）

> **状态：未实施。** 本文描述的 `BaselineStore` / `classify_drift()` / `write_review_binding()`
> 曾有实现（`common/visual_baseline.py`、`common/baseline_protection.py`），但从未被任何测试
> 或 CI import，于 #11 删除。下文保留设计与约定供将来接入；接入时把本声明改为实际入口。
> 「目录与留存边界」与「稳定时刻定义」两节是**当前生效**的约定（`common/evidence.py` 已按
> 此落盘），不随模块删除而失效。

## 两条不可混用的判据

| 用途 | 机制 | 性质 | 作用 |
|---|---|---|---|
| 证据哈希 | 基线文件 `sha256` | **确定性相等** | 防篡改、入库保护、判据文件绑定；任一字节变化即不等 |
| 视觉判定 | `diff_metric`（YIQ 感知阈值 + 整图差异比例） | **概率近似** | 判断"感知等价"，容忍抗锯齿/字体/动效帧等已知无关差异 |

设计上两者由不同代码路径处理：判定权在 `common/criteria.py` 的 UI-V01~V05。

## 目录与留存边界（生效）

- `tmp/evidence/baseline/`：**基线入库**，受 `protected_paths` 保护；根 `.gitignore` 已开 `!tmp/evidence/baseline/` 例外。
- `tmp/evidence/<UTC>/`：**运行时证据不入库**（截图/日志/响应），长期留存走 CI artifact 并绑 commit sha。
- 会话凭据（cookie/token）：采集端不落盘或脱敏；本项目中 cookie 只注入浏览器上下文，manifest 写 `redacted`。

## 稳定时刻定义（生效）

截图前统一（`common/evidence.py` 的 `capture(..., stable=True)` 已实现）：

- `page.wait_for_load_state("networkidle")`
- `animations="disabled"`、`caret="hide"`
- 固定视口（记录进基线元数据 `viewport`）
- 记录浏览器/驱动版本（`driver`）与 `stable_at` 字符串

## 首版基线：人确认，不由 AI 转正（设计）

`BaselineStore.save_candidate()` 只写候选，`confirmed_by=None`。用例在基线缺失或未确认时走 `xfail`，不报 PASS。转正须由人执行（显式 reviewer，禁止 AI 自签）；`confirm()` 校验基线文件哈希未漂移，防止"先出证据后改代码"。

## 容差阈值（两级，设计）

| 阈值 | 默认值 | 含义 |
|---|---|---|
| `pixel_threshold` | 0.2 | 单像素 YIQ 感知色差上限，对齐 Playwright `toHaveScreenshot` 默认 |
| `max_diff_ratio` | 0.0 | 整图超阈像素比例上限；设为 0 表示要求逐像素一致（最严） |

两级**都要命中**才判视觉等价。超阈值 = fail，不重试碰运气。容差取值须人审固化进基线元数据。

## 漂移处置分岔（设计）

| 分类 | 条件 | 动作 |
|---|---|---|
| `no_drift` | 视觉等价 | 无需处理 |
| `code_regression` | 有差异且无人审工单 | **修代码**，禁止改基线 |
| `intentional_ui_change` | 有差异 + `SDP_UI_CHANGE_TICKET` + 人审 | 人审后更新基线，附新旧对比与理由 |

禁止把更新基线当修测试的捷径。

## V05 治理层：受保护路径与评审绑 commit（设计）

- `protectedPaths`：清单存在且覆盖基线目录；
- `commitBinding`：评审记录绑定当前 git HEAD，**推新提交即作废**（Gerrit Verified 语义）；
- reviewer 必须显式传入，`ai`/`agent`/`auto` 等自签被拒。

评审绑定与 `BaselineStore.confirm()` 是两道独立闸门：前者绑 commit（代码没变），后者绑基线哈希（基线没变）。任一漂移都使判卷失效。
