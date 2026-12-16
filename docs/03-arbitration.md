# 仲裁

## 仲裁 Agent 拿到什么

- 提示词里: 全部目标字段的声明, 校验规则, 文件清单, 以及代码编写的 `briefing.md`.
- 通过工具: `list_files`, `read_files` 读 dossier; `run_sql`, `get_column_values`, `probe_field`, `compare_columns` 回到源数据核实.

它**不会**在提示词里直接收到 subagent 的分析内容, 必须自己去读.

## Briefing

代码汇总所有 `analysis.json`, 指出需要通盘考虑的地方, 不给结论:

- 每个字段: 推荐列, 备选列, 置信度, 是否有异议.
- 多个字段抢同一列.
- 没有字段认领的源列.
- 提到了不存在的列, 或 subagent 失败.

## 仲裁之后的关卡 (代码)

| 检查 | 不通过时 |
| --- | --- |
| 读完了每个字段的 `analysis.json` | 点名要求补读并重新回答; 仍不读, 该字段转 issue |
| 每个字段都有成功的独立分析 | 该字段转 issue |
| subagent 报了 `ambiguous`, 仲裁却选了其中一列 | 只有其余候选列都已被别的字段使用, 才算消除歧义; 否则转 issue |
| subagent 认为没有合适的列或明确否决了某列, 仲裁却选了它 | 转 issue |
| subagent 报了 `other`, 仲裁却直接映射 | 代码无法证实, 转 issue |

`bad_values` 和 `duplicate_identifier` 不在表里: 这两种说法代码能直接从数据算出真假, 由后面的 Plan 校验处理.

之后走与单 Agent 模式相同的 Plan 校验: 列复用, 置信度阈值, 平局, 解析率, 主键重复.
