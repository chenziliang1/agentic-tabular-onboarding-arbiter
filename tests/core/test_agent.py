import json
import types
import typing as T

import pytest
from pydantic import ValidationError
from strands import tool
from strands.hooks import AfterToolCallEvent
from strands.types.exceptions import MaxTokensReachedException

from onboarding_arbiter.core.agent import (
    DEFAULT_SYSTEM_PROMPT_TEMPLATE,
    DEFAULT_USER_PROMPT_TEMPLATE,
    MAX_LISTED_NAMES,
    MAX_LOGGED_RESULT,
    MAX_SQL_RESULT_CHARS,
    AgentAnswer,
    AgentConfig,
    DecisionIssueKind,
    FieldDecision,
    OnboardingSession,
    ToolCallLog,
    agent_run_from_metrics,
    build_agent,
    build_system_prompt,
    build_user_prompt,
    fit_sql_result,
    json_chars,
    model_id_of,
    plan_from_answer,
    run_mapping_agent,
    tool_summary,
    try_ask,
)
from onboarding_arbiter.core.candidates import (
    MappingContext,
    RankingConfig,
    build_mapping_context,
)
from onboarding_arbiter.core.mapping_plan import IssueKind
from onboarding_arbiter.core.plan_validation import (
    ValidationConfig,
)
from onboarding_arbiter.core.read_table import clip_value
from onboarding_arbiter.core.templating import (
    describe_model,
    docstring_paragraph,
)
from onboarding_arbiter.core.workspace import SqlResult, Workspace
from tests.fixtures import (
    make_fields,
    note_spec,
    order_date_spec,
    order_id_spec,
    quantity_spec,
    write_table,
)
from tests.scripted_model import ScriptedModel, call

MODEL = ScriptedModel(lambda turn: "unused")

#: quantity overrides the review threshold, as a use case might.
FIELDS = make_fields(
    order_id_spec(),
    order_date_spec(),
    quantity_spec(review_threshold=0.85),
    note_spec(),
)

#: Row 2 has a bad quantity, row 3 an unsupported order date.
TABLE = (
    "ID\tOrder Date\tShip Date\tQty\tStatus\n"
    "A1\t2026-10-01\t2026-10-02\t3\tdone\n"
    "A2\t2026-10-05\t2026-10-06\tbad\t\n"
    "A3\t2026.10.07\t2026-10-08\t5\topen\n"
    "A4\t2026-10-09\t2026-10-09\t7\t\n"
)


@pytest.fixture
def session(tmp_path):
    raw_table = write_table(tmp_path, TABLE)
    with Workspace(raw_table) as workspace:
        yield OnboardingSession(FIELDS, raw_table, workspace)


@tool
def lookup_sku(sku: str) -> str:
    """
    Look up a product by SKU.

    :param sku: the SKU.
    """
    return sku


def test_default_templates_exist():
    assert DEFAULT_SYSTEM_PROMPT_TEMPLATE.exists()
    assert DEFAULT_USER_PROMPT_TEMPLATE.exists()


def test_decision_issue_kinds_follow_issue_kinds():
    """
    The agent can raise every issue kind except those of plan validation, plus "none".
    """
    agent_kinds = set(T.get_args(DecisionIssueKind))
    validation_only = {"order_conflict", "sum_conflict", "invalid_plan"}
    assert agent_kinds == set(T.get_args(IssueKind)) - validation_only | {"none"}


def test_tool_summary(session):
    summary = tool_summary(session.compare_columns)
    assert summary["name"] == "compare_columns"
    assert summary["description"].startswith("Parse two source columns")
    assert "\n" not in summary["description"]
    assert tool_summary(lookup_sku) == {
        "name": "lookup_sku",
        "description": "Look up a product by SKU.",
    }


def test_agent_config_defaults():
    config = AgentConfig()
    assert config.max_turns == 30
    assert config.cross_field_notes == []
    with pytest.raises(ValidationError):
        AgentConfig(max_turns=0)


