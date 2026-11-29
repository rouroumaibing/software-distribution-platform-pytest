# 测试质量工程：属性 / 变异 / flaky

这三项按 ROI 分层，不追求"全上"。设计依据写在正文，避免后来者照搬被推翻的做法。

## 一、属性测试（已接入，低成本高收益）

- 库：`hypothesis`，生成器由库提供，**不由被测方编写**，避免作者 bias。
- 覆盖 `common/verification_gate.py`、`common/visual_baseline.py` 的纯逻辑。
- 四模式（蓝图 §4.4）：equivalence（identical ≡ visually_equal）、idempotence（谓词重复调用一致）、invariant（失败计数非负、escalate 单调）、round-trip（三档 mode 经 should_block 解读一致）。
- 反例由 hypothesis database 持久化并重放；本地 100 examples，CI 可提高上限。

## 二、变异探针（报告 finding，不做分数门禁）

`common/mutation_probe.py` 仅对**改动行**生成保守变异（翻转 `==`/`and`/`True` 等），输出 `mutation-findings.json` 供人审。

**为什么不建 mutation score 硬门禁**：Google TSE 2022（DOI 10.1109/TSE.2021.3107634）在 76 万 code change 上发现 85% 的 mutant 无产出，采用 transitive suppression 后才降到 11%；强推高分会产生 change-detector 脆弱测试。因此这里只报告存活变异，不设阈值卡构建。

## 三、Flaky 治理（静态门，不把 flaky 当删除理由）

`common/flaky_guard.py` 扫描测试路径，命中即阻断：

- `time.sleep(` / `wait_for_timeout(` —— 固定睡眠，应改为等具体信号；
- `pytest.mark.flaky` / `rerunfailures` / `--reruns` —— 重跑到绿。

豁免必须带**书面理由**（行内 `flaky-guard-allow: <理由>` 或 allowlist 带非空理由），空理由不生效。

**为什么不用 rerun**：Google Testing Blog 2021 明确"不要加任意延迟"；Luo 2014 发现 24% 的 flaky 修复 commit 同时改了被测代码，其中 94% 修的是真 bug；Meta ASE'24 显示被标 flaky 的测试揭示 >1/3 回归。flaky 是信号，删除只在该命题已被其他手段覆盖且书面记录时成立。

## 四、一键运行

```bash
pytest api/test_properties.py api/test_mutation_probe_unit.py api/test_flaky_guard.py
```

均为纯逻辑，无浏览器/后端依赖，可每次提交运行。
