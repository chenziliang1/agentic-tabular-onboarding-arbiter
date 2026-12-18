# 架构

```mermaid
flowchart TD
    file[源文件或内存里的 DataFrame] --> raw[Raw Table<br/>全字符串]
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
| Field Subagent, 每个目标列或每组相关目标列一个 | 深入: 只研究自己的字段, 把每个可能的源列查透 | 自己字段的完整声明, 这些字段的候选列, 其余源列的名字和三个值, 其他字段的一句话说明; 一组的 subagent 还有同一批行上各候选列的值 |
| Arbiter, 整张表一个 | 通盘: 谁和谁抢同一列, 谁的说法站不住 | 所有 subagent 写下的文件, 代码算出的冲突清单, 只读查询工具 |

两者之间只通过文件交接, 见 [`02-dossier-protocol.md`](02-dossier-protocol.md).

### 按业务相关性分组

有些字段单独看永远分不清: 哪个日期是下单, 哪个是发货, 要放在一起比. 这样的字段在 `FieldAgentConfig.groups` 里声明成一组, 由一个 subagent 一起研究, 每个字段仍然各交一份报告. 分组由人按业务声明, 不由代码猜; 写错字段名, 或一个字段进了两组, 还没调用模型就会报错.

一组字段的结论出自同一个 Agent, 所以它们互相印证只算一种意见. Briefing 会告诉仲裁哪些字段是一起研究的.

每列的样本是各自抽的行, 不带行号, 几列之间对不上. 所以一组的 subagent 还会拿到 `same_rows`: 按固定种子抽 8 行 (组内候选列至少有一个值的行), 带行号, 列出组内每个候选列在这些行上的值, 每个值最多 60 个字符. 不调用工具就能看到同一条记录的几个日期, 几个金额并排在一起. 文件短到每列的样本已经是全部行时, 它是空的. 8 行只说明该查什么, 结论仍要用工具在全表上查. 在 `tool_rentals` 的 6 个文件上, 每组的输入多 2 千到 7 千字符, 各组合计多约 8%; 单个字段的 subagent 不变.

60 个字符只够一段手写长文本的十来个词, 两段长文本是不是在说同一件事, 这样看不出来. 所以组里有长文本字段 (`is_long_text`), 候选列里又有长的列 (长度中位数到 `long_text_chars`) 时, 这些长列在 `same_rows` 里和它们的画像一样, 最多显示 `long_sample_chars` 个字符 (默认 1500), 行数降到 3 行 (`LONG_SAME_ROWS`); 其他列仍是 60 个字符. 这 3 行用同一个固定种子抽, 每次一样. 没有长文本字段的组, 或者候选列里没有长列时, 还是 8 行, 每个值 60 个字符.

行数是量出来的. 两个样例里, 这些组有 3 到 7 个长列, 每多一行, 输入平均多约 2.3 千到 2.8 千字符, 最多 3.3 千. 和改之前相比, 每个文件上长文本组的输入: 3 行多 0.7 千到 4.3 千字符 (2% 到 11%), 4 行多 2.4 千到 7.6 千, 5 行多 3.8 千到 10.8 千. 取 3 行, 是能让每个文件多出的字符都不超过当初加 `same_rows` 时每组多出的 2 千到 7 千的最大行数. 合计: `tool_rentals` 6 个文件的长文本组多 4.5%, 所有 subagent 多 0.7%; `repair_requests` 7 个文件的长文本组多 8.0%, 所有 subagent 多 2.8%. 这些文件里最长的一段约 950 字符, 3 行里的长文本都是全文. 其他组和单个字段的 subagent 的输入一个字节都没变 (两个样例共 95 份, 逐字比较过).

### 每个 subagent 只拿自己的候选列

提示词里只有自己字段的候选列画像, 其他列只给名字和最多三个值, 需要时用工具去看. 在 `tool_rentals` 的第一个文件上 (60 列, 22 个字段, 不分组), 22 个 subagent 的输入一共约 58 万字符; 每个都拿完整的上下文的话, 是 543 万.

工具的结果也有上限, 因为整个文件放不进任何模型的上下文, 而一次的结果在之后每一轮都会再发一遍. `run_sql` 每格最多 300 字, 最多 200 行, 整个结果最多 60,000 字符 (按发给模型的 JSON 算); 超了就只给放得下的整行, `truncated` 为真, 并附一句说明给了几行, 怎么办 (少选几列, 用 `substr()`, 或用 `OFFSET` 往下读). 一行都放不下时不给行, 只给说明. 列名本身就超了时报错. `get_column_values` 按 "条数乘每条最多的长度不超过 60,000 字符" 决定给几条; 截短的值后面另带一个说明全长的标记, 返回的 JSON 还带着行号和错误说明, 所以合计可以超过 60,000. `run_sql` 截短的格子也一样带这个标记. 列名写错时, 错误信息列出所有列名; 列名列表按 JSON 算 (连引号和逗号) 超过 4,000 字符时, 只列最像的 10 个.

## 代码怎么排候选列

对每个目标字段, 代码把每一列归为三档:

| 档 | 条件 | 怎么处理 |
| --- | --- | --- |
| compatible | 至少 80% 的非空值能解析成这个字段的类型 (`min_parse_rate`, 默认 0.8; 文档里说的 "几乎都能解析" 指的就是这个门槛) | 进候选名单, 最多 7 个. 排名并列时不按文件里的先后硬切, 最多再留 8 个. 再放不下的也不丢, 在 `further` 里列出名字. 金额字段先排带小数点的列, 但只决定先后, 名单有空位时纯整数的列照样进 |
| partial, 存疑 | 能解析的不够多, 但至少有 20% (`partial_parse_rate`) | 排在后面, 最多 3 个 (`max_partial`), 再多的列在 `further` 的最后; `max_partial=0` 时一个也不列, `further` 里也没有. 只能作为 "值有问题" 交给人, 不能直接映射. 整数字段的列如果大多数值带着小数写 (例如 `12.0` 和 `12.5` 混在一起, 像 pandas 写的金额), 不算存疑, 算不兼容 |
| incompatible | 空列, 或几乎都解析不了 | 不列 |

列名说明不了什么的时候, 看值的写法: 金额字段先排带小数点, 币种或单位的列, 再排纯整数的列, 因为合同号也能当数字读; 短文本字段把整句话的列排在最后.

短文本字段声明了 `examples` 时, 列名说明不了什么的列按值的写法和例子像不像来排. 写法是把数字, 大写字母, 小写字母各看成一类, 其他字符照原样: `43K233618` 和 `18K402771` 写法一样. 每个值长度和排列都和某个例子一样的算一分, 只有排列一样 (比如 `M-1` 和 `KX-4471`) 的算半分, 一列的得分是平均分, 高的在前. 列名对得上的列仍然排在这些列前面. 没有例子就没有可比的, 只能按文件里的先后, 排不进名单的列在 `further` 里.

80% 的门槛意味着: 一列有不到 20% 的值读不了, 仍然算能用, 不会因此问人. 这些行载入时剔除, 写进被拒行文件和给数据方的说明, 运行状态是 `partial`. 想让更多坏值停下来问人, 调高 `min_parse_rate`; 这会改变哪些列进候选名单, 所以没有在样例上调过.

日期和数字的候选列附带解析后的最小值, 最大值, 和几个 "原始值 → 解析结果" 的例子, 让 Agent 看到代码把值读成了什么.

**长文本** (`is_long_text=True`) 任何列都能解析, 解析率说明不了问题, 所以按长度的中位数排, 长的在前, 并给出更长的样本. 长的列最多再多留 8 个. 是描述问题还是记录处理, 要 Agent 读了才知道. 这一步代码检查不了, 见 [实测](04-evaluation.md#代码检查拦不住什么).

### 值是照原样用的, 还是换算过的

`1000`, `1,000`, `$1,000`, 用 `--read 1.234,56` 读的 `1.000,00`, 以及列名写着 `(K)` 时的 `1`, 读出来都是 1000. 换算本身没错, 但换算得多的列证据弱一些, 按列名里的单位或倍数换算的, 数字变化很大. 所以每个候选列都说明它能读的值里有多少是换算过的, 怎么换算的 (`converted`).

**照原样** 指值去掉前后空白之前就已经是这个类型最朴素的写法: 普通数字 (`1200`, `-12.5`, `1e3`), ISO 日期 (`2026-10-05`, 也包括 Excel 日期单元格读出的 `2026-10-05 00:00:00`), ISO 日期时间 (`2026-10-05 14:30`, `T` 也行), `true` 或 `false`, 和标准值一字不差的枚举值, 前后没有空白的文本. 其他能读的值都算换算过. 每种换算由解析器在读的时候自己记下 (`ParseResult.conversions`), 不另外猜, 解析出的值不变. 说法是固定的:

| 说法 | 例子 |
| --- | --- |
| `whitespace trimmed` | ` A1 ` |
| `thousands separators removed` | `1,200` |
| `currency removed` | `$12`, `12 USD` |
| `percent sign read as /100` | `12.5%` |
| `header % read as /100` | 列名写着 `%` 时的 `12.5` |
| `decimal comma read` | 用 `--read 1.234,56` 读的 `12,5` |
| `parentheses read as a minus` | `(500)` |
| `unit kg removed` | 字段单位是 kg 时的 `12 kg` |
| `unit lb converted to kg (x0.45359237)` | `10 lb` |
| `scale K applied (x1000)` | 字段的单位里没有值为 1 的, 只有倍数时, `1.1 K` |
| `header unit lb converted to kg (x0.45359237)`, `header scale K applied (x1000)` | 列名写着单位或倍数, 单元格里没写 |
| `written as MM/DD/YYYY` | 按 `formats` 里的这个格式读的日期, 不是 ISO 写法 |
| `Excel day number read as a date` | 用 `excel-serial` 读的 `46300` |
| `time converted to the field's time zone` | 带时差的时间换到字段的时区后钟点变了 |
| `word read as true or false` | `yes`, `Y`, `1`, `TRUE` |
| `case or spacing changed` | 枚举值 `cash` 读成 `CASH` |
| `synonym mapped` | 按 `value_map` 读的 `credit card` |
| `keyword in a phrase mapped` | 按 `keyword_map` 读的 `paid by card` |

