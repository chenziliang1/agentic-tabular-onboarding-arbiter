import json

import pytest

from onboarding_arbiter.core.baselines import (
    ONE_SHOT_CELL_CHARS,
    ONE_SHOT_ROWS,
    baseline_step,
)
from onboarding_arbiter.core.pipeline import OnboardingConfig, onboard
from onboarding_arbiter.core.plan_validation import ValidationConfig
from tests.fixtures import (
    make_fields,
    note_spec,
    order_date_spec,
    order_id_spec,
    quantity_spec,
    write_file,
)
from tests.scripted_model import ScriptedModel, call

FIELDS = make_fields()


def propose(baseline, tmp_path, text, fields=FIELDS, **kwargs):
    """The baseline's own plan: what it maps, and what it leaves open."""
    path = write_file(tmp_path, text)
    result = onboard(fields, path, mapping_step=baseline_step(baseline, **kwargs))
    plan = result.proposed_plan
    mapped = {m.field_name: m.source_column for m in plan.mappings}
    return mapped, {i.field_name: i.kind for i in plan.issues}


class TestNames:
    def test_never_looks_at_the_values(self, tmp_path):
        mapped, issues = propose("names", tmp_path, "Order ID\tQty\tX\nA1\tbad\t5\n")
        assert mapped == {"order_id": "Order ID", "quantity": "Qty", "note": None}
        assert issues == {}

    def test_a_name_that_says_nothing_is_no_candidate(self, tmp_path):
        mapped, issues = propose("names", tmp_path, "Order ID\tX\nA1\t5\n")
        assert issues == {"quantity": "no_candidate"}

    def test_equal_names_are_ambiguous(self, tmp_path):
        fields = make_fields(order_id_spec(), order_date_spec(keywords=("date",)))
        text = "Order ID\tDate 1\tDate 2\nA1\t2026-10-01\tx\n"
        assert propose("names", tmp_path, text, fields)[1] == {
            "order_date": "ambiguous"
        }
        mapped, _ = propose("values", tmp_path, text, fields)
        assert mapped["order_date"] == "Date 1"


class TestValues:
    def test_the_only_fitting_column_is_taken(self, tmp_path):
        fields = make_fields(order_id_spec(), quantity_spec(), note_spec())
        text = "Order ID\tX\nA1\t5\nA2\t5\n"
        mapped, issues = propose("values", tmp_path, text, fields)
        assert mapped["quantity"] == "X"
        assert mapped["note"] is None  # optional, and no name speaks for a column

    def test_several_fitting_columns_stay_open(self, tmp_path):
        text = "Order ID\tX\tY\nA1\t5\t6\nA2\t5\t6\n"
        assert propose("values", tmp_path, text)[1] == {"quantity": "ambiguous"}

    def test_a_name_whose_values_do_not_fit(self, tmp_path):
        text = "Order ID\tQty\nA1\tbad\nA2\tworse\n"
        mapped, issues = propose("values", tmp_path, text)
        assert issues == {"quantity": "no_candidate"}

    def test_an_identifier_must_be_distinct(self, tmp_path):
        text = "Order ID\tCode\tQty\nA1\tB1\t1\nA1\tB2\t1\n"
        mapped, _ = propose("values", tmp_path, text)
        assert mapped["order_id"] == "Code"

    def test_long_text_must_be_long(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            note_spec(required=True, is_long_text=True, candidate_columns=("Memo",)),
        )
        long = "The pump stopped twice during the night shift. " * 6
        text = f"Order ID\tMemo\tText\nA1\tok\t{long}\nA2\tno\t{long}\n"
        mapped, _ = propose("values", tmp_path, text, fields)
        assert mapped["note"] == "Text"


