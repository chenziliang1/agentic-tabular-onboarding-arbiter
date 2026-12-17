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
| 明确 | 没有 issue, 且置信度达到该字段的复核阈值. "optional 字段没有对应列" 也要达到阈值 |
| 歧义 | 报了 `ambiguous`, 或置信度低于阈值 |
| 其他 issue | `no_candidate`, `bad_values`, `duplicate_identifier`, `other` |
| 缺失 | subagent 失败, 或仲裁没有读它的分析 |

再看仲裁给的列:

| 裁定 | 条件 |
| --- | --- |
| `agreed` | 立场明确, 仲裁给出同一列 |
| `confirmed_by_code` | 不一致或有歧义, 但仲裁选的列是全表**唯一**一个与字段声明的名字完全匹配的列, 且解析率达标. 或者双方都说没有对应列, 而全表确实没有一列的值符合这个字段 |
| `reallocated` | subagent 要的列和它的其他备选列都**确实属于**别的字段, 仲裁给它剩下的那一列 (optional 字段也可以没有列) |
| `settled_by_elimination` | 有歧义, 但其余每个候选列都**确实属于**别的字段 (optional 字段也可以没有列) |
| `escalated` | 以上都不满足, 转为 issue 交给人 |
| `asked` | 仲裁自己提出了 issue |

"确实属于" 的意思是: 仲裁把这一列给了那个字段, 并且那个字段自己的 subagent 明确推荐了它, 或代码证实了它. 三条限制:

- 两个都拿不准的字段不能互相作证, 否则就是抛硬币.
- **两个 subagent 都明确要同一列时, "我很确定" 不算证据**, 因为反过来分配同样说得通. 除非代码证实, 或者得到这一列的字段没有别的选择, 反过来分配根本不成立.
- 设置允许一列供多个字段使用时, 别的字段用了它不说明任何问题, 这两种裁定都不适用.

合起来就是一条可以测试的性质: **对同一组分析, 互相矛盾的两份方案不会都被放行.** `tests/core/test_gate.py` 用随机生成的分析检验它.

`other` 和 "缺失" 永远转 issue: 代码没有办法证实.

### 可核实的说法由代码核实

`bad_values` 和 `duplicate_identifier` 是关于数据的事实, 代码能算. 仲裁若提出这两种 issue 而数据不支持 (解析率其实达标), 则改为映射, 交给 Plan 校验. 真的重复或真的解析率不足时, Plan 校验会重新提出来. 接受任意文字的字段是例外: 任何值都能解析, 代码反驳不了 "值不对" 的说法, 所以仍然问人.

### 仲裁失败

仲裁崩溃或没给出答案时, 会在同一批文件上重新开始一次对话. 仍然失败的话, `decision.json` 的 `status` 是 `failed`, 结果停在 needs_review, subagent 的文件全部保留.

之后走与单 Agent 模式相同的 Plan 校验: 列复用, 置信度阈值, 平局, 解析率, 主键重复, 字段先后与相加.

### 字段先后与相加

有些字段的值在同一行里必然有关系: 下单不晚于发货, 净额加税额等于总额. 在设置里声明:

```python
from onboarding_arbiter.api import FieldSum, OnboardingConfig, ValidationConfig

ONBOARDING_CONFIG = OnboardingConfig(
    validation=ValidationConfig(
        field_orders=[("order_date", "ship_date", "delivery_date")],
        field_sums=[FieldSum(parts=("net_amount", "tax_amount"), total="gross_amount")],
    ),
)
```

规则会写进每个 Agent 的提示词, 也由代码逐行检查. 只要有一行违反, 整个文件就停下来问人. 代码不知道是哪个字段对错了列, 所以问的是整个方案, 不是某个字段. 报告写明违反了多少行, 最多列出 20 个行号和 8 行原始数据. 一行笔误也会拦下整个文件, 改好那一行再重跑即可.

两种规则都跳过空值和解析不了的值. 写错字段名或类型时, 还没调用模型就会报错.

**先后** (`field_orders`)

- 相等不算违反. 中间的字段没有列或者为空时, 仍然比较它两边的字段.
- 日期, 时间和数字都可以用, 但同一组字段必须是同一种类型.

**相加** (`field_sums`)

- 默认允许差 0.01, 因为金额往往是逐项四舍五入的. 用 `tolerance` 修改.
- 只能用于整数和小数字段. 其中任何一个字段没有列, 就整个不检查: 缺少税额不等于税额为零.

它们只能发现违反规则的错误, 下面这些发现不了:

- 错的列恰好也符合先后, 例如把付款到期日当成送达日.
- 净额和税额对调: 加起来还是总额.
