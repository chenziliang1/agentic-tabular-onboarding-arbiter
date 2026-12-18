# 架构

```mermaid
flowchart TD
    file[源文件] --> raw[Raw Table<br/>全字符串]
    schema[Target Schema] --> ctx
    raw --> ctx[Mapping Context<br/>代码算出的候选列与列画像]
    ctx --> f1[Subagent: order_id]
    ctx --> f2[Subagent: 一组日期字段]
    ctx --> f3[Subagent: ...]
    f1 -->|写文件| d[(Dossier<br/>runs/&lt;run_id&gt;/)]
    f2 -->|写文件| d
    f3 -->|写文件| d
    d -->|读文件| arb[Arbiter Agent]
    arb --> gate[仲裁关卡<br/>代码检查]
    gate --> val[Plan 校验<br/>代码检查]
    val -->|无 issue| exec[Executor]
    val -->|有 issue| review[needs_review]
    review -->|人确认缺必填字段| rejected[rejected]
```

总原则: **LLM 判断, 确定性代码执行.** 方框里只有 Subagent 和 Arbiter 调用 LLM.

## 为什么拆成 subagent 加仲裁

决定列对应是一个全局分配问题: 一列给了这个字段, 就不能再给那个字段. 只拆开不协调会出错, 所以把两件事分给两种角色:

| 角色 | 擅长 | 看到什么 |
| --- | --- | --- |
| Field Subagent, 每个目标列或每组相关目标列一个 | 深入: 只研究自己的字段, 把每个可能的源列查透 | 自己字段的完整声明, 这些字段的候选列, 其余源列的名字和三个值, 其他字段的一句话说明 |
| Arbiter, 整张表一个 | 通盘: 谁和谁抢同一列, 谁的说法站不住 | 所有 subagent 写下的文件, 代码算出的冲突清单, 只读查询工具 |

两者之间只通过文件交接, 见 [`02-dossier-protocol.md`](02-dossier-protocol.md).

### 按业务相关性分组

有些字段单独看永远分不清: 哪个日期是下单, 哪个是发货, 要放在一起比. 这样的字段在 `FieldAgentConfig.groups` 里声明成一组, 由一个 subagent 一起研究, 每个字段仍然各交一份报告. 分组由人按业务声明, 不由代码猜; 写错字段名, 或一个字段进了两组, 还没调用模型就会报错.

一组字段的结论出自同一个 Agent, 所以它们互相印证只算一种意见. Briefing 会告诉仲裁哪些字段是一起研究的.

### 每个 subagent 只拿自己的候选列

提示词里只有自己字段的候选列画像, 其他列只给名字和最多三个值, 需要时用工具去看. 在 `tool_rentals` 的第一个文件上 (60 列, 22 个字段, 不分组), 22 个 subagent 的输入一共约 58 万字符; 每个都拿完整的上下文的话, 是 543 万.

## 代码怎么排候选列

对每个目标字段, 代码把每一列归为三档:

| 档 | 条件 | 怎么处理 |
| --- | --- | --- |
| compatible | 几乎所有值都能解析成这个字段的类型 | 进候选名单, 最多 7 个. 排名并列时不按文件里的先后硬切, 最多再留 8 个. 再放不下的也不丢, 在 `further` 里列出名字. 金额字段先排带小数点的列, 但只决定先后, 名单有空位时纯整数的列照样进 |
| partial, 存疑 | 能解析的不够多, 但至少有 20% | 排在后面, 最多 3 个, 再多的列在 `further` 的最后. 只能作为 "值有问题" 交给人, 不能直接映射 |
| incompatible | 空列, 或几乎都解析不了 | 不列 |

列名说明不了什么的时候, 看值的写法: 金额字段先排带小数点, 币种或单位的列, 再排纯整数的列, 因为合同号也能当数字读; 短文本字段把整句话的列排在最后.

日期和数字的候选列附带解析后的最小值, 最大值, 和几个 "原始值 → 解析结果" 的例子, 让 Agent 看到代码把值读成了什么.