class TestOneShot:
    ANSWER = {"order_id": "Order ID", "quantity": "Qty", "note": None}

    def model(self, **changes):
        fields = [
            {"field_name": name, "source_column": column, "reason": "r"}
            for name, column in {**self.ANSWER, **changes}.items()
        ]
        return ScriptedModel(lambda turn: [call("OneShotAnswer", fields=fields)])

    def test_one_message_no_tools(self, tmp_path):
        model = self.model()
        rows = "".join(f"A{n}\t{n}\t{'x' * 900}\n" for n in range(30))
        mapped, _ = propose(
            "one_shot", tmp_path, f"Order ID\tQty\tZ\n{rows}", model=model
        )
        assert mapped == self.ANSWER
        assert len(model.turns) == 1
        (turn,) = model.turns
        assert "run_sql" not in turn.tool_names
        assert "target fields" in turn.system_prompt.lower()
        lines = [json.loads(x) for x in turn.user_text.splitlines() if x[:1] == "["]
        assert lines[0] == ["Order ID", "Qty", "Z"]
        assert len(lines) == 1 + ONE_SHOT_ROWS
        assert 0 < len(lines[1][2]) < ONE_SHOT_CELL_CHARS + 50

    def test_slips_in_the_format_cost_nothing(self, tmp_path):
        good = self.model().script(None)
        bad = [call("OneShotAnswer", fields=[{"source_column": "ID"}])]
        replies = iter(["Let me see.", bad, good])
        model = ScriptedModel(lambda turn: next(replies))
        mapped, _ = propose("one_shot", tmp_path, "Order ID\tQty\nA1\t1\n", model=model)
        assert mapped == self.ANSWER

    def test_no_reason_is_no_mistake(self, tmp_path):
        fields = [
            {"field_name": name, "source_column": column, "reason": None}
            for name, column in self.ANSWER.items()
        ]
        model = ScriptedModel(lambda turn: [call("OneShotAnswer", fields=fields)])
        mapped, _ = propose("one_shot", tmp_path, "Order ID\tQty\nA1\t1\n", model=model)
        assert mapped == self.ANSWER
        assert len(model.turns) == 1

    @pytest.mark.parametrize("blank", [None, "", "  "])
    def test_no_reason_is_said_so(self, tmp_path, blank):
        fields = [
            {"field_name": name, "source_column": column, "reason": blank}
            for name, column in {**self.ANSWER, "quantity": None}.items()
        ]
        model = ScriptedModel(lambda turn: [call("OneShotAnswer", fields=fields)])
        path = write_file(tmp_path, "Order ID\tQty\nA1\t1\n")
        step = baseline_step("one_shot", model)
        plan = onboard(FIELDS, path, mapping_step=step).proposed_plan
        assert {m.rationale for m in plan.mappings} == {"the model gave no reason"}
        assert [i.message for i in plan.issues] == ["the model found no column"]

    def test_null_for_a_required_field_is_a_question(self, tmp_path):
        model = self.model(quantity=None)
        mapped, issues = propose(
            "one_shot", tmp_path, "Order ID\tQty\nA1\t1\n", model=model
        )
        assert issues == {"quantity": "no_candidate"}

    def test_is_told_what_the_agents_are_told(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            quantity_spec(field_name="a", display_name="a", candidate_columns=()),
            quantity_spec(field_name="b", display_name="b", candidate_columns=()),
        )
        config = OnboardingConfig(
            validation=ValidationConfig(field_orders=[("a", "b")])
        )
        model = ScriptedModel(
            lambda turn: [
                call(
                    "OneShotAnswer",
                    fields=[
                        {"field_name": n, "source_column": c}
                        for n, c in {"order_id": "Order ID", "a": "B", "b": "A"}.items()
                    ],
                )
            ]
        )
        path = write_file(tmp_path, "Order ID\tA\tB\nA1\t1\t2\nA2\t1\t2\n")
        step = baseline_step("one_shot", model, config)
        result = onboard(fields, path, mapping_step=step, onboarding_config=config)
        assert "a is never larger than b" in model.turns[0].system_prompt
        assert "feeds at most one field" in model.turns[0].system_prompt
        # The mistake is in the plan it proposed, and caught by the checks.
        assert result.proposed_plan.is_resolved
        assert [i.kind for i in result.plan.issues] == ["order_conflict"]

    def test_no_answer(self, tmp_path):
        model = ScriptedModel(lambda turn: "I would rather not")
        path = write_file(tmp_path, "Order ID\tQty\nA1\t1\n")
        result = onboard(FIELDS, path, mapping_step=baseline_step("one_shot", model))
        assert result.status == "needs_review"


def test_bad_arguments():
    with pytest.raises(ValueError, match="needs a model"):
        baseline_step("one_shot")
    with pytest.raises(ValueError, match="unknown"):
        baseline_step("magic")
