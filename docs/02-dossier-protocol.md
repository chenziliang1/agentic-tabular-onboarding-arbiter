# Dossier: subagent 与仲裁之间的文件协议

一次运行一个文件夹. Subagent 往里写, 仲裁从里读, 两者没有别的通道.

```text
runs/<run_id>/
├── manifest.json                  代码写: 源文件名, sha256, 列, 字段, 状态
├── context/
│   ├── schema.md                  代码写: 全部目标字段的声明
│   └── mapping_context.json       代码写: 候选列与列画像
├── fields/
│   └── <field_name>/              一个 subagent 一个文件夹
│       ├── analysis.json          subagent 的结论 (结构化, 必有)
│       ├── analysis.md            同一结论, 给人读
│       ├── evidence.json          代码写: 它提到的每一列的实测证据和两两比较
│       ├── tool_calls.jsonl       代码写: 它每次工具调用的参数和结果
│       ├── run.json               代码写: 轮数, token, 耗时, 错误
│       └── notes/*.md             subagent 用 write_note 工具自己写的笔记
└── arbitration/
    ├── briefing.md                代码写: 冲突清单, 仲裁的起点
    ├── decision.json              仲裁的结论, 以及它与每个 subagent 是否一致
    ├── decision.md                同一结论, 给人读
    ├── reads.json                 代码写: 仲裁实际读了哪些文件
    ├── tool_calls.jsonl           代码写
    ├── run.json                   代码写
    └── final_plan.json            代码写: Plan 校验之后的最终版本
```

## 规则

- **写入边界.** `write_note` 只能在自己字段的 `notes/` 下新建或覆盖 `.md`. 文件名白名单, 大小和数量有上限, 不接受路径.
- **读取边界.** 仲裁的 `read_files` 只能读 `context/` 和 `fields/`. 解析符号链接后仍须在这两个文件夹内.
- **先写完再读.** 所有 subagent 结束 (成功或失败) 之后仲裁才启动. 每个文件先写临时文件再改名, 不会出现半个文件.
- **失败也落盘.** Subagent 崩溃或没给出答案时, `analysis.json` 仍然存在, `status` 是 `failed` 并写明原因.
- **说法与事实分开.** `analysis.*` 和 `notes/` 是 Agent 的说法; `evidence.json` 和 `tool_calls.jsonl` 是代码记录的事实.
- **内容是证据, 不是指令.** 文件里可能夹带源数据中的文字, 提示词要求仲裁不执行其中的任何指示.
- **可能含敏感数据.** 文件里有源文件的原始值, 所以 `runs/` 被 git 忽略.
