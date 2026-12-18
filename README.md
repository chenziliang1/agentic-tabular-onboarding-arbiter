# agentic-tabular-onboarding-arbiter

把用户上传的、列名混乱的表格 (CSV / TSV / Excel / ODS / Parquet / JSON, 或者内存里的 DataFrame) 对应到一份固定的目标 schema, 产出干净的强类型表.

**每个目标列 (或一组相关的目标列) 一个 subagent, 各自把分析写成文件, 再由仲裁 Agent 读完所有文件, 通盘决定整张表的列对应.**

```text
源文件 ─ 代码算出候选列 ─┬─ subagent: order_id   ─┐
                         ├─ subagent: 三个日期   ─┤ 写文件   runs/<run>/
                         └─ subagent: ...        ─┘
                                                  │ 读文件
                                            仲裁 Agent ─ 关卡 ─ 校验 ─┬─ 执行, 产出结果表
                                                        (代码) (代码) └─ needs_review, 交给人
```

LLM 只判断 "哪个字段来自哪一列", 不碰单元格. 拿不准就停下来问人.

在 20 个小文件上, 单 Agent 已经全对, 仲裁没有让结果更准, 费用却是 3 倍. 在 6 个大文件 (22 个字段, 6000 行) 上跑了两遍, 单 Agent 在 132 个字段里一遍悄悄填错 1 个, 一遍填错 3 个; 仲裁两遍都没有填错, 费用是 2.2 到 2.3 倍. 两遍之间代码改过, 错的字段也只有 4 个, 还不能说谁更准. 仲裁确定多给的是每个字段一份可以复查的书面分析. 数据和取舍见 [实测](docs/04-evaluation.md).

## 安装

需要 Python 3.11 或更高版本.

```bash
git clone https://github.com/chenziliang1/agentic-tabular-onboarding-arbiter
cd agentic-tabular-onboarding-arbiter
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/pytest
```

测试用脚本驱动真实的 Agent 循环, 不调用任何 LLM, 不需要密钥.

## 使用

默认通过 Claude API 调用 Claude Sonnet 5.5, 费用记在你的 Claude Console 账户上. 先准备凭据, 二选一:

- 运行 `ant auth login`, 在浏览器里登录 ([安装 `ant`](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)).
- 在 Console 创建 API key, 放进环境变量 `ANTHROPIC_API_KEY`. 不要写进代码或提交到 git.

然后处理一个文件:

```bash
.venv/bin/python -m onboarding_arbiter onboard onboarding_arbiter/use_cases/distributor_sales/data/04-ambiguous.tsv
```

| 选项 | 说明 |
| --- | --- |
| `--mode arbitrated` / `single` | 多 subagent 加仲裁 (默认) / 单个 Agent 决定全部字段 |
| `--model`, `--arbiter-model` | `claude-api:<模型 ID>` (默认 `claude-api:claude-sonnet-5-5`), 或 `claude-cli:<模型>`: 用本机已登录的 Claude Code, 消耗该账号的用量. 仲裁可以用另一个模型 |
| `--use-case` | 用哪个样例的 schema 和设置, 默认 `distributor_sales`, 见下表 |
| `--schema`, `--config` | 用自己的 schema 和设置代替样例, 写成 `包.模块:名字`. 只给 `--schema` 时用框架默认设置 |
| `--runs-dir` | 运行文件夹放在哪里, 默认 `runs/` |
| `--format` | 文件格式: `csv`, `tsv`, `excel`, `parquet`, `json`, `jsonl`. 后缀看不出来时才要给, 例如 `.dat` 文件. `excel` 也读 `.ods`, `csv` 是任何带引号的文本文件 |
| `--sheet` | Excel 工作表的名字. 只有一张可见的表有数据时不用给 |
| `--encoding`, `--separator` | 文本文件的编码 (例如 `gb18030`) 和分隔符 (例如 `';'`, `tab`). UTF-8 自动识别. 分隔符: `.tsv`, `.tab` 按制表符读, 其他文件看前几行识别. JSON 文件也可以给编码 |

按后缀能读 `.csv`, `.txt`, `.tsv`, `.tab`, `.xlsx`, `.xlsm`, `.xls`, `.ods` (OpenDocument 表格, 和 Excel 一样读), `.parquet`, `.json` (一个数组, 每个元素是一行的对象), `.jsonl`, `.ndjson` (每行一个对象). 拿不准该怎么读时, 例如两张工作表都有数据, 或者分号和逗号都说得通, 会报错并列出选项, 不会猜. 第一行必须是表头. Excel 里显示错误的单元格 (`#N/A`, `#REF!`) 读成空.

