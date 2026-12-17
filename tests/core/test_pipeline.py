import enum
from pathlib import Path

import pytest
from strands import tool

from onboarding_arbiter.core.agent import AgentConfig
from onboarding_arbiter.core.field_agent import SubagentsFailedError
from onboarding_arbiter.core.field_spec import FieldDefEnumError
from onboarding_arbiter.core.mapping_plan import (
    AgentRun,
    MappingIssue,
    MappingOutcome,
    MappingPlan,
)
from onboarding_arbiter.core.pipeline import (
    OnboardingConfig,
    fixed_plan_step,
    onboard,
    single_mapping_step,
)
from onboarding_arbiter.core.plan_validation import (
    FieldSizes,
    FieldSum,
    ValidationConfig,
)
from tests.agents import decide, field_of, read_all, report
from tests.fixtures import (
    make_fields,
    mapping,
    order_id_spec,
    plan_of,
    quantity_spec,
    write_file,
)
from tests.scripted_model import ScriptedModel

FIELDS = make_fields()
PLAN = plan_of(order_id="ID", quantity="Qty", note="Memo")


@tool
def one_more_tool() -> dict:
    """A tool of the caller's."""
    return {}


@pytest.fixture
def path(tmp_path) -> Path:
    # Row 2's quantity does not parse: 80% parse, just enough to map the column.
    return write_file(
        tmp_path,
        "ID\tQty\tMemo\nA1\t1\tx\nA2\tbad\ty\nA3\t3\t\nA4\t4\tz\nA5\t5\tw\n",
    )


def test_fixed_plan_step(path):
    calls = []

    def step(session, context):
        # The step sees a live workspace, the schema, and the ranked context.
        calls.append(session.run_sql("SELECT COUNT(*) FROM raw")["rows"][0][0])
        assert session.field_def_enum is FIELDS
        assert context.n_rows == 5
        return fixed_plan_step(PLAN)(session, context)

    result = onboard(FIELDS, path, mapping_step=step)
    assert calls == [5]
    assert result.status == "partial"  # row 2 is set aside
    assert result.source_path == str(path)
    assert result.context.n_rows == 5
    assert result.agent_run is None


def test_config_is_used(path):
    config = OnboardingConfig(validation=ValidationConfig(review_threshold=0.99))
    result = onboard(
        FIELDS,
        path,
        mapping_step=fixed_plan_step(PLAN),
        onboarding_config=config,
        file_format="tsv",
    )
    assert result.status == "needs_review"  # confidence 0.95 < 0.99


def test_model_and_step_are_exclusive(path):
    with pytest.raises(ValueError):
        onboard(FIELDS, path)
    with pytest.raises(ValueError):
        onboard(FIELDS, path, model="m", mapping_step=fixed_plan_step(PLAN))


def test_extra_tools_need_a_model(path):
    with pytest.raises(ValueError):
        onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN), extra_tools=["t"])


def test_invalid_schema_rejected(path):
    bad = enum.Enum("Bad", {"x": 1})
    with pytest.raises(FieldDefEnumError):
        onboard(bad, path, mapping_step=fixed_plan_step(PLAN))


def test_contradicting_arguments(path):
    for arguments in (
        dict(mapping_step=fixed_plan_step(PLAN), arbiter_model="m"),
        dict(model="m", mode="single", arbiter_model="m"),
        dict(model="m", mode="other"),
    ):
        with pytest.raises(ValueError):
            onboard(FIELDS, path, **arguments)


ANSWERS = {"order_id": "ID", "quantity": "Qty", "note": "Memo"}


def agents(turn):
    """Every agent of both modes, answering correctly."""
    field = field_of(turn)
    if field is not None:
        return report(ANSWERS[field])
    if "You are the arbiter" in turn.system_prompt and turn.number == 1:
        return read_all(turn)
    return decide(**ANSWERS)


class TestRelations:
    """Field orders and field sums: told to every agent, checked before any runs."""

    FIELDS = make_fields(
        order_id_spec(),
        *(
            quantity_spec(field_name=name, display_name=name, candidate_columns=())
            for name in ("a", "b", "c")
        ),
    )
    ANSWERS = {"order_id": "ID", "a": "A", "b": "B", "c": "C"}

    def run(self, tmp_path, mode, validation):
        def script(turn):
            field = field_of(turn)
            if field is not None:
                return report(self.ANSWERS[field])
            if mode == "arbitrated" and turn.number == 1:
                return read_all(turn)
            return decide(**self.ANSWERS)

        self.model = ScriptedModel(script)
        return onboard(
            self.FIELDS,
            write_file(tmp_path, "ID\tA\tB\tC\n1\t2\t3\t5\n"),
            model=self.model,
            mode=mode,
            runs_dir=tmp_path / "runs",
            onboarding_config=OnboardingConfig(validation=validation),
        )

    @pytest.mark.parametrize("mode", ["single", "arbitrated"])
    def test_every_agent_is_told(self, tmp_path, mode):
        validation = ValidationConfig(
            field_orders=[("a", "b")],
            field_sums=[FieldSum(parts=("a", "b"), total="c")],
            field_sizes=[FieldSizes(smallest_first=("b", "c"))],
        )
        assert self.run(tmp_path, mode, validation).status == "success"
        assert self.model.turns
        for turn in self.model.turns:
            assert "- a is never larger than b.\n" in turn.system_prompt
            assert "- a plus b equals c in every row.\n" in turn.system_prompt
            assert (
                "- b is never larger than c, ignoring the sign.\n" in turn.system_prompt
            )

    @pytest.mark.parametrize("mode", ["single", "arbitrated"])
    @pytest.mark.parametrize(
        "rules",
        [
            dict(field_orders=[("a", "typo")]),
            dict(field_sums=[FieldSum(parts=("a", "typo"), total="c")]),
            dict(field_sizes=[FieldSizes(smallest_first=("a", "typo"))]),
        ],
    )
    def test_a_misspelled_rule_costs_nothing(self, tmp_path, mode, rules):
        with pytest.raises(ValueError, match="unknown fields"):
            self.run(tmp_path, mode, ValidationConfig(**rules))
        assert self.model.turns == []