class TestBuildSystemPrompt:
    def test_default(self, session):
        prompt = build_system_prompt(FIELDS, session.tools())
        assert prompt.startswith("You map the columns of a user-uploaded table")
        for heading in [
            "## What you receive",
            "## Tools",
            "## How to decide",
            "## Confidence",
            "## Your answer",
            "## Target fields",
        ]:
            assert heading in prompt
        assert "- `compare_columns`: Parse two source columns" in prompt
        assert "Shortlists hold up to 7 compatible candidates, up to 8 more" in prompt
        assert "2. One source column feeds at most one field." in prompt
        assert "- 0.7 to 0.9: a good fit" in prompt
        assert "- Below 0.7: you are not sure." in prompt
        assert "field_name: order_id" in prompt
        assert "review threshold: 0.85" in prompt  # quantity overrides it
        assert "## Facts about how fields relate" not in prompt
        assert "## Additional instructions" not in prompt

    def test_rules_and_notes(self, session):
        prompt = build_system_prompt(
            FIELDS,
            session.tools() + [lookup_sku],
            agent_config=AgentConfig(
                cross_field_notes=["order_date is never later than the ship date."],
                extra_instructions=["Prefer columns whose names are in English."],
            ),
            validation_config=ValidationConfig(
                review_threshold=0.95, allow_column_reuse=True
            ),
            ranking_config=RankingConfig(max_candidates=3, max_tied=0),
        )
        assert "- `lookup_sku`: Look up a product by SKU." in prompt
        assert "Shortlists hold up to 3 compatible candidates, up to 0 more" in prompt
        assert "2. One source column may feed more than one field" in prompt
        assert "to 0.9: a good fit" not in prompt  # threshold above 0.9
        assert "- Below 0.95: you are not sure." in prompt
        assert "## Facts about how fields relate" in prompt
        assert "- order_date is never later than the ship date." in prompt
        assert (
            "## Additional instructions\n\n- Prefer columns whose names are in English."
            in prompt
        )

    def test_custom_template(self, session, tmp_path):
        template = tmp_path / "prompt.md.jinja"
        template.write_text(
            "{{ specs | length }} fields, {{ tools | length }} tools", encoding="utf-8"
        )
        config = AgentConfig(system_prompt_template=template)
        assert (
            build_system_prompt(FIELDS, session.tools(), agent_config=config)
            == "4 fields, 4 tools\n"
        )

    def test_describes_the_mapping_context_from_the_model(self, session):
        prompt = build_system_prompt(FIELDS, session.tools())
        assert describe_model(MappingContext) in prompt
        assert docstring_paragraph(MappingContext) in prompt


class TestBuildUserPrompt:
    def test_default(self, session):
        context = build_mapping_context(FIELDS, session.raw_table)
        prompt = build_user_prompt(context)
        assert prompt.startswith(
            "Here is the Mapping Context of the uploaded file.\n\n```json\n{"
        )
        assert prompt.endswith("Decide every target field for this file.\n")
        assert '"field_name": "order_id"' in prompt

    def test_custom_template(self, session, tmp_path):
        context = build_mapping_context(FIELDS, session.raw_table)
        template = tmp_path / "user.md.jinja"
        template.write_text("{{ context_json | length > 100 }}", encoding="utf-8")
        assert (
            build_user_prompt(context, AgentConfig(user_prompt_template=template))
            == "True\n"
        )