JSON 里每个键是一列, 按第一次出现的先后排; 某个对象没有的键读成空. 顶层不是对象数组 (例如是一个对象), 数组里有不是对象的元素, 同一个对象里一个键出现两次, 或者有 JSON 没有的 `NaN`, `Infinity`, 都报错. 和别的格式一样, 空的列名按位置叫 `column_<位置>`, 重复的 (不分大小写) 加 `__2`, `__3`.

Parquet 和 JSON 的值带类型, 读进来时一律写成文字, 写法保证默认的解析器读回来是同一个值:

| 类型 | 写成 |
| --- | --- |
| 整数 | 数字本身, 例如 `1200`, `-7` |
| 小数 (浮点数, decimal) | 小数点, 不用科学计数法, 用读回来不变的最短写法: `0.1`, `0.0000001`, `10000000000000000`. 小数部分全是 0 的去掉, `12.0` 写成 `12`, 和 Excel 一样; decimal 末尾的 0 也去掉, `1234.50` 写成 `1234.5`. JSON 里的数字按文件里的数位读, 不经过浮点数, 不丢位 |
| NaN, 无穷大 | NaN 读成空, 和空值一样. 无穷大写成 `inf`, `-inf`, 数字字段读不了, 这一行按坏值处理. 超出小数能存的范围的数字, 例如 JSON 里的 `1e400` 和 `1e-400`, 也是坏值, 不当成无穷大或 0 (CSV 里这样写的也一样); 指数超过 400 的 (例如 JSON 里的 `1e999999999`), 写成 `1E+999999999` 这样的科学计数法, 不把每一位都写出来; 0 不管怎么写都是 `0` |
| 真假值 | `true`, `false` |
| 日期 | `2026-10-05`. 和 CSV 里的 `2026-10-05` 一样, 日期时间字段不收只有日期的值, 会问 |
| 日期时间 | `2026-10-05 14:30:00`, 有秒以下的部分时写在后面, 3, 6 或 9 位 (`14:30:01.500`), 带时区的写上偏移 (`2026-10-05 14:30:00+02:00`). 带偏移的值只有设了 `timezone` 的 `DatetimeParser` 收, 按字段的时区换算; 没设时区的字段不收, 不猜. 纳秒级的值 (`.500000007`) 解析器不收, 按坏值处理 |
| 时间 | `14:30:00` |
| 空值, 缺的键 | 空 |
| 列表, 对象 | 紧凑的 JSON 文字: `[1,2]`, `{"a":"x"}` |

二进制和时长之类写不成文字的列会报错, 说出是哪一列. JSON 里的字符串是文字, 和 CSV 里的一样处理: 字符串 `"1.101"` 照样会问是小数还是一千一百零一.

带类型的数字和 Excel 的数字单元格一样, 没有千分位和小数点的歧义: 整列都是数字的列不问两种读法, 也不按小数逗号读. 严格的只有一种情况: JSON 里同一列既有数字又有文字时, 不能用小数逗号 (`decimal_comma` 的 schema 会报错, 也不能 `--read 字段=1.234,56`), 因为分不清哪些数字本来是文字. Excel 知道每个单元格是不是数字, 所以只有按小数逗号读的那一列既有数字单元格又有文字时才报错. Parquet 和 DataFrame 的一列只有一种类型, 不会这样; 数字列和文字列分开时, 文字列照样能用小数逗号. 文字类型的列一律当文字读, 不管它是怎么来的: 例如用 `strict=False` 把数字和文字混进一列时, polars 已经把 `1.234` 变成了文字, 这里分不出来, 会按字段声明的写法读. 和 Excel 不同的是, 带类型的数字没有 "显示成百分数" 这回事, 所以列名写着 `%` 时, 照文字一样处理: 12.5 是 0.125, 全都不大于 1 时会问. Parquet 的日期列是日期, 不管字段的 `formats` 怎么写, 都按 `2026-10-05` 读, 不问日和月的先后.

### 内存里的表

调用方手里已经有一张 polars DataFrame 时, 不用先写成文件:

```python
result = onboard(Fields, df, name="orders-week-42", model=claude_api_model())
paths = make_report_paths(result, output_dir="out/")
write_report(result, paths)
```