**长文本** (`is_long_text=True`) 任何列都能解析, 解析率说明不了问题, 所以按长度的中位数排, 长的在前, 并给出更长的样本. 长的列最多再多留 8 个. 是描述问题还是记录处理, 要 Agent 读了才知道. 这一步代码检查不了, 见 [实测](04-evaluation.md#代码检查拦不住什么).

## 两种 Mapping Step

| 模式 | 说明 |
| --- | --- |
| `single` | 一个 Agent 决定全部字段. 作为对照基线保留 |
| `arbitrated` (默认) | 每个字段或每组字段一个 subagent, 落盘, 仲裁 |

两者返回同样的 `MappingPlan`, 后面的校验, 执行, 报告完全共用.

## 原则

1. LLM 只回答 "每个目标字段来自哪个源列", 不碰单元格.
2. Subagent 唯一能写的地方是自己的文件夹; 源数据对所有 Agent 只读.
3. Subagent 之间互相看不见, 保证分析是独立的.
4. 仲裁 Agent 只能从磁盘拿到分析. 没落盘的东西等于没说.
5. Agent 的说法和代码算出的事实分开存放, 仲裁时可以对照.
6. 拿不准就停下来问人. 两个 Agent 意见矛盾, 而代码又证实不了任何一方时, 也算拿不准.
7. 正确性不依赖 Agent 听话: 是否读完了文件, 是否无视了异议, 都由代码检查.

## 代码在哪里

| 模块 (`onboarding_arbiter/core/`) | 职责 |
| --- | --- |
| `parsers`, `field_spec`, `read_table` | 目标字段的声明与解析, 读文件 |
| `notation`, `header_words` | 列名和别的列对数字的说明 (单位, 倍数, 币种), 以及有两种读法的日期和数字. 列名的词表分语言放在 `header_words`: 英文, 中文, 德语, 荷兰语, 法语, 意大利语, 西班牙语, 葡萄牙语, 日语, 韩语 |
| `reading` | 人用 `--read` 说的日期和数字写法, 转成解析器的设置 |
| `confirmation` | 人决定之后从保存的方案接着跑, 不调用模型 |
| `workspace`, `candidates` | 只读 SQL, 候选列排序与列对比 |
| `agent` | 单 Agent 模式, 以及所有 Agent 共用的工具和设置 |
| `dossier` | 运行文件夹: subagent 的写入器, 仲裁的阅读台 |
| `field_agent` | 每个字段或每组字段一个 subagent, 并行执行 |
| `arbiter` | briefing, 仲裁 Agent, 写下决定 |
| `gate` | 对照分析与数据检查仲裁的决定 |
| `pipeline` | 入口 `onboard()` |
| `mapping_plan`, `plan_validation`, `executor` | 方案, 校验, 执行 |
| `report`, `sender_note`, `evaluation` | 报告, 被拒的行 (`.rejected.xlsx`, Excel 装不下时 `.rejected.csv`), 给数据方的说明, 打分 |
| `baselines` | 打分时用来对照的简单做法 |

模型在 `onboarding_arbiter/models/` 里, 框架本身接受任何 Strands 模型:

| 模块 | 职责 |
| --- | --- |
| `claude_api` | 默认. 通过 Claude API 调用, 默认 Claude Sonnet 5.5, 思考深度 `medium`, 开启提示词缓存 |
| `claude_cli` | 通过本机的 `claude` 命令调用, 不需要 API 凭据 |

Agent 每一轮都会重发整段对话, 所以缓存对费用影响很大. 每次运行读到多少缓存, 记在 `run.json` 的 `cache_read_tokens`.

## 并发与失败

- Subagent 默认最多 5 个同时运行. 每个 Agent 的重试间隔加随机抖动, 避免一起撞上限流.
- 同一轮的工具调用也会并行, 所以传给 Agent 的工具必须线程安全.
- 有的模型客户端不能跨事件循环共用. 这时把 `model` 写成函数, 每个 Agent 会得到自己的一份.
- 仲裁的模型在启动 subagent 之前先建一次, 配置错误不会等到付完费才暴露.
- 自带的工具不能与内置工具重名, 否则 Strands 会悄悄替换掉内置的.
- 单个 subagent 失败会重试一次, 仍失败则它负责的字段交给人. 一组里只有某个字段的报告不能用时, 其他字段的照常使用; 几次尝试都不完整时, 整份采用可用报告最多的那一次, 不混用. 全部失败, 并且有调用异常中断 (例如没有登录), 说明模型不可用, 直接报错.