class TestTools:
    def test_session(self, session):
        assert session.field_def_enum is FIELDS
        assert session.ranking_config == RankingConfig()
        assert list(session.specs) == ["order_id", "order_date", "quantity", "note"]

    def test_run_sql(self, session):
        result = session.run_sql("SELECT COUNT(*) AS n FROM raw WHERE \"Status\" = ''")
        assert result["rows"] == [[2]]
        assert result["error"] is None
        assert session.run_sql("DELETE FROM raw")["error"]

    def test_get_column_values(self, session):
        result = session.get_column_values("Qty", limit=2)
        assert result["total"] == 4
        assert result["values"] == [
            {"row_no": 1, "value": "3"},
            {"row_no": 2, "value": "bad"},
        ]
        assert result["truncated"] is True

    def test_get_column_values_only_failed(self, session):
        result = session.get_column_values(
            "Qty", field_name="quantity", only_failed=True
        )
        assert result["total"] == 1
        assert result["values"][0]["row_no"] == 2
        assert result["values"][0]["error"]
        assert result["truncated"] is False

    def test_get_column_values_limit_clamped(self, session):
        assert len(session.get_column_values("Qty", limit=0)["values"]) == 1
        assert len(session.get_column_values("Qty", limit=1000)["values"]) == 4

    def test_long_values_can_be_read_whole(self, tmp_path):
        raw_table = write_table(tmp_path, "ID\tText\n" + f"A1\t{'x' * 4000}\n" * 20)
        with Workspace(raw_table) as workspace:
            session = OnboardingSession(FIELDS, raw_table, workspace)
            cut = session.get_column_values("Text")
            assert len(cut["values"]) == 20
            assert cut["values"][0]["value"].startswith("x" * 300 + "…")
            whole = session.get_column_values("Text", limit=100, max_chars=5000)
            assert whole["values"][0]["value"] == "x" * 4000
            # Fewer values, so that one call cannot flood the conversation.
            assert (len(whole["values"]), whole["total"]) == (12, 20)
            assert whole["truncated"] is True
            none = session.get_column_values("Text", max_chars=0)
            assert none["values"][0]["value"].startswith("x…")

    @pytest.mark.parametrize(
        "kwargs, text",
        [
            ({"column": "Nope"}, "unknown column"),
            ({"column": "Qty", "field_name": "nope"}, "unknown field"),
            ({"column": "Qty", "only_failed": True}, "needs a field_name"),
        ],
    )
    def test_get_column_values_errors(self, session, kwargs, text):
        assert text in session.get_column_values(**kwargs)["error"]

    def test_probe_field(self, session):
        evidence = session.probe_field("Ship Date", "order_date")
        assert evidence["column"] == "Ship Date"
        assert evidence["name_tier"] == 2
        assert evidence["parse_rate"] == 1.0
        assert evidence["compatibility"] == "compatible"
        assert (
            session.probe_field("Status", "quantity")["compatibility"] == "incompatible"
        )
        assert "unknown column" in session.probe_field("Nope", "order_date")["error"]

    def test_probe_field_threshold_override(self, session):
        spec = session.specs["order_date"].model_copy(update={"fuzzy_threshold": 0.0})
        session.specs["order_date"] = spec
        assert session.probe_field("Qty", "order_date")["name_tier"] == 3

    def test_compare_columns(self, session):
        result = session.compare_columns("Order Date", "Ship Date", "order_date")
        assert result["not_comparable"] == 1  # row 3's order date does not parse
        assert result["counts"] == {
            "a_less_than_b": 2,
            "a_equal_b": 1,
            "a_greater_than_b": 0,
        }
        assert result["compared_rows"] == 3

    def test_compare_columns_unordered(self, session):
        result = session.compare_columns("ID", "Status", "order_id")
        assert result["counts"] == {"a_equal_b": 0, "a_differs_from_b": 2}
        assert result["not_comparable"] == 2  # two empty statuses

    @pytest.mark.parametrize(
        "args, text",
        [
            (("Nope", "Qty", "quantity"), "unknown column"),
            (("Qty", "Nope", "quantity"), "unknown column"),
            (("Qty", "Qty", "nope"), "unknown field"),
        ],
    )
    def test_compare_columns_errors(self, session, args, text):
        assert text in session.compare_columns(*args)["error"]

    def test_run_sql_keeps_a_wide_result_short(self, tmp_path):
        """200 rows of 80 long cells would be about 2 million characters."""
        header = "\t".join(f"Column {i}" for i in range(80))
        rows = [
            "\t".join(f"{n}:{i}:" + "x" * 400 for i in range(80)) for n in range(1, 201)
        ]
        raw_table = write_table(tmp_path, "\n".join([header, *rows]) + "\n")
        with Workspace(raw_table) as workspace:
            session = OnboardingSession(FIELDS, raw_table, workspace)
            result = session.run_sql("SELECT * FROM raw", limit=200)
            shown = len(result["rows"])
            after = f'SELECT * FROM raw WHERE "_row_no" = {shown + 1}'
            next_row = session.run_sql(after)["rows"][0]
            narrow = session.run_sql(
                'SELECT "_row_no", substr("Column 3", 1, 20) FROM raw', limit=200
            )
        assert json_chars(result) <= MAX_SQL_RESULT_CHARS
        assert result["truncated"] is True
        assert result["columns"] == ["_row_no", *raw_table.columns]
        # Whole rows, in order, each cell cut as usual.
        assert 0 < shown < 200
        assert [row[0] for row in result["rows"]] == list(range(1, shown + 1))
        assert all(len(row) == 81 for row in result["rows"])
        assert result["rows"][0][1] == clip_value("1:0:" + "x" * 400)
        assert result["note"].startswith(f"Returned the first {shown} of 200 rows")
        assert "substr()" in result["note"]
        # The next row would not have fit.
        assert json_chars(result) + 2 + json_chars(next_row) > MAX_SQL_RESULT_CHARS
        # Fewer columns and shorter values: every row.
        assert len(narrow["rows"]) == 200
        assert narrow["truncated"] is False
        assert "note" not in narrow

    def test_fit_sql_result(self):
        result = SqlResult(columns=["a", "b"], rows=[["x" * 200, n] for n in range(5)])
        assert fit_sql_result(result) == result.model_dump()
        assert "note" not in fit_sql_result(result)
        cut = fit_sql_result(result, max_chars=1_000)
        assert json_chars(cut) <= 1_000
        kept = len(cut["rows"])
        assert 0 < kept < 5
        assert cut["rows"] == result.rows[:kept]
        assert cut["truncated"] is True
        assert cut["note"].startswith(f"Returned the first {kept} of 5 rows")
        assert json_chars(cut) + 2 + json_chars(result.rows[kept]) > 1_000
        # A single row too long for a result: none comes back, and the note says why.
        none = fit_sql_result(result, max_chars=400)
        assert (none["rows"], none["truncated"]) == ([], True)
        assert none["note"].startswith("Returned no rows: even one would pass 400")
        assert "substr()" in none["note"]
        assert "OFFSET" not in none["note"]
        # The query had more rows than it fetched: the note does not say that
        # those were all.
        more = result.model_copy(update={"truncated": True})
        assert fit_sql_result(more, max_chars=1_000)["note"].startswith(
            f"Returned the first {kept} of more than 5 rows"
        )
        # Column names alone too long.
        wide = SqlResult(columns=["c" * 100] * 10, rows=[[1] * 10])
        error = fit_sql_result(wide, max_chars=500)["error"]
        assert error.startswith(
            "the result's 10 column names alone take 1040 characters"
        )
        assert fit_sql_result(SqlResult(error="no such table: x")) == {
            "columns": [],
            "rows": [],
            "truncated": False,
            "error": "no such table: x",
        }

    def test_run_sql_states_its_size_limit(self, session):
        assert (
            f"up to {MAX_SQL_RESULT_CHARS} characters"
            in tool_summary(session.run_sql)["description"]
        )

    def test_unknown_column_of_many_lists_the_most_alike(self, tmp_path):
        names = [f"Measurement number {i}" for i in range(400)]
        raw_table = write_table(
            tmp_path, "\t".join(names) + "\n" + "\t".join(["1"] * 400) + "\n"
        )
        with Workspace(raw_table) as workspace:
            session = OnboardingSession(FIELDS, raw_table, workspace)
            error = session.probe_field("measurement number 317", "quantity")["error"]
        assert len(error) < MAX_LISTED_NAMES
        assert "of the 400 columns, these are the most alike" in error
        assert "'Measurement number 317'" in error

    def test_unknown_column_of_few_lists_them_all(self, session):
        error = session.probe_field("Nope", "quantity")["error"]
        assert error == (
            "unknown column 'Nope'; columns are "
            "['ID', 'Order Date', 'Ship Date', 'Qty', 'Status']"
        )

    def test_tools_list(self, session):
        names = [t.tool_name for t in session.tools()]
        assert names == [
            "run_sql",
            "get_column_values",
            "probe_field",
            "compare_columns",
        ]


