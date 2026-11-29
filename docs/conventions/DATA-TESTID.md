# data-testid 约定

## 原则

选择器只在页面对象层出现一次。业务用例不得直接写 CSS 类、中文文案或 DOM 结构。

命名格式：

```
<page-or-domain>-<region>-<element>-<action>
```

示例：

```
palette-trigger
palette-input
palette-result
pipeline-create-trigger
pipeline-name-input
pipeline-create-submit
runs-view-tab
runs-pagination-next
error-page-403
```

## 现状

console 仓库当前没有 `data-testid`。页面对象层先用现有稳定锚点过渡：

- 命令面板：`role=dialog[aria-label="全局搜索"]`、`input.cp-input`、`.cp-row[data-active="true"]`
- 顶栏搜索：`button.search[title="全局搜索（⌘K）"]`
- 深链与守卫：URL 断言为主，辅以 `.tabs > .tab` 文本
- 建流水线：按钮文本、placeholder、提交按钮文本

这些选择器集中在 `ui/pages/`，文案改版只改页面对象。

## 过渡期纪律

- **分层**：业务用例只调用页面对象的动作/观测方法，不得直接写 CSS 类、中文文案或
  DOM 结构；选择器字面量只出现在 `ui/pages/` 的类常量区，同类元素不得在多个方法
  里重复字面量。
- **定位优先级**：role / aria-label（语义）→ 可见文本 → CSS 类兜底。若某元素同时
  有语义锚点与 CSS 类，优先语义锚点，降低样式改名带来的破坏面。
- **等待纪律**：页面就绪用 Playwright 信号（`wait_for_url` / `expect_response` /
  `wait_for_function` / `locator.wait_for(state="visible")`），禁止 `wait_for_timeout`
  固定睡眠。负向断言（如"没跳登录页"）必须挂一个正向同步信号，否则 `wait_for_url`
  会因 URL 已匹配立即返回而假绿。
- **脆弱点登记**：改版高风险锚点集中在
  `MainLayout.SEARCH_BUTTON`、`CommandPalette.DIALOG/INPUT/ROW`、
  `RunCenter.VIEW_TAB/PHASE_BUTTON/PAGER_BUTTON`、`PipelinesTab.CREATE_TRIGGER_TEXT`。
  前端补 `data-testid` 后按下方优先级逐项替换，替换只改页面对象常量。

## 补属性优先级

需要前端配合时，按此顺序补最小集合：

1. `palette-trigger` / `palette-input` / `palette-result` / `palette-state`
2. `pipeline-create-trigger` / `pipeline-name-input` / `pipeline-create-submit`
3. `runs-view-tab` / `runs-filter` / `runs-pagination-next`
4. `component-tab`
5. `dashboard-loading` / `dashboard-empty` / `dashboard-error` / `dashboard-runs-table`
6. `error-page-403` / `error-page-404`

给 console 组件加属性属于修改用户脚本，必须单独取得授权。
