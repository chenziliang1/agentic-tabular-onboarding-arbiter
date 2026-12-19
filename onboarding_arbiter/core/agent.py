"""
Single Mapping Agent: one agent decides every target field in one go. It is
the baseline the arbitrated mode is compared with.
It also holds what every agent shares: the read-only data tools, the answer
format, and :func:`ask`, which runs an agent and reports its cost.

The model is injected by the caller, so this module names no model or cloud
provider. The tools are methods of :class:`OnboardingSession`, which owns the
Raw Table, its Workspace, and the Field Def Enum; they can be tested without
any model. The system prompt and the user message are Jinja2 templates in
``templates/``; :class:`AgentConfig` holds the variables that change them and
can replace them.

Entry point: :func:`run_mapping_agent`, which builds the agent with the factory
:func:`build_agent`, runs it, and returns a
:class:`~.mapping_plan.MappingOutcome`.
"""

from __future__ import annotations

import difflib
import enum
import json
import typing as T
import warnings
from pathlib import Path

from pydantic import BaseModel, Field, StringConstraints, field_validator
from strands import Agent, tool
from strands.agent.conversation_manager import NullConversationManager
from strands.hooks import AfterToolCallEvent
from strands.retry import ExponentialBackoff, ModelRetryStrategy
from strands.types.exceptions import (
    ContextWindowOverflowException,
    MaxTokensReachedException,
    StructuredOutputException,
)

from .candidates import MappingContext, RankingConfig, assess_column
from .candidates import compare_columns as _compare_columns
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import (
    AgentRun,
    ColumnMapping,
    MappingIssue,
    MappingOutcome,
    MappingPlan,
    ToolUsage,
)
from .notation import spec_for_column
from .plan_validation import (
    ValidationConfig,
    describe_field_days,
    describe_field_order,
    describe_field_sizes,
    describe_field_sum,
)
from .read_table import MAX_SHOWN_CHARS, ROW_NO_COLUMN, RawTable, clip_value
from .templating import (
    TEMPLATES_DIR,
    describe_model,
    docstring_paragraph,
    render_template,
)
from .workspace import DEFAULT_LIMIT, TABLE_NAME, SqlResult, Workspace

if T.TYPE_CHECKING:  # pragma: no cover
    from strands.models.model import Model

#: Most model turns the agent may take before it must answer.
DEFAULT_MAX_TURNS = 30
#: Values :meth:`OnboardingSession.get_column_values` returns when no limit is given.
DEFAULT_COLUMN_VALUES = 30
#: Largest number of values :meth:`OnboardingSession.get_column_values` returns.
MAX_COLUMN_VALUES = 100

#: Longest value :meth:`OnboardingSession.get_column_values` can be asked for.
MAX_VALUE_CHARS = 5_000
#: Most characters of values it returns in one call.
MAX_VALUES_TOTAL = 60_000
#: Most characters of one :meth:`OnboardingSession.run_sql` result, as the
#: agent receives it: JSON text. Each result stays in the conversation for
#: every later turn, and 200 rows of a wide file run to hundreds of thousands.
MAX_SQL_RESULT_CHARS = 60_000
#: Most characters of column names an unknown-column error lists.
MAX_LISTED_NAMES = 4_000
#: Characters of a column name compared or shown in that error.
MAX_LISTED_NAME_CHARS = 200

#: Failed attempts at filling the answer in before the agent is stopped.
MAX_ANSWER_ATTEMPTS = 3

#: Longest tool result kept in a :class:`ToolCallLog`, in characters.
MAX_LOGGED_RESULT = 4_000

#: What callers may pass as the model. A function is called once per agent;
#: use one for providers whose client cannot be shared between event loops
#: (Strands runs each agent call in its own), such as ``AnthropicModel``.
ModelSource = T.Union["Model", str, T.Callable[[], "Model"]]

#: The pydantic model of an agent's answer.
AnswerT = T.TypeVar("AnswerT", bound=BaseModel)

#: Default system prompt template.
DEFAULT_SYSTEM_PROMPT_TEMPLATE = TEMPLATES_DIR / "system_prompt.md.jinja"
#: Default user message template.
DEFAULT_USER_PROMPT_TEMPLATE = TEMPLATES_DIR / "user_prompt.md.jinja"