def test_build_agent(session):
    agent = build_agent(session, MODEL)
    assert sorted(agent.tool_names) == [
        "compare_columns",
        "get_column_values",
        "probe_field",
        "run_sql",
    ]
    assert agent.system_prompt == build_system_prompt(FIELDS, session.tools())


def test_build_agent_with_extra_tools_and_rules(session):
    validation = ValidationConfig(allow_column_reuse=True)
    agent = build_agent(
        session,
        MODEL,
        validation_config=validation,
        extra_tools=[lookup_sku],
    )
    assert "lookup_sku" in agent.tool_names
    assert "- `lookup_sku`: Look up a product by SKU." in agent.system_prompt
    assert "may feed more than one field" in agent.system_prompt


def decision(
    field_name: str, source: str | None, kind: str = "none", **kwargs
) -> FieldDecision:
    return FieldDecision(
        **{
            "field_name": field_name,
            "source_column": source,
            "confidence": 0.9,
            "rationale": "why",
            "issue_kind": kind,
            **kwargs,
        }
    )


class TestAgentAnswer:
    def test_null_lists_become_empty(self):
        """
        Some models send null for a list; it is read as an empty list.
        """
        assert AgentAnswer.model_validate({"decisions": None}).decisions == []
        item = FieldDecision.model_validate(
            {
                "field_name": "x",
                "confidence": 1,
                "rationale": "r",
                "issue_candidates": None,
            }
        )
        assert item.issue_candidates == []
        assert item.source_column is None
        assert item.issue_kind == "none"

    def test_plan_from_answer(self):
        answer = AgentAnswer(
            decisions=[
                decision("order_id", "ID"),
                decision(
                    "order_date",
                    None,
                    "ambiguous",
                    issue_candidates=["Order Date", "Ship Date"],
                    suggestion="rename",
                ),
                decision("quantity", None, "no_candidate"),  # required: stays an issue
                decision("note", None, "no_candidate"),  # optional: no column is fine
            ]
        )
        plan = plan_from_answer(FIELDS, answer)
        assert [(m.field_name, m.source_column) for m in plan.mappings] == [
            ("order_id", "ID"),
            ("note", None),
        ]
        assert [(i.field_name, i.kind) for i in plan.issues] == [
            ("order_date", "ambiguous"),
            ("quantity", "no_candidate"),
        ]
        assert plan.issues[0].candidates == ["Order Date", "Ship Date"]
        assert plan.issues[0].message == "why"
        assert plan.issues[0].suggestion == "rename"

    def test_leaning_column_joins_the_candidates(self):
        answer = AgentAnswer(
            decisions=[
                decision("order_date", "B", "ambiguous", issue_candidates=["A", "B"])
            ]
        )
        assert plan_from_answer(FIELDS, answer).issues[0].candidates == ["B", "A"]

    @pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
    def test_every_decision_carries_a_reason(self, blank):
        with pytest.raises(ValidationError, match="at least 1 character"):
            decision("order_id", "ID", rationale=blank)
        with pytest.raises(ValidationError):
            decision("quantity", None, "ambiguous", rationale=blank)

    def test_a_reason_is_kept_without_its_blanks(self):
        assert (
            decision("order_id", "ID", rationale="  the name  ").rationale == "the name"
        )

    def test_unknown_field_kept_for_validation(self):
        plan = plan_from_answer(
            FIELDS, AgentAnswer(decisions=[decision("ghost", None, "no_candidate")])
        )
        assert [(i.field_name, i.kind) for i in plan.issues] == [
            ("ghost", "no_candidate")
        ]


