# 判据绑定与验证门禁

## 一、判据绑定（已生效，防"先出证据后改判据"）

`ContractSuite.finish()` 写入 manifest 时不只写 `"criteria": "common/criteria.py"` 路径，还写：

```json
"criteria_binding": {
  "path": "common/criteria.py",
  "sha256": "<判据文件哈希>",
  "case_count": 38,
  "suites": {"UI-B": 12, "UI-S": 10, "UI-V": 5, "UI-F": 6, "UI-P": 5}
}
```

原理同 in-toto 的 `subject[*].digest` 与 SLSA provenance：digest 按哈希纯匹配。
先出证据、后改判据（或产物）会让 digest 失配，证据不再可信。

核验：

```python
from common.evidence_gate import verify_binding, write_binding_receipt
result = verify_binding(manifest, project_root)   # verified / actualSha256 / expectedSha256
write_binding_receipt(manifest, project_root, evidence_dir)  # 落 criteria-binding.json
```

核验结果写入证据目录供人审与外部检查器独立读取，不含 verdict 字段。

## 二～四、验证门禁三档 / 拦截谓词 / 连续失败转人（设计备忘，未实施）

> **状态：未实施。** 以下三节描述的 `should_block()` / `predicate_session_actions()` /
> `FailureState` 曾有实现（`common/verification_gate.py`），但从未被任何测试或 CI import，
> 于 #11 删除。保留设计供将来接入；接入时把本声明改为实际入口。

### 设计：验证门禁三档

| 档位 | 行为 | 判定 |
|---|---|---|
| `off` | 不拦截、不记录 | 仅确认开关无害 |
| `observe` | 记录"本会被拦"的判定到 `gate-observe-report.json`，**不拦** | 误拦数、命中率 |
| `enforce` | 谓词命中时真拦 | 唯一兑现拦截的入口 |

**observe 必须落盘且被消费**——否则是静默失败（Kyverno PolicyReport 的教训）。

**迁移判据**：observe 运行满一周、误拦为零，才转 enforce。双阈值：单次严重违规立即失败、整体通过率达标才算过（Kayenta canary 语义）；"跑一次绿"不算通过。

### 设计：拦截谓词查会话内事实，不查文本戳

谓词只认会话内真实执行过且 `exit_code == 0` 的验证动作。`Verified:` 之类文本戳**不参与判定**——纯文本零密码学保护，可任意伪造（GitHub 官方明确区分 signoff 与 signed commit）。

`Verified:` 戳只是结果标记（含 `none`），谓词才是门禁判定拦不拦的依据，两套并用。

### 设计：连续失败转人

- 默认连续失败 3 次转人（对齐三仓 `max_consecutive_gate_failures: 3`）；
- **不可重试错误**（编译失败等）直接转人，按退出码区分（K8s podFailurePolicy）；
- **成功重置需稳定窗口**（默认 10 分钟）——单次 exit 0 不清零，防 redrive 式规避（Step Functions 的坑）；
- 转人后禁止继续自动重试，必须由人处理。

## 五、代码位置

| 能力 | 模块 | 状态 |
|---|---|---|
| 判据哈希绑定 | `common/evidence_gate.py` | 生效 |
| manifest 写入绑定 | `common/contract_runner.py` | 生效 |
| 三档 + 谓词 + 失败计数 | — | 未实施（见上） |

判据哈希绑定可在无浏览器、无后端环境下每次提交运行。