class AgentConfig(BaseModel):
    """
    Settings of the Mapping Agent that are not about the data: how long it may
    run, business notes for its prompt, and which prompt templates to use.
    Rules shared with plan validation (review threshold, column reuse) live in
    :class:`~.plan_validation.ValidationConfig`, so the agent and the
    validator never disagree.
    """

    # fmt: off
    max_turns: int = Field(default=DEFAULT_MAX_TURNS, ge=1)  #: Most model turns before the agent must answer.
    cross_field_notes: list[str] = Field(default_factory=list)  #: Facts relating fields, in plain language. Put orders, sums, sizes, and counts of days in ValidationConfig (field_orders, field_sums, field_sizes, field_days) instead: agents are told those too, and code checks them.
    extra_instructions: list[str] = Field(default_factory=list)  #: Anything else the agent must follow, in plain language.
    system_prompt_template: Path | None = Field(default=None)  #: Replaces the default system prompt template.
    user_prompt_template: Path | None = Field(default=None)  #: Replaces the default user message template.
    # fmt: on


#: An issue the agent can raise, or "none" when the field is decided: every
#: :data:`~.mapping_plan.IssueKind` except order_conflict, sum_conflict,
#: and invalid_plan, which only plan validation raises. A test keeps the two
#: lists in step.
DecisionIssueKind = T.Literal[
    "none",
    "no_candidate",
    "ambiguous",
    "bad_values",
    "unclear_values",
    "duplicate_identifier",
    "other",
]


def none_to_list(value: T.Any) -> T.Any:
    """
    Validator for a list in an answer: smaller models write null for none.
    """
    return [] if value is None else value


def none_to_text(value: T.Any) -> T.Any:
    """
    Validator for an optional text in an answer: null means empty.
    """
    return "" if value is None else value


#: The reason an agent gives for an answer. Every answer carries one: a blank
#: one fails validation, so the agent is asked again.
Reason = T.Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class FieldDecision(BaseModel):
    """
    The agent's decision for one target field. A flat shape on purpose: smaller
    models fill it reliably, where a plan with two nested lists fails.
    """

    # fmt: off
    field_name: str = Field(description="The target field.")
    source_column: str | None = Field(default=None, description="Exact source column name, or null.")
    confidence: float = Field(ge=0.0, le=1.0, description="How sure you are, 0 to 1.")
    rationale: Reason = Field(description="The evidence: name tier, parse rate, tool counts. For an issue, why a human must decide.")
    issue_kind: DecisionIssueKind = Field(default="none", description="none when the field is decided, otherwise the kind of issue.")
    issue_candidates: list[str] = Field(default_factory=list, description="Source columns involved in the issue.")
    suggestion: str = Field(default="", description="For an issue: what the data provider should change in the file.")
    # fmt: on

    _lists = field_validator("issue_candidates", mode="before")(none_to_list)
    _texts = field_validator("suggestion", mode="before")(none_to_text)


class AgentAnswer(BaseModel):
    """
    The agent's structured output: one decision per target field.
    """

    # fmt: off
    decisions: list[FieldDecision] = Field(default_factory=list, description="Exactly one decision per target field. Always a list, never null.")
    # fmt: on

    _lists = field_validator("decisions", mode="before")(none_to_list)


def plan_from_answer(
    field_def_enum: type[enum.Enum], answer: AgentAnswer
) -> MappingPlan:
    """
    Convert the agent's decisions into a Mapping Plan.

    A decision without an issue becomes a mapping. A ``no_candidate`` decision
    for an optional field also becomes a mapping without a column, because an
    optional field may have none. Every other decision becomes an issue.
    """
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    mappings: list[ColumnMapping] = []
    issues: list[MappingIssue] = []
    for decision in answer.decisions:
        spec = specs.get(decision.field_name)
        optional_without_column = (
            decision.issue_kind == "no_candidate"
            and decision.source_column is None
            and spec is not None
            and not spec.required
        )
        if decision.issue_kind == "none" or optional_without_column:
            mappings.append(
                ColumnMapping(
                    field_name=decision.field_name,
                    source_column=decision.source_column,
                    confidence=decision.confidence,
                    rationale=decision.rationale,
                )
            )
        else:
            # The column an agent leans towards is part of the question too.
            candidates = [decision.source_column, *decision.issue_candidates]
            issues.append(
                MappingIssue(
                    field_name=decision.field_name,
                    kind=decision.issue_kind,
                    candidates=list(dict.fromkeys(c for c in candidates if c)),
                    message=decision.rationale,
                    suggestion=decision.suggestion,
                    confidence=decision.confidence,
                )
            )
    return MappingPlan(mappings=mappings, issues=issues)