@pytest.mark.parametrize("extra_tools", [None, [one_more_tool]])
def test_arbitrated(path, tmp_path, extra_tools):
    model, arbiter = ScriptedModel(agents, "small"), ScriptedModel(agents, "large")
    config = OnboardingConfig(agent=AgentConfig(cross_field_notes=["a fact"]))
    result = onboard(
        FIELDS,
        path,
        model=model,
        arbiter_model=arbiter,
        runs_dir=tmp_path / "runs",
        onboarding_config=config,
        extra_tools=extra_tools,
    )
    assert result.status == "partial"
    assert [r.outcome for r in result.rulings] == ["agreed"] * 3
    assert (len(model.turns), len(arbiter.turns)) == (3, 2)
    for turn in model.turns + arbiter.turns:
        assert "a fact" in turn.system_prompt
        assert ("one_more_tool" in turn.tool_names) == bool(extra_tools)

    run = result.agent_run
    assert [part.name for part in run.parts] == [
        "field:order_id",
        "field:quantity",
        "field:note",
        "arbiter",
    ]
    assert run.total_tokens == sum(part.total_tokens for part in run.parts) > 0
    assert run.model_id == "small, large"

    assert result.run_dir.parent == tmp_path / "runs"
    final = (result.run_dir / "arbitration/final_plan.json").read_text()
    assert MappingPlan.model_validate_json(final) == result.plan


def test_plan_validation_still_runs_after_the_arbiter(tmp_path):
    """Repeated identifiers: every agent agrees on the column, code objects."""
    path = write_file(tmp_path, "ID\tQty\tMemo\nA1\t1\tx\nA1\t2\ty\n")
    result = onboard(
        FIELDS, path, model=ScriptedModel(agents), runs_dir=tmp_path / "runs"
    )
    assert result.status == "needs_review"
    assert [i.kind for i in result.plan.issues] == ["duplicate_identifier"]
    final = (result.run_dir / "arbitration/final_plan.json").read_text()
    assert "duplicate_identifier" in final


def named(name):
    return tool(name=name, description="mine")(lambda: {})


@pytest.mark.parametrize(
    "name, modes",
    [
        ("run_sql", ["single", "arbitrated"]),
        ("AgentAnswer", ["single", "arbitrated"]),
        ("read-files", ["arbitrated"]),
        ("write_note", ["arbitrated"]),
        ("FieldReport", ["arbitrated"]),
    ],
)
def test_extra_tools_cannot_replace_built_in_ones(path, name, modes):
    for mode in modes:
        with pytest.raises(ValueError, match="is taken"):
            onboard(FIELDS, path, model="m", mode=mode, extra_tools=[named(name)])
    with pytest.raises(ValueError, match="is taken"):
        single_mapping_step("m", extra_tools=[named("a_b"), named("a-b")])
    # The single agent has no files to read, so the name is free there.
    assert single_mapping_step("m", extra_tools=[named("read_files"), object()])


def test_a_wrong_arbiter_model_fails_before_anything_is_paid_for(path, tmp_path):
    model = ScriptedModel(agents)

    def broken():
        raise RuntimeError("no API key")

    with pytest.raises(RuntimeError, match="no API key"):
        onboard(FIELDS, path, model=model, arbiter_model=broken, runs_dir=tmp_path)
    assert model.turns == []


def test_single(path):
    model = ScriptedModel(agents)
    config = OnboardingConfig(agent=AgentConfig(max_turns=7))
    result = onboard(FIELDS, path, model=model, mode="single", onboarding_config=config)
    assert result.status == "partial"
    assert len(model.turns) == 1
    assert (result.rulings, result.run_dir) == ([], None)
    assert not (path.parent / "runs").exists()


def test_useless_model_is_an_error(path, tmp_path):
    model = ScriptedModel(lambda turn: RuntimeError("not logged in"))
    with pytest.raises(SubagentsFailedError):
        onboard(FIELDS, path, model=model, runs_dir=tmp_path / "runs")


def test_issues_get_evidence_and_nothing_runs(path):
    plan = MappingPlan(
        mappings=[mapping("order_id", "ID"), mapping("note", "Memo")],
        issues=[
            MappingIssue(field_name="quantity", kind="no_candidate", message="none")
        ],
    )
    run = AgentRun(model_id="m", total_tokens=10)
    step = lambda session, context: MappingOutcome(plan=plan, agent_run=run)  # noqa: E731
    result = onboard(FIELDS, path, mapping_step=step)
    assert result.status == "needs_review"
    assert result.agent_run == run
    assert result.typed_df is None
    assert result.plan.issues[0].evidence is not None