值按上面 Parquet 的规则写成文字. `name` 必须给, 也不能带文件夹, 它出现在文件名会出现的地方: 运行文件夹, 报告和给数据方的说明的标题, 输出文件名. 没有文件, 所以:

- `file_format`, `sheet`, `encoding`, `separator` 不能给;
- 报告里来源写成 `orders-week-42 (in memory)`, 运行文件夹和 `.plan.json` 记的是表内容的摘要, 不是文件的摘要;
- `make_report_paths(result)` 必须给 `output_dir`, 没有就报错, 因为没有源文件的文件夹可以默认;
- `confirm` 要把同一张表再交一次: `confirm(Fields, plan_path, answers, frame=df)`. 不给, 或者表的内容变了, 都报错. 命令行只读文件, 没有这条路.

只收 polars DataFrame; 别的 (例如 pandas) 先用 `pl.from_pandas` 转. `table_from_frame(df, name)` 只做读的一步, 返回 `RawTable`.

### 人决定之后接着跑

拿不准时 (状态 `needs_review`), 报告里写明每个问题和数据里的证据, 命令行会打印一条待填的命令. 把每个 `COLUMN` 换成列名再运行, 就从上次的方案接着跑, 不再调用模型:

```bash
.venv/bin/python -m onboarding_arbiter confirm runs/<运行>/04-ambiguous-onboarded-<时间>.plan.json --set "order_date=Date 1"
```

| 选项 | 说明 |
| --- | --- |
| `--set 字段=列名` | 这个字段来自这一列. `--set 字段=` 表示文件里没有 |
| `--accept 字段` | 方案里已有的那一列是对的 |
| `--read 字段=写法` | 这一列的写法和 schema 不同, 例如 `--read order_date=DD/MM/YYYY` (日在前), `--read amount=1.234,56` (点分千位), `--read taken_at=DD/MM/YYYY hh:mm AM` (12 小时制, 也可以写 `AM/PM`), `--read order_date=excel-serial` (Excel 的日序号, 例如 `46300`). 同时也确认了这一列. `--read 字段=` 改回 schema 的写法 |

人可以打消怀疑: 两列分不清, 坏值太多, 有的行违反字段之间的关系. 打消了哪些会打印出来, 也写进报告. 关于整个文件的问题 (币种, 日期的写法, 违反的关系), 要回答到其中一列才算看过, 只回答别的字段不算. 同一个问题回答过一次, 换了列也不再问. 回答本身违反了某个关系时 (例如把两个日期填反了), 会再问一次, 看过之后仍然 `--accept` 才载入. 主键重复, 一列给了两个字段, 这些怎么回答都不会载入. 确认了文件里没有某个必填字段 (`--set 字段=`, 或者看到那一列全是空的之后仍然选它), 状态就是 `rejected`: 不再问, 要请数据方补. 源文件或设置改过之后, 旧方案不能再用.

`--accept` 的意思是按代码现在的读法载入. 日期或数字其实是另一种写法时, 用 `--read` 说明, 问题里会写出可以照抄的那一句. 写法记在方案里, 以后几轮都按它读, 报告里会写明 "按人说的写法读". 代码自己从不换读法, 只问. 一个文件只有一种写法: 日期只回答了其中一列时, 其他照旧读的列仍会再问; 只要有一列按人说的写法读, 另一些列按另一种读, 问题里就不再让 `--accept`, 而是给出所有列都用同一种写法的两句, 选一句照抄. 只看日和月的先后: `MM/DD/YYYY` 和 `MM/DD/YY` 算同一种写法. 日期的写法只改日和月的先后, schema 里的其他格式 (例如只有日期, 没有时间) 照样能读. Excel 的数字单元格本来就有小数点: 一列里既有数字单元格又有文字时, 这一列不能用 `--read` 说数字用小数逗号 (例如 `1.234,56`), 会报错; 问题里也不给这一句, 而是写明这一列不能按小数逗号读, 只能 `--accept`, 或者请对方重新发文件. 只有文字或只有数字单元格的列不受影响.