def tool_summary(agent_tool: T.Any) -> dict[str, str]:
    """
    Name and one-paragraph description of a Strands tool, from its docstring.
    """
    description = agent_tool.tool_spec.get("description", "")
    first_paragraph = description.strip().split("\n\n")[0]
    return {
        "name": agent_tool.tool_name,
        "description": " ".join(first_paragraph.split()),
    }


def cross_field_facts(
    specs: T.Iterable[FieldSpec],
    agent_config: AgentConfig,
    validation_config: ValidationConfig,
) -> list[str]:
    """
    What every agent is told about how fields relate: the rules between
    fields that plan validation checks, then the notes.
    """
    by_name = {spec.field_name: spec for spec in specs}
    orders = [
        describe_field_order(order, by_name) for order in validation_config.field_orders
    ]
    sums = [describe_field_sum(s) for s in validation_config.field_sums]
    sizes = [describe_field_sizes(s) for s in validation_config.field_sizes]
    days = [describe_field_days(d) for d in validation_config.field_days]
    return [*orders, *sums, *sizes, *days, *agent_config.cross_field_notes]


def build_system_prompt(
    field_def_enum: type[enum.Enum],
    tools: list[T.Any],
    *,
    agent_config: AgentConfig | None = None,
    validation_config: ValidationConfig | None = None,
    ranking_config: RankingConfig | None = None,
) -> str:
    """
    Render the system prompt: how to work, the tools, the rules set by the
    configs, and every target field.

    :param tools: the Strands tools the agent will have; listed in the prompt.
    """
    if agent_config is None:
        agent_config = AgentConfig()
    if validation_config is None:
        validation_config = ValidationConfig()
    if ranking_config is None:
        ranking_config = RankingConfig()
    template_path = (
        agent_config.system_prompt_template or DEFAULT_SYSTEM_PROMPT_TEMPLATE
    )
    specs = list(iter_field_specs(field_def_enum))
    return render_template(
        template_path,
        specs=specs,
        tools=[tool_summary(agent_tool) for agent_tool in tools],
        table_name=TABLE_NAME,
        row_no_column=ROW_NO_COLUMN,
        max_candidates=ranking_config.max_candidates,
        max_tied=ranking_config.max_tied,
        max_partial=ranking_config.max_partial,
        context_doc=docstring_paragraph(MappingContext),
        context_fields=describe_model(MappingContext),
        review_threshold=validation_config.review_threshold,
        allow_column_reuse=validation_config.allow_column_reuse,
        cross_field_notes=cross_field_facts(specs, agent_config, validation_config),
        extra_instructions=agent_config.extra_instructions,
    )


def build_user_prompt(
    context: MappingContext, agent_config: AgentConfig | None = None
) -> str:
    """
    Render the user message: the Mapping Context as JSON, then the request.
    """
    if agent_config is None:
        agent_config = AgentConfig()
    template_path = agent_config.user_prompt_template or DEFAULT_USER_PROMPT_TEMPLATE
    return render_template(
        template_path, context_json=context.model_dump_json(indent=2)
    )


def json_chars(value: T.Any) -> int:
    """
    Length of a tool result as the agent receives it: Strands sends a dict as
    this JSON text.
    """
    return len(json.dumps(value, ensure_ascii=False))


def _rows_left_out(shown: int, available: int, more: bool, max_chars: int) -> str:
    """
    The note of a result cut to ``shown`` of the ``available`` rows fetched;
    ``more`` when the query has rows past those too.
    """
    if not shown:
        return (
            f"Returned no rows: even one would pass {max_chars} characters, the "
            "most one result may hold. Select fewer columns or cut long values "
            "with substr()."
        )
    total = f"more than {available}" if more else f"{available}"
    return (
        f"Returned the first {shown} of {total} rows: the next would pass "
        f"{max_chars} characters, the most one result may hold. Select fewer "
        "columns, cut long values with substr(), or read the next rows with "
        "OFFSET."
    )


