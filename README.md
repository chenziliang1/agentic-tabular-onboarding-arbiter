# agentic-tabular-onboarding-arbiter

把用户上传的、列名混乱的表格 (CSV / TSV / Excel) 对应到一份固定的目标 schema, 产出干净的强类型表.

**每个目标列一个 subagent, 各自把分析写成文件, 再由仲裁 Agent 读完所有文件, 通盘决定整张表的列对应.**

> 状态: 正在逐步构建. 每完成一步提交一次, 进度见 [`docs/`](docs/) 和 commit 历史.