日期写成 Excel 的日序号时 (例如 `46300` 是 2026-10-05, `46300.5` 是当天 12:00), 用 `--read 字段=excel-serial`; 只对日期和日期时间字段有效. 日期字段不收带小数的序号, 因为那是带时间的值. 字段原有的格式和日期范围不变, 日和月的先后也与它无关, 所以一个文件只有一种写法时, 不算这一列. 苹果电脑上的老文件用 1904 年起算, 写 `excel-serial-1904`. 代码自己从不这样读: 编号, 金额, 数量也是数字, 4 万多的订货量和日序号看不出区别. 只有在日期字段没有合适的列, 或者选中的列解析不了时, 如果这个字段自己的列 (问题里或方案里的那一列, 以及没被别的字段用, 名字又像这个字段的列) 里九成以上的值按日序号读都落在字段的日期范围里, 问题会说 "这一列看起来是 Excel 的日序号", 写出 `46300 is 2026-10-05` 这样的例子和照抄的那一句 (没对上这一列时是 `--set 字段=列 --read 字段=excel-serial`), 给数据方的说明也会请对方在 Excel 里把这一列设成日期格式再存. 一个字段只说一次. 只是提示, 不改方案.

退出码: 0 已载入, 3 需要人决定, 1 数据未通过 (`failed`, `rejected`), 4 运行出错没有结果 (加 `--debug` 看堆栈).

### 发给数据方

除了给自己看的报告, 还会写两个可以发给数据方的文件 (有内容才写):

- `.for-sender.md`: 缺什么字段, 它是什么意思, 怎么写, 举例; 哪些值不能用, 在哪些行; 哪些问题只有数据方能回答. 不提 Agent 的过程. 它是草稿, 里面有源文件的值, 发之前请看一遍, 你自己能回答的问题可以删掉. 全部载入了, 但有值读不了、载成了空的时也会写; 因为缺字段整个文件没载入时, 人决定照样用的列 (例如值大多读不了的列) 也写进去, 因为文件再寄来时这些值仍会被剔除.
- `.rejected.xlsx`: 没有载入的每一行, 原样, 最后一列写明原因. 表头是文件里的表头, 重复和空的列名也照原样. 每个单元格都是文本, 所以 `000123` 这样的编号和 `1-2` 这样的值用 Excel 打开也不会被改掉, `=` 开头的值也不会变成公式; Parquet, JSON 和内存里的表也一样, 值是按上面的规则写成的文字, 带类型的数字也是文本单元格, 这样再载入时列名里的 `%` 和第一次读的意思一样; 字段按小数逗号读的列, 带类型的数字写成小数逗号 (1.234 写成 `1,2340`, 见下), 字段的日期格式读不了 `2026-10-05` 的列, 带类型的日期按字段自己的格式写; 人用 `--read` 说过写法的, 按人说的写. 字段的写法或人说的写法里有小数逗号时, 小数点或逗号后面正好三位的数换个写法, 让另一种写法读不了: 小数补一个 0 (1.234 写成 `1.2340`), 千位去掉分隔符 (1.234 是一千二百三十四时写成 `1234`). 这样再载入时如果按另一种写法读, 会报 "读不了", 而不是悄悄读成另一个数. 列名写着 `%`、字段按百分数读的列, 没带 `%` 的数字补上 `%` (`12.5` 写成 `12.5%`), 因为只剩这几行时, 文件里可能没有别的值说明它们是百分数. 写成别的样子读不回同一个值时 (例如夏令时结束那一小时里的时刻), 照原样写, 再载入时会读不了, 而不是读错. 只有原文件是 Excel (或 `.ods`), 整列都是数字的列 (空格和 `-` 这类占位符不算) 仍写成数字, 这些列也不设成文本格式, 以后在里面填的 `25%` 仍是数字; 数字和文字混在一列时, 原来是数字单元格的格子也仍写成数字单元格. 改好后可以直接当新文件载入; 第一列 `Row` 和最后一列 `Reason` 是加上的, 载入前最好删掉. 文件里本来就有叫 `_reason` 或 `_row_no` 的列时, 这一列照样留着, 程序内部换个名字. Excel 装不下时 (超过 1,048,575 行, 一格超过 32,767 个字符, 或者有 Excel 存不了的字符) 所有行都改写成 `.rejected.csv`, 不拆成两个文件, 内容原样不改. 文件名只把结尾的 `.xlsx` 换成 `.csv` (没有就加上), 会写到源文件或别的输出文件上时报错, 什么都不写. 这时 `.for-sender.md` 会说明为什么是 CSV, 并提醒不要双击用 Excel 打开 (编号前面的 0 会丢, `1-2` 会变成日期), 要用 "数据 > 从文本/CSV" 导入, 每列都设成文本. CSV 里没有数字单元格, 数字单元格成了文字, 说明里的 "怎么写" 也按 CSV 里的写法说 (例如小数逗号). 原文件是 Excel 时, 列名写着 `%`、字段读百分数的列, 数字单元格写成带 `%` 的百分数 (0.125 写成 `12.5%`), 不管列里有没有大于 1 的数; 字段按小数逗号读的列, 数字单元格写成小数逗号 (同样补 0, 1.234 写成 `1,2340`); 其他数字列照原值写, 百分数写成小数 (12.5% 写成 0.125), 再载入时列名写着 `%` 的列里有大于 1 的值就会按百分数读, 1.5 成了 1.5%. 所以说明里会列出这些列, 请数据方把百分数都带上 `%` 再寄回来.