def fake_metrics(tool_names=("probe_field",)):
    tool_metrics = {
        name: types.SimpleNamespace(call_count=2, error_count=1, total_time=0.5)
        for name in tool_names
    }
    return types.SimpleNamespace(
        accumulated_usage={
            "inputTokens": 900,
            "outputTokens": 100,
            "totalTokens": 1000,
        },
        tool_metrics=tool_metrics,
        cycle_count=4,
        cycle_durations=[1.0, 2.5],
    )


def test_agent_run_from_metrics():
    run = agent_run_from_metrics(fake_metrics(), model_id="m", stop_reason="end_turn")
    assert run.model_id == "m"
    assert run.turns == 4
    assert (run.input_tokens, run.output_tokens, run.total_tokens) == (900, 100, 1000)
    assert run.seconds == 3.5
    assert run.tools[0].name == "probe_field"
    assert run.tool_calls == 2
    assert run.error is None
    empty = types.SimpleNamespace(
        accumulated_usage=None, tool_metrics={}, cycle_count=0, cycle_durations=[]
    )
    assert agent_run_from_metrics(empty, error="boom").total_tokens == 0


def test_model_id_of():
    assert model_id_of("us.amazon.nova-2-lite-v1:0") == "us.amazon.nova-2-lite-v1:0"
    assert model_id_of(types.SimpleNamespace(config={"model_id": "x"})) == "x"
    assert model_id_of(object()) is None


