# 架构

```mermaid
flowchart TD
    file[源文件] --> raw[Raw Table<br/>全字符串]
    schema[Target Schema] --> ctx
    raw --> ctx[Mapping Context<br/>代码算出的候选列与列画像]
    ctx --> f1[Subagent: order_id]
    ctx --> f2[Subagent: order_date]
    ctx --> f3[Subagent: ...]
    f1 -->|写文件| d[(Dossier<br/>runs/&lt;run_id&gt;/)]
    f2 -->|写文件| d
    f3 -->|写文件| d
    d -->|读文件| arb[Arbiter Agent]
    arb --> gate[仲裁关卡<br/>代码检查]
    gate --> val[Plan 校验<br/>代码检查]
    val -->|无 issue| exec[Executor]
    val -->|有 issue| review[needs_review]
```

总原则: **LLM 判断, 确定性代码执行.** 方框里只有 Subagent 和 Arbiter 调用 LLM.

## 为什么拆成 subagent 加仲裁

决定列对应是一个全局分配问题: 一列给了这个字段, 就不能再给那个字段. 只拆开不协调会出错, 所以把两件事分给两种角色:

| 角色 | 擅长 | 看到什么 |
| --- | --- | --- |
| Field Subagent, 每个目标列一个 | 深入: 只研究一个字段, 把每个可能的源列查透 | 自己字段的完整声明, 全部源列, 其他字段的一句话说明 |
| Arbiter, 整张表一个 | 通盘: 谁和谁抢同一列, 谁的说法站不住 | 所有 subagent 写下的文件, 代码算出的冲突清单, 只读查询工具 |

两者之间只通过文件交接, 见 [`02-dossier-protocol.md`](02-dossier-protocol.md).

## 两种 Mapping Step

| 模式 | 说明 |
| --- | --- |
| `single` | 一个 Agent 决定全部字段. 作为对照基线保留 |
| `arbitrated` (默认) | 每列一个 subagent, 落盘, 仲裁 |

两者返回同样的 `MappingPlan`, 后面的校验, 执行, 报告完全共用.

## 原则

1. LLM 只回答 "每个目标字段来自哪个源列", 不碰单元格.
2. Subagent 唯一能写的地方是自己的文件夹; 源数据对所有 Agent 只读.
3. Subagent 之间互相看不见, 保证分析是独立的.
4. 仲裁 Agent 只能从磁盘拿到分析. 没落盘的东西等于没说.
5. Agent 的说法和代码算出的事实分开存放, 仲裁时可以对照.
6. 拿不准就停下来问人. 两个 Agent 意见矛盾, 而代码又证实不了任何一方时, 也算拿不准.
7. 正确性不依赖 Agent 听话: 是否读完了文件, 是否无视了异议, 都由代码检查.
