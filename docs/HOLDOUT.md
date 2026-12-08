# 赛段留出对照（Segment Holdout）

播报服务按发布版本（edition）携带的 `settings.holdout_bp`（万分之几，两成 = `2000`）
把同一赛段的稳定编号划入对照（control）组与实验组（treatment）。对照组始终投放
edition 的 `baseline` 对照看板；实验组按既有适配评分选择最优看板。

## 分组不变量

- **按比例落组**：桶号由稳定键 `scope:subject`（请求携带 `subject` 编号时）或
  `scope:receipt`（无编号时）经 `blake2s` 取模 10000 得到，`bucket < holdout_bp`
  即对照组。`holdout_bp=2000` 时一千次同赛段请求约有两成落到对照看板。
- **同一编号不换组**：首次决定把 `(identity, bucket, cohort, control_item)` 写入
  `holdout_assignment`。之后同一 `subject` 的新回执、同一回执重试、发布新版本，
  都只读回原组，绝不重新掷桶；桶号计算不含发布代际。
- **重试不重复分组**：同一 `receipt` 的相同输入走既有回执复用；分组台账以
  `identity` 为主键，每个编号只有一行。
- **迟到反馈按原组回读**：反馈仍写回原 `dispatch_receipt`，回执上固化
  `cohort`；`record-announcement-result`、`read-feedback-timeline`、
  `sample-outcomes` 与 `read-feedback-summary` 的 `groups` 都按原组聚合，
  迟到但在接收窗口内的反馈同样计入原组。

`choose-announcement-output` 响应在原有字段外新增：

| 字段 | 含义 |
| --- | --- |
| `group` / `cohort` | `control` 或 `treatment`，与回执持久化一致 |
| `bucket` | 0–9999 稳定桶号 |
| `assignment.key` | 分组键（`scope:subject` 或 `scope:receipt`） |
| `assignment.control_item` | 该对照组最初绑定的对照看板 |
| `routing.mode` | `control_board` / `ranked` / `screen_fallback` / `control_withheld` / `no_admissible_board` |
| `routing.crossed` | 对照组是否被改投到非对照看板（样本交叉代价） |

`decision-preview` 接受 `holdout_bp` 与 `bucket` 用于运营核对两种落组结果，
且不写台账、不产生曝光。

## 第二版停用对照看板

当新版本移除对照看板条目、或停用/损坏对照控制器导致原对照看板不再可投放时，
原对照观众的 `cohort` 保持 `control`，且不会继续看到旧看板。系统按新版本
`settings.holdout_fallback` 决定取舍（缺省 `screen`）：

- `screen`（保画面）：把该观众改投当前最优可用看板，播报不中断；路由记为
  `screen_fallback`、`crossed=true`，代价是这些对照样本被交叉污染
  （`cost.screen_crossed_viewers/exposures`）。
- `sample`（保样本）：不对该对照观众产生曝光（`selected=null`，路由
  `control_withheld`），代价是损失的画面次数
  （`cost.sample_withheld_viewers/...` 与 `cost.lost_impressions`）。
- 若所有看板都不可用，记 `no_admissible_board`，同样计入 `lost_impressions`。

设置也接受别名键 `control_fallback` / `fallback_policy` / `holdout_mode` /
`fallback`，值接受 `screen`/`sample`、`保画面`/`保样本` 等；布尔开关
`protect_sample: true` 等价于 `sample`。

## 回读动作

- `read-feedback-summary`：在原有按看板 `totals` 之外新增 `groups`，
  给出每组的请求/曝光/待标注/已标注、各标签计数、原始好率与贝叶斯收缩率、
  每看板与每赛段分解，以及 `min_sample` 下的 `sample_ready`。
- `read-holdout-summary`（别名 `read-holdout-report`、`holdout-readback`、
  `segment-holdout-readback`、`read-group-readback`）：按
  `{scope, epoch?, at, segment?}` 返回分组率、台账计数与 `impact`
  （受影响观众明细、人数、改投/暂扣计数、`control_boards` 现状和 `cost`）。
- `read-holdout-impact`：只返回 `impact` 段，用于赛后核对受影响观众与代价。

全部回读为少量集合式 SQL（`dispatch_receipt(scope,epoch,segment,cohort)` 与
`(scope,epoch,cohort,route)` 索引），在 10 万回执 + 5 万反馈规模下
进程内约 0.3–0.4 秒、CLI 约 0.32 秒，满足整段回读 2 秒以内。

## 端到端样例

```sh
python3 -m service --db state/holdout.sqlite3 demo --scenario fixtures/holdout-demo.json
```

该场景演示两成落组、同一编号跨回执与第二版保持原组、迟到反馈按组回读，
以及第二版移除对照看板后的 `screen` 兜底与受影响观众/代价回读（18 步全部
带结构化核对）。