def fit_sql_result(
    result: SqlResult, max_chars: int = MAX_SQL_RESULT_CHARS
) -> dict[str, T.Any]:
    """
    A query result of at most ``max_chars`` characters of JSON. Rows are kept
    whole and in order up to the last one that fits; then ``truncated`` is set
    and the note says how many came back and how to read the rest. When the
    column names with the rest of an empty result do not fit, the result is
    an error.
    """
    if json_chars(result.model_dump()) <= max_chars:
        return result.model_dump()
    rows, more = result.rows, result.truncated
    # Room for the longest note the result can end with.
    note = max(
        _rows_left_out(len(rows), len(rows), more, max_chars),
        _rows_left_out(0, len(rows), more, max_chars),
        key=len,
    )
    empty = result.model_copy(update={"rows": [], "truncated": True, "note": note})
    size = json_chars(empty.model_dump())
    if size > max_chars:
        names = json_chars(result.columns)
        error = (
            f"the result's {len(result.columns)} column names take {names} "
            f"characters, so with the rest of the result they pass the {max_chars} "
            "one result may hold; select fewer columns"
        )
        return SqlResult(error=error).model_dump()
    kept = []
    for row in rows:
        size += json_chars(row) + (2 if kept else 0)  # rows are joined by ", "
        if size > max_chars:
            break
        kept.append(row)
    note = _rows_left_out(len(kept), len(rows), more, max_chars)
    return result.model_copy(
        update={"rows": kept, "truncated": True, "note": note}
    ).model_dump()


