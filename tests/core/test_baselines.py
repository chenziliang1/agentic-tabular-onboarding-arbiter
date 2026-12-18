import json

import pytest

from onboarding_arbiter.core.agent import AgentConfig
from onboarding_arbiter.core.baselines import (
    ONE_SHOT_CELL_CHARS,
    ONE_SHOT_ROWS,
    baseline_step,
)
from onboarding_arbiter.core.field_agent import SubagentsFailedError
from onboarding_arbiter.core.pipeline import OnboardingConfig, onboard
from onboarding_arbiter.core.plan_validation import ValidationConfig
from tests.agents import field_of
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


class TestPerField:
    ANSWER = {
        "order_id": {"answer": "column", "source_column": "Order ID"},
        "quantity": {"answer": "column", "source_column": "Qty"},
        "note": {"answer": "none"},
    }
    TEXT = "Order ID\tQty\tZ\nA1\t1\tx\nA2\t2\ty\n"

    def model(self, **changes):
        """Answers each field's call from ANSWER, changed by ``changes``."""
        answers = {**self.ANSWER, **changes}

        def script(turn):
            answer = answers[field_of(turn)]
            if isinstance(answer, BaseException | str):
                return answer
            values = {"confidence": 0.95, "reason": "r", **answer}
            return [call("PerFieldAnswer", **values)]

        return ScriptedModel(script)

    def run(self, tmp_path, model, text=TEXT, fields=FIELDS, config=None):
        path = write_file(tmp_path, text)
        step = baseline_step("per_field", model, config)
        return onboard(fields, path, mapping_step=step, onboarding_config=config)

    def test_one_call_per_field_without_tools(self, tmp_path):
        model = self.model()
        result = self.run(tmp_path, model)
        plan = result.proposed_plan
        assert {m.field_name: m.source_column for m in plan.mappings} == {
            "order_id": "Order ID",
            "quantity": "Qty",
            "note": None,
        }
        assert {m.confidence for m in plan.mappings} == {0.95}
        assert result.status == "success"
        assert len(model.turns) == 3
        assert {field_of(turn) for turn in model.turns} == set(self.ANSWER)
        run = result.agent_run
        assert run.name == "per_field"
        assert sorted(p.name for p in run.parts) == [
            "field:note",
            "field:order_id",
            "field:quantity",
        ]
        assert run.total_tokens == sum(p.total_tokens for p in run.parts) > 0
        for turn in model.turns:
            assert turn.tool_names == ["PerFieldAnswer"]

    def test_sees_its_own_field_and_shortlist_only(self, tmp_path):
        model = self.model()
        self.run(tmp_path, model)
        (turn,) = [t for t in model.turns if field_of(t) == "quantity"]
        assert "field_name: quantity" in turn.system_prompt
        assert "field_name: order_id" not in turn.system_prompt
        assert "order_id" not in turn.user_text
        brief = json.loads(turn.user_text.split("```json\n")[1].split("\n```")[0])
        assert brief["field"]["field_name"] == "quantity"
        shortlist = [c["column"] for c in brief["field"]["candidates"]]
        assert shortlist == ["Qty"]
        assert [p["column"] for p in brief["columns"]] == shortlist
        assert brief["columns"][0]["samples"] == ["1", "2"]
        assert brief["other_columns"] == ["Order ID", "Z"]
        assert brief["n_rows"] == 2

    def test_unsure_is_a_question(self, tmp_path):
        unsure = {"answer": "unsure", "source_column": "Qty", "confidence": 0.5}
        result = self.run(tmp_path, self.model(quantity=unsure))
        (issue,) = result.proposed_plan.issues
        assert (issue.field_name, issue.kind) == ("quantity", "ambiguous")
        assert issue.candidates == ["Qty"]
        assert issue.confidence == 0.5
        assert result.status == "needs_review"

    def test_low_confidence_is_asked_by_validation(self, tmp_path):
        low = {"answer": "column", "source_column": "Qty", "confidence": 0.3}
        result = self.run(tmp_path, self.model(quantity=low))
        assert result.proposed_plan.is_resolved
        assert [(i.field_name, i.kind) for i in result.plan.issues] == [
            ("quantity", "ambiguous")
        ]

    def test_none_for_a_required_field_is_a_question(self, tmp_path):
        result = self.run(tmp_path, self.model(quantity={"answer": "none"}))
        issues = {i.field_name: i.kind for i in result.proposed_plan.issues}
        assert issues == {"quantity": "no_candidate"}

    def test_cannot_see_what_the_others_chose(self, tmp_path):
        same = {"answer": "column", "source_column": "Order ID"}
        result = self.run(tmp_path, self.model(note=same))
        # Each call is sure; only validation sees the column taken twice.
        assert result.proposed_plan.is_resolved
        assert result.status == "needs_review"

    def test_slips_in_the_format_cost_nothing(self, tmp_path):
        def script(turn):
            if field_of(turn) == "quantity" and turn.number == 1:
                return [call("PerFieldAnswer", answer="column", confidence=0.9)]
            return good(turn)

        good = self.model().script
        model = ScriptedModel(script)
        result = self.run(tmp_path, model)
        assert result.status == "success"
        assert len(model.turns) == 4

    def test_a_field_without_an_answer(self, tmp_path):
        result = self.run(tmp_path, self.model(quantity="I would rather not"))
        mapped = {m.field_name for m in result.proposed_plan.mappings}
        assert mapped == {"order_id", "note"}
        (issue,) = result.proposed_plan.issues
        assert (issue.field_name, issue.kind) == ("quantity", "other")
        assert result.status == "needs_review"

    def test_a_call_that_broke_off(self, tmp_path):
        result = self.run(tmp_path, self.model(quantity=ConnectionError("down")))
        broken = [
            p.name for p in result.agent_run.parts if p.stop_reason == "exception"
        ]
        assert broken == ["field:quantity"]
        assert {i.field_name for i in result.plan.issues} == {"quantity"}

    def test_every_call_broke_off(self, tmp_path):
        model = ScriptedModel(lambda turn: ConnectionError("down"))
        with pytest.raises(SubagentsFailedError, match="all 3 calls failed"):
            self.run(tmp_path, model)

    def test_is_told_the_business_notes_but_not_the_other_fields(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            quantity_spec(field_name="a", display_name="a", candidate_columns=()),
            quantity_spec(field_name="b", display_name="b", candidate_columns=()),
            note_spec(is_long_text=True),
        )
        config = OnboardingConfig(
            agent=AgentConfig(extra_instructions=["Mind the returns."]),
            validation=ValidationConfig(field_orders=[("a", "b")]),
        )
        answers = {"a": {"answer": "column", "source_column": "B"}}
        answers["b"] = {"answer": "column", "source_column": "A"}
        model = self.model(**answers)
        text = "Order ID\tA\tB\nA1\t1\t2\nA2\t1\t2\n"
        result = self.run(tmp_path, model, text, fields, config)
        prompts = {field_of(turn): turn.system_prompt for turn in model.turns}
        assert all("Mind the returns." in p for p in prompts.values())
        assert not any("never larger" in p for p in prompts.values())
        assert ["## Long text" in prompts[name] for name in ("a", "note")] == [
            False,
            True,
        ]
        assert [i.kind for i in result.plan.issues] == ["order_conflict"]


def test_bad_arguments():
    with pytest.raises(ValueError, match="needs a model"):
        baseline_step("one_shot")
    with pytest.raises(ValueError, match="per_field baseline needs a model"):
        baseline_step("per_field")
    with pytest.raises(ValueError, match="unknown"):
        baseline_step("magic")
