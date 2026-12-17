# agentic-tabular-onboarding-arbiter

把用户上传的、列名混乱的表格 (CSV / TSV / Excel) 对应到一份固定的目标 schema, 产出干净的强类型表.

**每个目标列一个 subagent, 各自把分析写成文件, 再由仲裁 Agent 读完所有文件, 通盘决定整张表的列对应.**

```text
源文件 ─ 代码算出候选列 ─┬─ subagent: order_id   ─┐
                         ├─ subagent: order_date ─┤ 写文件   runs/<run>/fields/<字段>/
                         └─ subagent: ...        ─┘
                                                  │ 读文件
                                            仲裁 Agent ─ 关卡 ─ 校验 ─┬─ 执行, 产出结果表
                                                        (代码) (代码) └─ needs_review, 交给人
```

LLM 只判断 "哪个字段来自哪一列", 不碰单元格. 拿不准就停下来问人.

实测中还证明不了仲裁模式比单 Agent 更准, 费用却是 5 到 6 倍; 它确定多给的是每个字段一份可以复查的书面分析. 数据和取舍见 [实测](docs/04-evaluation.md).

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
| `--schema`, `--config` | 自己的 schema 和设置, 写成 `包.模块:名字`. 只给 `--schema` 时用框架默认设置, 不带样例的业务说明 |
| `--runs-dir` | 运行文件夹放在哪里, 默认 `runs/` |

退出码: 0 已载入, 3 需要人决定, 1 数据未通过, 4 运行出错没有结果 (加 `--debug` 看堆栈).

用样例文件给两种模式打分:

```bash
.venv/bin/python -m onboarding_arbiter evaluate --output runs/scores.json
```

字段之间有固定关系时 (例如下单不晚于发货, 净额加税额等于总额), 在设置里声明, 代码会逐行检查: 见 [字段之间的关系](docs/03-arbitration.md#字段之间的关系).

在代码里使用:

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
├── arbitration/        briefing.md  decision.json  decision.md  tool_calls.jsonl  run.json  final_plan.json
├── context/            schema.md  mapping_context.json
└── manifest.json
```

这些文件含有源文件的原始值, 所以 `runs/` 不进 git. 请像对待源文件一样对待它.

## 文档

1. [架构](docs/01-architecture.md)
2. [Dossier: 文件协议](docs/02-dossier-protocol.md)
3. [仲裁与关卡](docs/03-arbitration.md)
4. [实测: 仲裁值不值](docs/04-evaluation.md)
