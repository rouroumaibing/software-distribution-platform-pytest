# docs/

| 目录 | 内容 | 何时写入 |
|---|---|---|
| `conventions/` | 测试工程约定：用例设计、判据、证据门、基线、testid | 基本稳定，改约定才动 |
| `design/` | 用例设计文档，按类型分 `api/` `ssh/` `ui/` | **生成用例时同步产出**（与用例同名） |
| `reference/` | 用户指南、API 文档等（后期） | 对外交付物成型后 |

## 用例与设计文档的绑定

每个用例文件 `TestCase/<type>/test_xxx.py` 必须有对应设计文档
`docs/design/<type>/test_xxx.md`，生成用例时同步产出，不补写。文档三段：
前置条件 / 操作 / 断言（断言期望值来源必须写明：设计文档 or 实际行为）。
约定细则见 `conventions/CASE-DESIGN.md`。