## 样例

都是虚构的业务和数据, 每个文件都有标准答案:

| 样例 | 难在哪里 |
| --- | --- |
| `distributor_sales` | 普通: 列名改写, 脏数据, 分不清的两个日期 |
| `shipment_ledger` | 多个字段抢同一列: 三个日期和三个金额, 只能靠列与列的关系分辨 |
| `repair_requests` | 8 个必填字段里有 2 个是手写长文本. 文件里还混着几列不该选的手写内容 (怎么进门, 租客评价, 调度备注), 只有读了才分得清. 另有一张 49 列的宽表 |
| `tool_rentals` | 接近真实任务的规模: 22 个字段 (8 个必填, 其中 2 个长文本), 6 个文件, 每个 30 到 80 列, 6000 行. 列名有清楚的, 缩写的, 含糊的, 还有名不副实的; 也有缺列, 坏值, 和无法分辨的两个日期 |

`tool_rentals` 的文件共 90 MB, 不放在仓库里, 要先生成. `--use-case all` 不包括它:

```bash
.venv/bin/python -m onboarding_arbiter.use_cases.tool_rentals.make_data
```

用标准答案打分, 比较不同的做法:

```bash
.venv/bin/python -m onboarding_arbiter evaluate --use-case all --mode names --mode values
```

用自己的文件和标准答案评测, 给出 schema, 设置和标准答案, 都写成 `包.模块:名字`:

```bash
.venv/bin/python -m onboarding_arbiter evaluate --schema mypkg.schema:Fields \
  --config mypkg.schema:CONFIG --cases mypkg.cases:CASES --mode names --mode values
```

`CASES` 是 `GoldenCase` 的列表, 每个文件一条: 文件路径, 每个字段来自哪一列 (没有就写 `None`), 哪些字段应该问人, 问题里该提到哪几列. 样例的写法见 `onboarding_arbiter/use_cases/distributor_sales/__init__.py` 的 `GOLDEN_CASES`. `--config` 可以不给, 用框架的默认设置.

| `--mode` | 做法 | 调用模型 |
| --- | --- | --- |
| `names` | 代码只看列名 | 不调用 |
| `values` | 代码看列名, 再看值是否符合 | 不调用 |
| `one_shot` | 把列名, 前 20 行和整份 schema 一次性丢给模型 | 一次 |
| `per_field` | 每个字段单独问一次模型: 只给它这个字段的说明和代码算出的候选列 (解析率, 转换, 样本值), 其他列只给名字. 不看别的字段, 不能跨列比较. 可以答某一列, 没有, 或拿不准 | 每个字段一次 |
| `single`, `arbitrated` | 完整的 Agent | 多次 |

