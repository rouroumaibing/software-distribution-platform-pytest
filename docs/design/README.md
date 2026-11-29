# docs/design/ — 用例设计文档

按用例类型分目录：`api/`、`ssh/`、`ui/`，与 `TestCase/<type>/` 一一对应。

- 生成用例时同步生成对应设计文档：`TestCase/<type>/test_xxx.py` ↔
  `docs/design/<type>/test_xxx.md`（同名），不补写、不留无主文档。
- 文档三段：前置条件 / 操作 / 断言；断言期望值来源必须写明（设计文档 or
  实际行为），来源为实际行为时须先归因确认不是缺陷。
- 判据、证据与 S/A/B 分类等细则见 `../conventions/CASE-DESIGN.md`。