class OnboardingSession:
    """
    Holds what the agent's tools need: the Field Def Enum, the Raw Table, its
    Workspace, and the ranking settings. Every tool is read-only and returns a
    small dict; invalid arguments come back as ``{"error": ...}``.
    """

    def __init__(
        self,
        field_def_enum: type[enum.Enum],
        raw_table: RawTable,
        workspace: Workspace,
        *,
        ranking_config: RankingConfig | None = None,
    ):
        if ranking_config is None:
            ranking_config = RankingConfig()
        self.field_def_enum = field_def_enum
        self.raw_table = raw_table
        self.workspace = workspace
        self.ranking_config = ranking_config
        self.specs = {
            spec.field_name: spec for spec in iter_field_specs(field_def_enum)
        }

    def _unknown(
        self, column: str | None, field_name: str | None
    ) -> dict[str, str] | None:
        if column is not None and column not in self.raw_table.columns:
            return {"error": f"unknown column {column!r}; {self._columns_like(column)}"}
        if field_name is not None and field_name not in self.specs:
            return {
                "error": f"unknown field {field_name!r}; fields are {list(self.specs)}"
            }
        return None

    def _columns_like(self, column: str) -> str:
        """
        The column names, for an error about a name the table does not have.
        Of a table with many or long names, only those most like it.
        """
        columns = self.raw_table.columns
        if json_chars(columns) <= MAX_LISTED_NAMES:
            return f"columns are {columns}"
        # Long names are compared and shown in part, so a few huge headers
        # cannot make the error long or slow.
        cut = {name[:MAX_LISTED_NAME_CHARS]: name for name in reversed(columns)}
        like = difflib.get_close_matches(
            column[:MAX_LISTED_NAME_CHARS], list(cut), n=10, cutoff=0.0
        )
        shown = [clip_value(cut[name], MAX_LISTED_NAME_CHARS) for name in like]
        return f"of the {len(columns)} columns, these are the most alike: {shown}"

    @tool
    def run_sql(self, query: str, limit: int = DEFAULT_LIMIT) -> dict[str, T.Any]:
        """
        Run one read-only SQLite query on the source table "raw". Every source
        column is TEXT and named exactly as in the file; quote names with
        double quotes. "_row_no" is the row number in the file. Long values are
        cut; read the rest with substr(). A result holds whole rows up to
        60000 characters; select only the columns you need.

        :param query: a single SELECT statement.
        :param limit: rows to return, at most 200; fewer when they are long.
        """
        result = self.workspace.query(query, limit)
        result.rows = [[clip_value(value) for value in row] for row in result.rows]
        return fit_sql_result(result)

    @tool
    def get_column_values(
        self,
        column: str,
        field_name: str | None = None,
        only_failed: bool = False,
        limit: int = DEFAULT_COLUMN_VALUES,
        max_chars: int = MAX_SHOWN_CHARS,
    ) -> dict[str, T.Any]:
        """
        Read raw values of one source column with their row numbers. With a
        field_name and only_failed, return only the values that field's parser
        rejects. To read long text, raise max_chars and ask for fewer values.

        :param column: exact source column name.
        :param field_name: target field whose parser judges the values.
        :param only_failed: return only values the parser rejects.
        :param limit: values to return, at most 100; fewer when they are long.
        :param max_chars: characters shown of each value, at most 5000.
        """
        unknown = self._unknown(column, field_name)
        if unknown is not None:
            return unknown
        if only_failed and field_name is None:
            return {"error": "only_failed needs a field_name"}
        max_chars = max(1, min(max_chars, MAX_VALUE_CHARS))
        limit = max(1, min(limit, MAX_COLUMN_VALUES, MAX_VALUES_TOTAL // max_chars))
        row_nos = self.raw_table.df[ROW_NO_COLUMN].to_list()
        values = self.raw_table.df[column].to_list()
        if only_failed:
            # As the column is read: number cells with a decimal point, typed dates.
            parser = spec_for_column(
                self.specs[field_name], self.raw_table, column
            ).parser
        selected = []
        for row_no, raw in zip(row_nos, values, strict=True):
            if only_failed:
                result = parser.parse(raw)
                if result.ok:
                    continue
                error = clip_value(result.error)
                value = clip_value(raw, max_chars)
                selected.append({"row_no": row_no, "value": value, "error": error})
            else:
                value = clip_value(raw, max_chars)
                selected.append({"row_no": row_no, "value": value})
        return {
            "column": column,
            "total": len(selected),
            "values": selected[:limit],
            "truncated": len(selected) > limit,
        }

    @tool
    def probe_field(self, column: str, field_name: str) -> dict[str, T.Any]:
        """
        Measure how well one source column fits one target field, even a column
        that is not among the field's ranked candidates.

        :param column: exact source column name.
        :param field_name: target field.
        """
        unknown = self._unknown(column, field_name)
        if unknown is not None:
            return unknown
        candidate = assess_column(
            self.specs[field_name], self.raw_table, column, self.ranking_config
        )
        return candidate.model_dump()

    @tool
    def compare_columns(
        self, column_a: str, column_b: str, field_name: str
    ) -> dict[str, T.Any]:
        """
        Parse two source columns with one field's parser and compare them row
        by row. Counts rows where column_a is less than, equal to, or greater
        than column_b (earlier or later for dates); for fields without an order,
        only equal and different. Rows where either value is empty or does not
        parse are counted as not_comparable. Use it before saying one column is
        earlier, larger, or the same as another.

        :param column_a: exact source column name.
        :param column_b: exact source column name.
        :param field_name: target field whose parser reads both columns.
        """
        for column in (column_a, column_b):
            unknown = self._unknown(column, field_name)
            if unknown is not None:
                return unknown
        comparison = _compare_columns(
            self.specs[field_name], self.raw_table, column_a, column_b
        )
        return comparison.model_dump()

    def tools(self) -> list[T.Any]:
        """
        The tools to pass to the agent.
        """
        return [
            self.run_sql,
            self.get_column_values,
            self.probe_field,
            self.compare_columns,
        ]


def no_plan_returned(reason: str) -> MappingPlan:
    """
    The plan used when the agent ends without a valid answer: one issue, so the
    run stops at needs_review.
    """
    return MappingPlan(
        issues=[
            MappingIssue(
                field_name=None,
                kind="other",
                message=f"the mapping agent returned no plan: {reason}",
                suggestion="retry the upload; if it keeps failing, report it to the platform team",
            )
        ]
    )


def new_model(model: ModelSource) -> Model | str:
    """
    The model for one agent: a fresh one when the caller gave a factory,
    otherwise the given object or ID itself.
    """
    if callable(model):
        return model()
    return model


def new_agent(model: ModelSource, system_prompt: str, tools: list[T.Any]) -> Agent:
    """
    A Strands agent with the settings every agent here needs:

    - it never forgets: Strands' default quietly drops old messages and cuts
      old tool results, so an agent could decide on files it no longer sees.
      Here a conversation that outgrows the model fails instead;
    - its retries are spread out at random, so agents running in parallel do
      not hit a rate limit together again and again.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return Agent(
            model=new_model(model),
            system_prompt=system_prompt,
            tools=tools,
            callback_handler=None,
            conversation_manager=NullConversationManager(),
            retry_strategy=ModelRetryStrategy(
                backoff=ExponentialBackoff(base_delay=4, max_delay=240, jitter="full")
            ),
        )


def build_agent(
    session: OnboardingSession,
    model: ModelSource,
    *,
    agent_config: AgentConfig | None = None,
    validation_config: ValidationConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> Agent:
    """
    The factory of the Mapping Agent. Building it calls no model.

    :param model: a Strands model object, a model ID, or a function that makes
        a model; see :data:`ModelSource`.
    :param agent_config: prompt variables and templates.
    :param validation_config: the rules the plan is validated against; the
        prompt states the same rules.
    :param extra_tools: Strands tools added to the session's tools, for
        example a business-specific check. They appear in the prompt too.
    """
    tools = session.tools() + list(extra_tools or [])
    system_prompt = build_system_prompt(
        session.field_def_enum,
        tools,
        agent_config=agent_config,
        validation_config=validation_config,
        ranking_config=session.ranking_config,
    )
    return new_agent(model, system_prompt, tools)


def agent_run_from_metrics(
    metrics: T.Any,
    model_id: str | None = None,
    stop_reason: str = "",
    error: str | None = None,
) -> AgentRun:
    """
    Summarize Strands event loop metrics (``AgentResult.metrics`` or
    ``Agent.event_loop_metrics``) as an :class:`~.mapping_plan.AgentRun`.
    """
    usage = metrics.accumulated_usage or {}
    total_tokens = usage.get("totalTokens", 0)
    output_tokens = usage.get("outputTokens", 0)
    tools = [
        ToolUsage(
            name=name,
            calls=tool_metrics.call_count,
            errors=tool_metrics.error_count,
            seconds=tool_metrics.total_time,
        )
        for name, tool_metrics in metrics.tool_metrics.items()
    ]
    return AgentRun(
        model_id=model_id,
        stop_reason=stop_reason,
        turns=metrics.cycle_count,
        # Some providers leave cached tokens out of inputTokens.
        input_tokens=total_tokens - output_tokens,
        cache_read_tokens=usage.get("cacheReadInputTokens", 0),
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        seconds=sum(metrics.cycle_durations),
        tools=tools,
        error=error,
    )


def model_id_of(model: T.Any) -> str | None:
    """
    The model ID of a Strands model object or a model ID string, when known.
    """
    if isinstance(model, str):
        return model
    config = getattr(model, "config", None)
    if isinstance(config, dict):
        return config.get("model_id")
    return None


def _json_or_text(value: T.Any) -> T.Any:
    """
    Strands turns a tool's dict into JSON text; turn it back so logs stay readable.
    """
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


class ToolCallLog:
    """
    Records every tool call of one agent, with its arguments and its result.
    Add it to an agent with ``agent.add_hook(log.record, AfterToolCallEvent)``.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, T.Any]] = []

    def record(self, event: AfterToolCallEvent) -> None:
        """
        Strands hook: one finished tool call. Kept in memory, because an error
        raised in a hook would end the agent.
        """
        content = []
        for block in event.result.get("content", []):
            content.append(_json_or_text(block.get("json", block.get("text", ""))))
        result = content[0] if len(content) == 1 else content
        # Our tools report a bad argument in their result, which Strands counts
        # as a success.
        failed = isinstance(result, dict) and result.get("error") is not None
        entry = {
            "tool": event.tool_use["name"],
            "input": event.tool_use["input"],
            "ok": event.result.get("status") == "success" and not failed,
            "result": result,
        }
        text = json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > MAX_LOGGED_RESULT:
            entry["result"] = text[:MAX_LOGGED_RESULT]
            entry["truncated"] = True
        self.calls.append(entry)