ANSWER = {
    "decisions": [
        {
            "field_name": name,
            "source_column": column,
            "confidence": 0.95,
            "rationale": "r",
        }
        for name, column in [
            ("order_id", "ID"),
            ("order_date", "Order Date"),
            ("quantity", "Qty"),
            ("note", None),
        ]
    ]
}


class TestRunMappingAgent:
    """The real agent loop, driven by a scripted model."""

    def run(self, session, script, **kwargs):
        context = build_mapping_context(FIELDS, session.raw_table)
        return run_mapping_agent(session, context, ScriptedModel(script), **kwargs)

    def test_explores_then_answers(self, session):
        seen = []

        def script(turn):
            if turn.number == 1:
                return [
                    call("run_sql", query="SELECT count(*) FROM raw"),
                    call("probe_field", column="ID", field_name="order_id"),
                ]
            seen.append(turn.messages[-1]["content"])
            return [call("AgentAnswer", **ANSWER)]

        outcome = self.run(session, script)
        assert outcome.plan.is_resolved
        assert outcome.plan.get_mapping("order_date").source_column == "Order Date"
        run = outcome.agent_run
        assert (run.name, run.model_id, run.error) == ("mapping", "scripted", None)
        assert run.total_tokens == 22
        # Tools run in worker threads, where a connection bound to one thread fails.
        sql_result = str(seen[0][0]["toolResult"])
        assert '"rows": [[4]]' in sql_result, sql_result

    def test_out_of_turns(self, session):
        def script(turn):
            return [call("run_sql", query="SELECT 1")]

        outcome = self.run(session, script, agent_config=AgentConfig(max_turns=2))
        assert [i.kind for i in outcome.plan.issues] == ["other"]
        assert outcome.agent_run.error == "stop reason limit_turns"

    def test_an_answer_without_a_reason_is_asked_again(self, session):
        blank = {"decisions": [{**d, "rationale": " "} for d in ANSWER["decisions"]]}
        replies = iter(
            [[call("AgentAnswer", **blank)], [call("AgentAnswer", **ANSWER)]]
        )
        outcome = self.run(session, lambda turn: next(replies))
        assert outcome.plan.is_resolved
        assert {m.rationale for m in outcome.plan.mappings} == {"r"}

    def test_never_a_valid_answer(self, session):
        outcome = self.run(session, lambda turn: [call("AgentAnswer", decisions="x")])
        assert [i.kind for i in outcome.plan.issues] == ["other"]
        assert outcome.agent_run.error is not None

    def test_output_token_limit(self, session):
        outcome = self.run(session, lambda turn: MaxTokensReachedException("too long"))
        assert outcome.agent_run.stop_reason == "max_tokens"
        assert "output token limit" in outcome.plan.issues[0].message

    def test_other_failures_are_raised(self, session):
        with pytest.raises(ConnectionError):
            self.run(session, lambda turn: ConnectionError("no network"))


