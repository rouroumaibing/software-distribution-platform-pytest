# PARALLEL-EXECUTION — 测试分片并行契约

> **性质**：执行约定（PERFORMANCE-100X P-4 落地）。基线 = 全量串行；本文定义何时可并行、何时禁止。

## 1. 按套件分片规则

| 套件 | 目录 | 并行策略 | 原因 |
| --- | --- | --- | --- |
| api | `TestCase/api/` | `pytest TestCase/api -n auto --dist loadgroup` | 用例间无共享集群状态（各自取 token、各自建资源、teardown 自清）；`xdist_group` 标记同组用例落到同一 worker |
| ui | `TestCase/ui/` | `pytest TestCase/ui -n auto --dist loadgroup` | 每个用例独立 Playwright browser context；`xdist_group` 用于共享登录会话/基线的用例组 |
| ssh | `TestCase/ssh/` | **禁止并行**，恒串行 | 部署用例独占集群状态（clean→部署→断言→清理），并行即互踩；未来若出现只读巡检类 ssh 用例，另立 marker 再议 |

## 2. 命令速查

```bash
# api 套件分片（用例填充后）
pytest TestCase/api -n auto --dist loadgroup

# ui 套件分片
pytest TestCase/ui -n auto --dist loadgroup

# ssh 套件：串行（无 -n）
pytest TestCase/ssh

# 全量入口保持串行（现状不变）
pytest
```

## 3. 约束

- `xdist_group` 是**亲和分组**标记不是并行开关：ssh 套件禁止用它凑并行。
- 并行前 ruff→collect→配置冒烟门禁不变；collect 在 `-n` 下等价于 `pytest --collect-only`，不派 worker。
- 分片数 = worker 数 = CPU 核数（`-n auto`）；云上跑建议显式 `-n 4` 起，先验证远端限流再放大。
- session 级 fixture 若引入共享文件/远端状态，必须挂 `xdist_group` 或改为 worker 级——上并行前逐个核对 conftest。