def ask(
    agent: Agent, prompt: str, answer_model: type[AnswerT], *, max_turns: int
) -> tuple[AnswerT | None, AgentRun]:
    """
    Send one message to an agent and wait for its structured answer.

    The answer is None when the agent ends without one: it ran out of turns,
    wrote past the output token limit, outgrew the context window, or never
    filled the answer in correctly. Other failures, such as a network error,
    are raised. The run sums up every message sent to this agent so far.
    """
    error = None
    answer = None
    try:
        result = agent(
            prompt,
            structured_output_model=answer_model,
            limits={
                "turns": max_turns,
                "structured_output_attempts": MAX_ANSWER_ATTEMPTS,
            },
        )
        stop_reason = str(result.stop_reason)
        if isinstance(result.structured_output, answer_model):
            answer = result.structured_output
        else:
            error = f"stop reason {stop_reason}"
    except MaxTokensReachedException:
        stop_reason = "max_tokens"
        error = "the model reached its output token limit"
    except ContextWindowOverflowException:
        stop_reason = "context_overflow"
        error = "the conversation outgrew the model's context window"
    except StructuredOutputException as e:
        stop_reason = "invalid_answer"
        error = f"the model gave no valid answer: {e}"
    run = agent_run_from_metrics(
        agent.event_loop_metrics, model_id_of(agent.model), stop_reason, error
    )
    return answer, run