def test_tool_call_log(session):
    log = ToolCallLog()

    def script(turn):
        if turn.number == 1:
            return [call("get_column_values", column="Qty", limit=1), call("run_sql")]
        return "done"

    agent = build_agent(session, ScriptedModel(script))
    agent.add_hook(log.record, AfterToolCallEvent)
    agent("go")
    by_tool = {entry["tool"]: entry for entry in log.calls}
    assert by_tool["get_column_values"]["input"] == {"column": "Qty", "limit": 1}
    result = by_tool["get_column_values"]["result"]
    assert result["values"] == [{"row_no": 1, "value": "3"}]
    assert by_tool["get_column_values"]["ok"] is True
    assert by_tool["run_sql"]["ok"] is False  # the query argument is missing


def test_tool_call_log_sees_errors_and_caps_results(session):
    log = ToolCallLog()

    def script(turn):
        if turn.number == 1:
            wide = """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n
                LIMIT 50) SELECT hex(zeroblob(100)) AS x FROM n"""
            return [
                call("probe_field", column="?", field_name="note"),
                call("run_sql", query=wide),
            ]
        return "done"

    agent = build_agent(session, ScriptedModel(script))
    agent.add_hook(log.record, AfterToolCallEvent)
    agent("go")
    by_tool = {entry["tool"]: entry for entry in log.calls}
    assert by_tool["probe_field"]["ok"] is False  # Strands alone calls it a success
    assert by_tool["run_sql"]["truncated"] is True
    assert len(by_tool["run_sql"]["result"]) == MAX_LOGGED_RESULT


def test_old_messages_are_never_dropped(session):
    """Strands' default forgets messages beyond 40; a decision must see them all."""
    lengths = []

    def script(turn):
        lengths.append(len(turn.messages))
        if turn.number <= 25:
            return [call("run_sql", query="SELECT 1")]
        return "done"

    agent = build_agent(session, ScriptedModel(script))
    agent("first question")
    agent("second question")
    assert lengths[-1] == 53


def test_model_factory_makes_one_model_per_agent(session):
    made = []

    def factory():
        made.append(ScriptedModel(lambda turn: "done"))
        return made[-1]

    agents = [build_agent(session, factory) for _ in range(2)]
    assert [agent.model for agent in agents] == made


def test_try_ask_reports_any_failure(session):
    agent = build_agent(session, ScriptedModel(lambda turn: ConnectionError("down")))
    answer, run = try_ask(agent, "go", AgentAnswer, max_turns=3)
    assert answer is None
    assert run.stop_reason == "exception"
    assert "down" in run.error


def test_long_cells_are_cut_for_the_agent_only(tmp_path):
    """One huge cell would otherwise fill the context of every agent."""
    huge = "x" * 500_000
    fields = make_fields(order_id_spec(), quantity_spec(), note_spec())
    raw_table = write_table(tmp_path, f"ID\tQty\tMemo\nA1\t{huge}\t{huge}\n")
    context = build_mapping_context(fields, raw_table)
    assert len(context.model_dump_json()) < 8_000
    with Workspace(raw_table) as workspace:
        tools = OnboardingSession(fields, raw_table, workspace)
        results = [
            tools.run_sql(query='SELECT "Memo" FROM raw'),
            tools.get_column_values(column="Memo"),
            tools.get_column_values(
                column="Qty", field_name="quantity", only_failed=True
            ),
            tools.probe_field(column="Qty", field_name="quantity"),
            tools.compare_columns(column_a="Memo", column_b="Qty", field_name="note"),
        ]
        rest = tools.run_sql(query='SELECT substr("Memo", 400, 5) FROM raw')
    for result in results:
        text = json.dumps(result, ensure_ascii=False)
        assert "[500000 characters in all]" in text
        assert len(text) < 3_000
    assert rest["rows"] == [["xxxxx"]]
    assert len(raw_table.df["Memo"][0]) == 500_000
