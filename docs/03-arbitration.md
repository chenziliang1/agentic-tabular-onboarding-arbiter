# 仲裁

## 仲裁 Agent 拿到什么

- 提示词里: 全部目标字段的声明, 规则, 文件清单, 以及代码编写的 `briefing.md`.
- 通过工具: `list_files`, `read_files` 读 dossier; `run_sql`, `get_column_values`, `probe_field`, `compare_columns` 回到源数据核实.

它**不会**在提示词里直接收到 subagent 的分析内容, 必须自己去读.

## Briefing

代码汇总所有 `analysis.json`, 指出需要通盘考虑的地方, 不给结论:

- 每个字段: 推荐列, 置信度, 状态.
- 多个字段抢同一列; 没有字段认领的源列.
- 提到了不存在的列; subagent 失败.

Briefing 直接进入提示词, 所以只包含代码算出的值和固定词汇. 列名来自用户上传的表头, 一律写成单行 JSON 字符串, 防止表头伪造出一行 "代码已核实". Agent 写的文字不进 briefing.

## 关卡 (代码)

总原则: **仲裁与 subagent 的答案不一致, 默认就要问人. 只有代码能从数据证实时才放行.** 关卡只追加 issue, 从不修改或删除仲裁给出的映射, 后面的 Plan 校验因此仍能检查它.

先把每个 subagent 的分析归一成一个立场:

| 立场 | 条件 |
| --- | --- |
| 明确 | 没有 issue, 且置信度达到该字段的复核阈值 (包括 "optional 字段没有对应列") |
| 歧义 | 报了 `ambiguous`, 或置信度低于阈值 |
| 其他 issue | `no_candidate`, `bad_values`, `duplicate_identifier`, `other` |
| 缺失 | subagent 失败, 或仲裁没有读它的分析 |

再看仲裁给的列:

| 裁定 | 条件 |
| --- | --- |
| `agreed` | 立场明确, 仲裁给出同一列 |
| `confirmed_by_code` | 不一致或有歧义, 但仲裁选的列是全表**唯一**一个与字段声明的名字完全匹配的列, 且解析率达标 |
| `reallocated` | subagent 要的列**确实属于**另一个字段, 仲裁改用它列出的备选列 (optional 字段也可以改为没有列) |
| `settled_by_elimination` | 有歧义, 但其余每个候选列都**确实属于**别的字段 |
| `escalated` | 以上都不满足, 转为 issue 交给人 |
| `asked` | 仲裁自己提出了 issue |

"确实属于" 的意思是: 那个字段自己的 subagent 明确推荐了这一列, 或代码证实了它. 两个都拿不准的字段不能互相作证, 否则就是抛硬币.

`other` 和 "缺失" 永远转 issue: 代码没有办法证实.

### 可核实的说法由代码核实

`bad_values` 和 `duplicate_identifier` 是关于数据的事实, 代码能算. 仲裁若提出这两种 issue 而数据不支持 (解析率其实达标), 则改为映射, 交给 Plan 校验. 真的重复或真的解析率不足时, Plan 校验会重新提出来.

### 仲裁失败

仲裁崩溃或没给出答案时, `decision.json` 的 `status` 是 `failed`, 结果停在 needs_review.

之后走与单 Agent 模式相同的 Plan 校验: 列复用, 置信度阈值, 平局, 解析率, 主键重复.