def try_ask(
    agent: Agent, prompt: str, answer_model: type[AnswerT], *, max_turns: int
) -> tuple[AnswerT | None, AgentRun]:
    """
    :func:`ask`, except that any failure ends up in ``AgentRun.error`` instead
    of being raised, so one agent cannot take the others' work down with it.
    """
    try:
        return ask(agent, prompt, answer_model, max_turns=max_turns)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        run = agent_run_from_metrics(
            agent.event_loop_metrics, model_id_of(agent.model), "exception", error
        )
        return None, run


def start(
    build: T.Callable[[], Agent],
    prompt: str,
    answer_model: type[AnswerT],
    *,
    max_turns: int,
) -> tuple[Agent | None, AnswerT | None, AgentRun]:
    """
    Build an agent and :func:`try_ask` it. Building can fail too, for example
    when a provider finds no credentials; that also ends up in the run.
    """
    try:
        agent = build()
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        return None, None, AgentRun(stop_reason="exception", error=error)
    answer, run = try_ask(agent, prompt, answer_model, max_turns=max_turns)
    return agent, answer, run


def sum_attempts(name: str, runs: list[AgentRun]) -> AgentRun:
    """
    One run for several attempts of the same agent: the cost of all of them,
    and the outcome of the last.
    """
    run = runs[-1]
    if len(runs) > 1:
        run = AgentRun.combine(runs, seconds=sum(r.seconds for r in runs))
        run.error = runs[-1].error
        run.parts = []
    run.name = name
    return run


def check_extra_tools(extra_tools: list[T.Any] | None, reserved: list[T.Any]) -> None:
    """
    Refuse a caller's tool that has the name of a built-in one: Strands would
    silently replace it.

    :param reserved: built-in tools, and the answer models, whose names Strands
        also uses as tool names.
    :raises ValueError: on a clash, or when two extra tools share a name.
    """
    taken = set()
    for item in reserved:
        name = getattr(item, "tool_name", None) or getattr(item, "__name__", "")
        taken.add(name.replace("-", "_"))
    for item in extra_tools or []:
        name = getattr(item, "tool_name", None)
        if name is None:
            continue  # a tool provider, whose names are not known yet
        if name.replace("-", "_") in taken:
            raise ValueError(f"the tool name {name!r} is taken; rename the extra tool")
        taken.add(name.replace("-", "_"))


def run_mapping_agent(
    session: OnboardingSession,
    context: MappingContext,
    model: ModelSource,
    *,
    agent_config: AgentConfig | None = None,
    validation_config: ValidationConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> MappingOutcome:
    """
    Ask one agent for the whole Mapping Plan, and report the run's cost.
    Parameters as in :func:`build_agent`.
    """
    if agent_config is None:
        agent_config = AgentConfig()
    agent = build_agent(
        session,
        model,
        agent_config=agent_config,
        validation_config=validation_config,
        extra_tools=extra_tools,
    )
    answer, run = ask(
        agent,
        build_user_prompt(context, agent_config),
        AgentAnswer,
        max_turns=agent_config.max_turns,
    )
    run.name = "mapping"
    if answer is None:
        return MappingOutcome(plan=no_plan_returned(run.error), agent_run=run)
    plan = plan_from_answer(session.field_def_enum, answer)
    return MappingOutcome(plan=plan, agent_run=run)