列名写着字段自己的单位 (值为 1 的那个) 时, 数字不变, 不算换算. 一个值可以有几种换算, 都算上.

Agent 看到的是一行字: 先是换算过的值占能读的值的比例 (全部是 `all`), 再是每种换算和值的个数, 例如 `"converted": "all: currency removed (6000)"`, `"40%: thousands separators removed (120)"`. 都照原样的列不写这一项. 它只是记录: 解析出的值, 解析率, 档和排序都不变. 在所有样例文件上逐字段比较过 (26 个文件, 277 个字段, 1496 个候选列的顺序和测量值, 每个字段读每一列的全部解析结果), 没有一处不同.

提示词变长的量: `tool_rentals` 6 个文件和 `repair_requests` 7 个文件, 单个 Agent 的输入 (提示词里的上下文) 合计多 1.5% (每个文件 0% 到 3.6%), 全部 subagent 的输入合计多 0.9% (0% 到 2.3%); 系统提示词里多了这一项的说明, 每份多 286 字节. 金额列多, 每列都带 `$` 的文件多得最多.

`mapping_context.json` 和 `evidence.json` 里也有这一项. 报告里每个映射了的字段写明选中的列怎么读的: "as written", 或者 "120 of 300 converted: thousands separators removed (120)"; 问题里的证据表也有一列. 给数据方的说明不变.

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
| `parsers`, `field_spec`, `read_table` | 目标字段的声明与解析, 读文件 (CSV, TSV, Excel, ODS, Parquet, JSON) 或内存里的 DataFrame |
| `typed_cells` | Parquet, JSON 和 DataFrame 里带类型的值写成什么文字, 哪些列整列是数字或日期 |
| `notation`, `header_words` | 列名和别的列对数字的说明 (单位, 倍数, 币种), 以及有两种读法的日期和数字. 列名的词表分语言放在 `header_words`: 英文, 中文, 德语, 荷兰语, 法语, 意大利语, 西班牙语, 葡萄牙语, 日语, 韩语 |
| `reading` | 人用 `--read` 说的日期和数字写法 (包括 Excel 的日序号 `excel-serial`), 转成解析器的设置 |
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
- 每个答案都带理由: subagent 的 `summary` 和它看过的每一列的 `reason`, 单 Agent 和仲裁每个字段的 `rationale`, 去掉空白后都不能是空的. 理由是空的, 答案就不合格, 模型要再答一次, 和格式不对一样. 一次性丢给模型和逐字段问模型的两种对照做法不要求理由. 没写时, 方案里选了列或留空的字段记 "the model gave no reason"; 逐字段做法里, 拿不准的记 "the model was not sure and gave no reason", 必填字段答没有的记 "the model found no column".
- 单个 subagent 失败会重试一次, 仍失败则它负责的字段交给人. 一组里只有某个字段的报告不能用时, 其他字段的照常使用; 几次尝试都不完整时, 整份采用可用报告最多的那一次, 不混用. 全部失败, 并且有调用异常中断 (例如没有登录), 说明模型不可用, 直接报错.