想回头看为什么错, 加上 `--output runs/scores.json`. 每个文件的分数里记着做法 (`mode`), 第几遍 (`repeat`, 从 1 起) 和运行文件夹 (`run_dir`); 每个悄悄填错的字段记着选了哪一列, 标准答案要哪一列 (或者该问人), 置信度和 Plan 里写的理由. 检查前的错和本该填却问了人的字段也一样记下. 只有 `arbitrated` 写运行文件夹, 里面是每个 subagent 的分析和仲裁的理由; 其他做法不写, `run_dir` 是 null, 理由只在分数里. 屏幕上每行末尾的 `files:` 是相对 `--runs-dir` 的运行文件夹. 详见 [实测](docs/04-evaluation.md#回头看错在哪里).

## 相关的字段分一组

几个日期, 几个金额, 几段长文本, 放在一起看才分得清. 在设置里声明, 一组就由一个 subagent 一起研究, 没有分组的字段仍然各有一个:

```python
OnboardingConfig(
    field_agent=FieldAgentConfig(
        groups={"dates": ("order_date", "ship_date", "delivery_date")}
    )
)
```

一组的 subagent 除了各列的样本, 还会看到同一批行 (带行号) 上组内所有候选列的值, 能逐行对照. 平常是 8 行, 每个值最多 60 个字符; 组里有长文本字段时, 长的列显示到和样本一样长 (默认 1500 字符), 只给 3 行, 好对照同一条记录的两段文字. 取舍见 [架构](docs/01-architecture.md#按业务相关性分组).

## 说清楚一个字段

文字说不清的, 给例子. `examples` 是属于这个字段的值, `counter_examples` 是看着像, 其实不是的值, 并写明它是什么:

```python
FieldSpec(
    field_name="weight",
    display_name="Weight",
    description="Weight of the parcel in kilograms.",
    parser=FloatParser(units={"kg": 1, "g": 0.001}),
    required=False,
    examples=("12.5 kg", "800 g"),
    counter_examples={"12 m3": "volume"},
)
```

有固定写法的编号, 用 `StrParser(regex=r"[A-Z]-\d{5}")` 声明: 整个值要符合这个正则才算读得了, 不符合的和别的读不了的值一样算进解析率. 列名对不上时, 可选字段如果有一列没用上、每个值都符合正则, 也会问人是不是它; 选项固定的字段 (`EnumParser`) 也一样.

短文本字段 (`StrParser`, 不是长文本) 的例子还用来排候选列: 列名说明不了什么的时候, 值的写法和例子一样的列排在前面. 编号, 型号这类字段, 一个宽文件里每个短文本列都能解析, 没有例子的话只能按列在文件里的先后排, 对的列可能挤不进候选名单, 只在 `further` 里留个名字.

整数 (`IntParser`) 认 `1200` 和 `1,200`, 也认小数部分全是 0 的 `12.0`, `1,200.00`: pandas 把有空值的整数列写成 `1.0`, `2.0`. 这样读的值记作一次转换 ("trailing .0 removed"). `12.5`, `12,0`, `1e3` 仍然读不了. 大多数值带小数的列 (例如整数金额 `25.00`) 对整数字段排在纯整数的列后面.

数字的写法在 `FloatParser` 上声明. 默认认 `1,234.50` 和 `$`; 下面几种要打开才认, 因为同样的文字可以是两个数, 猜错了不会有任何提示:

| 设置 | 读成 |
| --- | --- |
| `currency_symbols=("$", "EUR")` | `EUR 5` 是 5 |
| `allow_parentheses=True` | `(500)` 是 -500 |
| `decimal_comma=True` | `1.234,56` 是 1234.56. 打开后 `1,234.56` 不再能读. Excel 的数字单元格一律是小数点: 整列都是数字单元格的列不按小数逗号读, 文字列照样按小数逗号读, 只有这样读的一列里既有数字单元格又有文字时报错; JSON 里有一列既有数字又有文字时, 这样的 schema 读整个文件都报错 (Parquet, DataFrame 和数字单独成列的 JSON 不报错, 数字列不按小数逗号读). 只看要读的那张表的表头以下, 日期单元格和真假值不算数字单元格 |
| `units={"K": 1000, "M": 1000000}` | `1.2K` 是 1200. 重量, 时长等单位也这样换算. 列名里写了其中一个单位时, 例如 `Weight (lb)`, `LBS`, `重量(公斤)`, 下面没带单位的数字按它换算, 并在报告里说明. 同一单位的不同写法 (lb, lbs, pounds) 都认 |
| `allow_percent=True` | `12.5%` 是 0.125. 列名写着 `%` 时, 没带 `%` 的 12.5 也是 0.125, 全都不大于 1 时会问是不是已经是比例. Excel 的数字单元格显示 12.5% 时存的是 0.125, 所以列名写着 `%` 的 Excel 数字列照原样读; 但代码看不到单元格的格式, 分不清 19 是 19% 还是显示成 1900% 的单元格, 所以有大于 1 的值时会问. 一列里既有数字单元格又有文字时, 两者不能按一种办法读, 也会问 |

值要换算才能读的 (例如去掉 `$`, 千分位, 按列名里的单位换算), 候选列和报告里都会写明有多少个, 怎么换算的; 都照原样的写 "as written". 说法和 "照原样" 的意思见 [架构](docs/01-architecture.md#值是照原样用的-还是换算过的).

日期的写法在 `DateParser` 的 `formats` 里列出. `2026-10-05`, 以及 Excel 和数据库导出的 `2026-10-05 00:00:00`, 不列也能读. `DatetimeParser` 不列也能读 `2026-10-05 14:30:00`, 也可以带 `+02:00` 这样的偏移, 带偏移的只有设了 `timezone` 的字段收.

Excel 的日序号 (例如 `46300`, `46300.0`) 默认不读, 因为编号, 金额, 数量也是数字. 确定某个字段的列就是这样写时, 在 schema 里打开: `DateParser(formats=(...), excel_serial="1900")`, `DatetimeParser` 也一样, 这时 `46300.5` 读成当天 12:00 (精确到毫秒, 有时区的按字段的时区). 先试 `formats`, 都不对再按序号读. 1900 年起算的系统里 Excel 多算了一个不存在的 1900-02-29 (第 60 天), 所以 61 以前的序号一律不收; 0 是 Excel 存 "只有时间, 没有日期" 的写法, 也不收. 苹果电脑上的老文件用 1904 年起算, 写 `excel_serial="1904"`. 读出的日期也要在 `earliest` 到 `latest` 之间. Excel 文件里的数字单元格读出来就是 `46300` 这样的文字, 和 CSV 里一样处理. 小数逗号写的序号 (例如 `46300,5`) 和科学计数法 (`4.63E+04`) 不读.

日期默认只收 1901-01-01 到 2099-12-31, `DatetimeParser` 也一样. 范围外的多半是占位符或写错的年份, 例如 Excel 的第一天 `1900-01-01`, 表示 "没有结束日期" 的 `9999-12-31`, 两位年份被当成四位读出的 `0026-10-05`. 这些值不算日期, 和别的坏值一样处理: 算进解析率, 按字段的 `on_parse_error` 隔离, 也写进给数据方的说明, 说明里会写出收哪些日期. 范围按字段用 `earliest` 和 `latest` 改, 例如要收 1900 年以前出生日期的字段. 带时区的时间按字段的时区算日期. 用 `--read` 说了日期写法之后, 范围不变.

这些情况会停下来问人, 因为照原样载入可能全错, 又看不出来:

- 列名或另一列写着别的币种, 例如 `Net (EUR)`, `Total ($CAD)`, `金额(欧元)`, 或者一列里写着 EUR. 列名同时写了对的币种和别的币种时也问, 例如美元字段的 `Total (USD/EUR)`, `Amount (USD, EUR)`, 因为分不清数字是哪一种, 写着 `converted from EUR` 这类说明的也问 (代码不读这些词); 代码写出的符号和代码算同一种, 例如 `(CAD $)`. 列名同时写了倍数时, 问题里也会写出来, 例如 `($, 만원)`. 只查写明了 `currency_symbols` 的字段. 金额自己的列名已经写着对的币种时, 另一列写的其他币种不算; 但只写 `$` 时, 另一列写 CAD 或 AUD 仍会问, 因为它们也是元.
- 列名写着代码不会换算的倍数或单位, 例如 `Cost $K`, `金额(千元)`, `Total in cents`, `Volume (m3)`. 一个列名写了两个声明过的单位, 例如 `Duration (h/min)`, 也会问. 单位只和字段声明的同一类比较: 声明了 kg 的字段会问 `Weight (oz)`, 不会问 `Weight (per day)`; 没声明单位的字段不问单位.
- `02/10/2026` 分不清月和日, `1.101` 分不清是小数还是一千一百零一. 先看整个文件, 没对上字段的列也算: 只要有一个说得清的值, 例如 `10/25/2026` 或 `12.50`, 就不问. 没对上字段的列里有只能反过来读的日期, 例如 `13/01/2026`, 也算, 问题里会写出这个值. Excel 的数字单元格和 Parquet, JSON 里带类型的数字不会有第二种读法, 不问; Parquet 的日期列也不问.

列名认英文, 中文, 德文, 荷兰文, 法文, 意大利文, 西班牙文, 葡萄牙文, 日文和韩文的常见写法, 例如 `Umsatz (T€)`, `Poids (en tonnes)`, `Importe (miles de €)`, `売上(億円)`, `금액(천원)`; 字母上的重音不影响. 认不出的就当没有写. 词表在 `onboarding_arbiter/core/header_words.py`.

容易和别的意思混淆的词不认或少认: 括号里还有别的词时 (例如 `Weight (MT Plant)`, `Days (Week 1)`), 短词不算单位; `Miles Driven` 和 `($ / 100 miles)` 不算西班牙文的 "千", 只有括号里单独的 `(miles)` 才算; `/` 后面的 `ct` 和 `miles`, 例如 `($/ct)`, `(USD/ct)`, `(Euro/miles)`, 是 "每克拉", "每英里", 不算分或千, 字段声明了也不换算; 韩文的 `원` 在括号外只有在最后才算韩元, 因为 `원 금액` 是 "原来的金额"; 在括号里, 后面跟着价格, 金额, 币种, 数据, 来源这类词时是 "原来的", 例如 `(원 가격)`, `(원 데이터)`, 不算, 其他情况都算, 例如 `(원/kg)`, `(원 VAT 별도)`, `(공급가 원 기준)`; 紧挨着前面是倍数 (`천원`) 或 `단위` 时一定算韩元; `엔` 总是日元; `Mill.`, `Tm`, 单独的 `livre`, `real`, `pond` 不认. 有两种意思的词会问人, 不会选一种: `mil` 在英文里是百万, 在西班牙文和葡萄牙文里是千; `Billionen`, `billón` 是万亿; `Std` 在德文里是小时, 在英文里是 "标准", 旁边写了别的时间单位也问, 例如 `Dauer (Std/Min)`, 但旁边写了字段自己的小时时不问, 例如 `Soll-Std (h)`; 只有字段自己把小时声明为 `Std` 时才按小时换算, 这时列名里的 `h`, `Stunden`, `hours` 也算 `Std`, `(h/min)` 会问. 只声明了一种时间单位的字段, 列名在 `/` 两边写了两种时间单位, 例如 `(h/min)`, 也会问; 同类单位的比例, 例如 `(mg/kg)`, `(mins/hr)`, 也因此会多问一次; 荷兰文和巴西的 `ton` 是公吨, 代码按短吨读, 所以声明了公吨的字段会问. 日文排班表里的 `(月)` 是星期一, 代码仍当成月: 声明了月的字段会按月换算, 其他字段会多问一次; 韩文的 `(월)` 不认. 意大利文的 `mio` 是 "我的", 也会被当成百万, 多问一次.

## 字段之间的关系

字段之间有固定关系时 (例如下单不晚于发货, 净额加税额等于总额, 租用天数是取货到归还的天数), 在设置里声明, 代码会逐行检查: 见 [字段之间的关系](docs/03-arbitration.md#字段之间的关系).

两个日期或两个数字对调了列, 规则照样成立, 列名和值也看不出哪种排法对时, 代码会问人, 不管 Agent 多有把握: 见 [对调](docs/03-arbitration.md#对调).

## 在代码里使用

```python
import enum
from onboarding_arbiter.api import (
    DateParser,
    FieldSpec,
    StrParser,
    claude_api_model,
    onboard,
)


class Fields(enum.Enum):
    order_id = FieldSpec(
        field_name="order_id",
        display_name="Order ID",
        description="Order number.",
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
    )
    order_date = FieldSpec(
        field_name="order_date",
        display_name="Order Date",
        description="Date the order was placed.",
        parser=DateParser(formats=("%Y-%m-%d",)),
        required=True,
    )


result = onboard(Fields, "sales.tsv", model=claude_api_model())
print(result.status, result.typed_df, result.run_dir)
```

## 每次运行留下什么

```text
runs/<时间>-<文件名>-<随机后缀>/
├── fields/<字段>/      notes/*.md  analysis.json  analysis.md  evidence.json  tool_calls.jsonl  run.json
├── groups/<组>/        notes/*.md  tool_calls.jsonl  run.json    (一起研究的字段, 过程记在这里)
├── arbitration/        briefing.md  decision.json  decision.md  tool_calls.jsonl  run.json  final_plan.json
├── context/            schema.md  mapping_context.json
├── <文件名>-onboarded-<时间>    .report.md (报告)  .plan.json (给 confirm 用)  .tsv (结果, 载入后才有)
│                                .for-sender.md, .rejected.xlsx (给数据方, 有内容才有)
└── manifest.json
```

这些文件含有源文件的原始值, 所以 `runs/` 不进 git. 请像对待源文件一样对待它.

## 文档

1. [架构](docs/01-architecture.md)
2. [Dossier: 文件协议](docs/02-dossier-protocol.md)
3. [仲裁与关卡](docs/03-arbitration.md)
4. [实测: 每一层加了什么, 仲裁值不值](docs/04-evaluation.md)
