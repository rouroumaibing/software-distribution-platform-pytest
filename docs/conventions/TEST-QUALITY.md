# 测试质量工程：属性 / 变异 / flaky（设计备忘，未实施）

> **状态：未实施。** 本文记录三项质量工程的设计依据与取舍理由，供将来接入时参考。
> 文中提到的 `common/` 模块与测试文件**当前不存在于仓库**；曾有过同名实现，但从未被任何
> 测试、CI 或脚本 import，已于 #11 删除以免误导。接入时按下文设计重建，并把本声明改为
> 实际入口。

三项按 ROI 分层，不追求"全上"。设计依据写在正文，避免后来者照搬被推翻的做法。

## 一、属性测试（设计）

- 库：`hypothesis`，生成器由库提供，**不由被测方编写**，避免作者 bias。
- 目标是被测纯逻辑（判据谓词、证据门判定），不涉及浏览器/后端。
- 四模式（蓝图 §4.4）：equivalence（identical ≡ visually_equal）、idempotence（谓词重复调用一致）、invariant（失败计数非负、escalate 单调）、round-trip（三档 mode 经判定函数解读一致）。
- 反例由 hypothesis database 持久化并重放；本地 100 examples，CI 可提高上限。

## 二、变异探针（设计：报告 finding，不做分数门禁）

设计形态：仅对**改动行**生成保守变异（翻转 `==`/`and`/`True` 等），输出 `mutation-findings.json` 供人审。

**为什么不建 mutation score 硬门禁**：Google TSE 2022（DOI 10.1109/TSE.2021.3107634）在 76 万 code change 上发现 85% 的 mutant 无产出，采用 transitive suppression 后才降到 11%；强推高分会产生 change-detector 脆弱测试。因此设计上只报告存活变异，不设阈值卡构建。

## 三、Flaky 治理（设计：静态门，不把 flaky 当删除理由）

设计形态：扫描测试路径，命中即阻断——

- `time.sleep(` / `wait_for_timeout(` —— 固定睡眠，应改为等具体信号；
- `pytest.mark.flaky` / `rerunfailures` / `--reruns` —— 重跑到绿。

豁免必须带**书面理由**（行内 `flaky-guard-allow: <理由>` 或 allowlist 带非空理由），空理由不生效。

**为什么不用 rerun**：Google Testing Blog 2021 明确"不要加任意延迟"；Luo 2014 发现 24% 的 flaky 修复 commit 同时改了被测代码，其中 94% 修的是真 bug；Meta ASE'24 显示被标 flaky 的测试揭示 >1/3 回归。flaky 是信号，删除只在该命题已被其他手段覆盖且书面记录时成立。

## 四、当前实际生效的质量手段

在上述设计落地之前，仓库实际依赖的是：

- `pytest` 原生断言与 fixture（无 rerun 插件）；
- `common/evidence.py` / `common/evidence_gate.py` 的证据落盘与判据哈希绑定（见 `EVIDENCE-GATE.md`）；
- `.venv/bin/python -m pytest` 本地全量运行。

接入任一设计项时，请同步更新本节与上文状态声明。
