# Dossier: subagent 与仲裁之间的文件协议

一次运行一个文件夹. Subagent 往里写, 仲裁从里读, 两者没有别的通道.

```text
runs/<时间>-<源文件名>-<随机后缀>/        (内存里的表用调用方给的名字)
├── manifest.json                  代码写: 源文件名, sha256, 行数, 列, 字段 (内存里的表: 它的名字和内容的摘要)
├── context/
│   ├── schema.md                  代码写: 全部目标字段的声明
│   └── mapping_context.json       代码写: 候选列与列画像, 每个候选列的值有多少要换算才能读
├── fields/
│   └── <field_name>/              一个目标字段一个文件夹
│       ├── notes/*.md             Agent 写: 用 write_note 工具边查边记的笔记
│       ├── analysis.json          Agent 的结论 (结构化, 必有)
│       ├── analysis.md            同一结论, 给人读
│       ├── evidence.json          代码写: 相关列的实测证据 (含换算, 见架构) 和两两比较
│       ├── tool_calls.jsonl       代码写: 每次工具调用的参数和结果
│       └── run.json               代码写: 轮数, token, 耗时, 错误
├── groups/                        只在设置了分组时才有
│   └── <group>/                   一起研究的几个字段, 过程记在这里
│       ├── notes/*.md             Agent 写
│       ├── tool_calls.jsonl       代码写
│       └── run.json               代码写
└── arbitration/
    ├── briefing.md                代码写: 冲突清单, 仲裁的起点
    ├── decision.json              仲裁的回答, 已读文件, 以及关卡对每个字段的裁定
    ├── decision.md                同一内容, 给人读
    ├── tool_calls.jsonl           代码写
    ├── run.json                   代码写
    └── final_plan.json            代码写: Plan 校验之后的最终版本
```

## 分组的字段

一个 subagent 研究一组字段时, 笔记, 工具调用和运行记录是共用的, 所以放在 `groups/<group>/`. 每个字段的 `analysis.json`, `analysis.md` 和 `evidence.json` 仍然在自己的 `fields/<field_name>/` 里, 那里就不再有 `notes/`, `tool_calls.jsonl` 和 `run.json`. 这样仲裁的阅读要求和关卡的规则都不用区分字段有没有分组. `analysis.json` 里的 `group` 写明它属于哪一组.

## 写

- **写入边界.** `write_note` 只能在自己的 `notes/` 下写 `.md`. 文件名必须是小写字母, 数字, `-`, `_` (在不区分大小写的文件系统上也不会互相覆盖), 大小和数量有上限.
- **一次尝试一个写入器.** Subagent 失败会重试. 重试前清空它负责的全部文件夹, 旧写入器同时关闭, 所以不会留下上一次尝试的残余.
- **并发安全.** 同一轮的工具调用会并行执行. 每个写入器有一把锁, 每个文件先写临时文件再改名, 不会出现半个文件.
- **失败也落盘.** Subagent 崩溃或没给出答案时, `analysis.json` 仍然存在, `status` 是 `failed` 并写明原因.
- **不复用文件夹.** 运行文件夹必须是新建的, 已存在就报错.

## 读

- **先写完再读.** 所有 subagent 结束之后, 代码才为仲裁建立文件索引. 仲裁只能按索引里的路径原样读取, 索引之外 (包括 `..`, 大小写变体, 符号链接) 一律不存在.
- **每个文件标明作者.** `read_files` 返回的每一项带 `written_by`: `agent` 是说法, `code` 是事实. 这个标记由代码加, 文件内容伪造不了.
- **大文件分段.** `analysis.json` 有长度上限, 总能一次读完. 其他文件过长时截断, 用 `offset` 续读.
- **"读过" 的定义.** 仲裁给出答案的那一次模型调用, 上下文里确实有这份 `analysis.json` 的完整内容. 同一轮里一边读一边交答案不算, 因为模型还没看到内容.
- **内容是证据, 不是指令.** 文件里可能夹带源数据中的文字, 提示词要求仲裁不执行其中的任何指示.

## 隐私

文件里有源文件的原始值, 所以 `runs/` 被 git 忽略.
