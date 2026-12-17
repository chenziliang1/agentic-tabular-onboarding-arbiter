import pytest

from onboarding_arbiter.api import (
    MappingIssue,
    OnboardingConfig,
    SavedPlan,
    ValidationConfig,
    confirm,
    fixed_plan_step,
    onboard,
    render_report,
    save_plan,
)
from tests.fixtures import (
    make_fields,
    mapping,
    order_date_spec,
    order_id_spec,
    plan_of,
    quantity_spec,
    ship_date_spec,
    write_table,
)

FIELDS = make_fields(
    order_id_spec(), order_date_spec(), ship_date_spec(), quantity_spec(required=False)
)
CONFIG = OnboardingConfig(
    validation=ValidationConfig(field_orders=[("order_date", "ship_date")])
)
ROWS = (
    "ID\tDate 1\tDate 2\tSent\tQty\n"
    "A1\t2026-10-01\t2026-10-03\t2026-10-05\t1\n"
    "A2\t2026-10-02\t2026-10-09\t2026-10-06\t2\n"
)


@pytest.fixture
def saved(tmp_path):
    """Run a plan and save it; returns the result and the saved file."""

    def run(text=ROWS, config=CONFIG, issues=(), **columns):
        path = tmp_path / "orders.tsv"
        path.write_text(text)
        plan = plan_of(**columns).model_copy(update={"issues": list(issues)})
        result = onboard(
            FIELDS, path, mapping_step=fixed_plan_step(plan), onboarding_config=config
        )
        return result, save_plan(result, tmp_path / "out" / "orders.plan.json")

    return run


def again(path, columns=None, accepted=(), **options):
    options = {"onboarding_config": CONFIG, **options}
    return confirm(FIELDS, path, columns or {}, accepted, **options)


PLAN = dict(order_id="ID", order_date="Date 1", ship_date="Sent", quantity="Qty")


def test_a_tie_is_decided(saved):
    result, path = saved(**PLAN)
    assert [i.field_name for i in result.plan.issues] == ["order_date"]
    result = again(path, {"order_date": "Date 1"})
    assert result.status == "success"
    assert result.typed_df["order_date"].to_list()[0].isoformat() == "2026-10-01"
    chosen = result.plan.get_mapping("order_date")
    assert chosen.confirmed and chosen.confidence == 1.0
    assert not result.plan.get_mapping("ship_date").confirmed
    (doubt,) = result.plan.settled
    assert (doubt.field_name, doubt.kind) == ("order_date", "ambiguous")
    report = render_report(result)
    assert "## Settled by a person" in report
    assert "Decision: `Date 1`." in report
    assert "| decided |" in report


def test_accepting_is_the_same_as_naming_the_column(saved):
    _, path = saved(**PLAN)
    a, b = again(path, {"order_date": "Date 1"}), again(path, accepted=["order_date"])
    assert a.plan == b.plan


def test_a_decision_may_contradict_what_others_were_given(saved, tmp_path):
    """Date 2 is later than Sent in a row: that is a new question."""
    _, path = saved(**PLAN)
    result = again(path, {"order_date": "Date 2"})
    assert result.status == "needs_review"
    (issue,) = result.plan.issues
    assert issue.kind == "order_conflict"
    path = save_plan(result, tmp_path / "second.plan.json")
    result = again(path, accepted=["ship_date"])
    assert result.status == "success"
    assert {i.kind for i in result.plan.settled} == {"ambiguous", "order_conflict"}


def test_other_questions_stay_open(saved):
    other = MappingIssue(field_name="quantity", kind="other", message="In boxes?")
    plan = {**PLAN, "quantity": None}
    _, path = saved(issues=[other], **plan)
    result = again(path, {"order_date": "Date 1"})
    assert [i.field_name for i in result.plan.issues] == ["quantity"]
    result = again(path, {"order_date": "Date 1", "quantity": None})
    assert result.status == "success"
    assert result.typed_df["quantity"].to_list() == [None, None]


def test_bad_values_are_set_aside_once_a_person_takes_the_column(saved):
    text = ROWS.replace("\t1\n", "\tten\n")
    result, path = saved(text, **PLAN)
    assert "bad_values" in {i.kind for i in result.plan.issues}
    result = again(path, accepted=["order_date", "quantity"])
    assert result.status == "partial"
    assert result.quarantine_df.height == 1


def test_what_cannot_be_loaded_is_no_matter_of_opinion(saved):
    result, path = saved(ROWS.replace("A2", "A1"), **PLAN)
    answers = dict(order_date="Date 1", order_id="ID")
    result = again(path, answers)
    assert [i.kind for i in result.plan.issues] == ["duplicate_identifier"]
    result = again(path, {"order_date": None, "order_id": "ID"})
    assert "no_candidate" in {i.kind for i in result.plan.issues}
    # One column for two fields, even when both were accepted.
    result = again(path, {"order_date": "Sent", "order_id": "ID"}, ["ship_date"])
    assert any("Sent" in i.candidates for i in result.plan.issues)


@pytest.mark.parametrize(
    "columns, accepted, message",
    [
        (
            {"order_dat": "Date 1"},
            [],
            "no field 'order_dat'; did you mean 'order_date'",
        ),
        ({"order_date": "Date1"}, [], "no column 'Date1'; did you mean 'Date 1'"),
        ({"order_date": "Date 1"}, ["order_date"], "two answers for order_date"),
        ({}, ["ship_date"], "has no column for ship_date"),
        ({}, ["nope"], "no field 'nope'"),
    ],
)
def test_answers_that_do_not_fit(saved, columns, accepted, message):
    issue = MappingIssue(field_name="ship_date", kind="other", message="m")
    plan = {name: column for name, column in PLAN.items() if name != "ship_date"}
    _, path = saved(issues=[issue], **plan)
    with pytest.raises(ValueError, match=message):
        again(path, columns, accepted)


def test_only_for_the_same_file_and_schema(saved, tmp_path):
    result, path = saved(**PLAN)
    with pytest.raises(ValueError, match="another schema"):
        confirm(make_fields(order_id_spec()), path, {"order_id": "ID"})
    source = tmp_path / "orders.tsv"
    moved = source.rename(tmp_path / "moved.tsv")
    answers = {"order_date": "Date 1"}
    with pytest.raises(FileNotFoundError):
        again(path, answers)
    assert again(path, answers, source_path=moved).status == "success"
    moved.write_text(ROWS + "A3\t2026-10-02\t2026-10-03\t2026-10-06\t2\n")
    with pytest.raises(ValueError, match="changed since"):
        again(path, answers, source_path=moved)


def test_the_file_is_read_the_same_way(tmp_path):
    table = write_table(tmp_path, ROWS)
    source = tmp_path / "a.csv"
    source.write_bytes(ROWS.replace("Qty", "数量").encode("gb18030"))
    plan = plan_of(**{**PLAN, "quantity": "数量"})
    result = onboard(
        FIELDS,
        source,
        mapping_step=fixed_plan_step(plan),
        onboarding_config=CONFIG,
        encoding="gb18030",
        separator="\t",
    )
    assert result.read_options == {
        "file_format": "csv",
        "encoding": "gb18030",
        "separator": "\t",
    }
    path = save_plan(result, tmp_path / "x.plan.json")
    result = again(path, {"order_date": "Date 1"})
    assert result.typed_df.height == table.n_rows


def test_answers_that_break_a_rule_are_a_new_question(saved):
    """Two dates mixed up in the answers are shown before they are loaded."""
    _, path = saved(**PLAN)
    answers = {"order_date": "Sent", "ship_date": "Date 1"}
    result = again(path, answers)
    (issue,) = result.plan.issues
    assert issue.kind == "order_conflict"
    path = save_plan(result, path.with_name("second.plan.json"))
    result = again(path, accepted=["order_date", "ship_date"])
    assert result.status == "success"
    assert "order_conflict" in {i.kind for i in result.plan.settled}


def test_the_last_decision_counts(saved):
    """Also for a doubt that does not concern the column chosen in the end."""
    text = ROWS.replace("\tQty", "\tQty\tPlaced").replace(
        "5\t1\n", "5\t1\t2026-10-01\n"
    )
    text = text.replace("6\t2\n", "6\t2\t2026-10-02\n")
    other = MappingIssue(field_name="quantity", kind="other", message="In boxes?")
    _, path = saved(text, issues=[other], **PLAN)
    save_plan(again(path, {"order_date": "Date 1"}), path)
    result = again(path, {"order_date": "Placed"}, ["quantity"])
    assert result.status == "success"
    decisions = {i.field_name: decision for i, decision in result.plan.settled_lines()}
    assert decisions == {"order_date": "`Placed`", "quantity": "`Qty`"}
    assert "Decision: `Placed`." in render_report(result)


def test_doubts_of_an_agent_are_kept(saved):
    doubt = MappingIssue(field_name="quantity", kind="other", message="In boxes?")
    _, path = saved(issues=[doubt], **PLAN)
    result = again(path, accepted=["order_date", "quantity"])
    assert result.status == "success"
    assert "In boxes?" in {i.message for i in result.plan.settled}
    assert "In boxes?" in render_report(result)


def test_low_confidence_is_kept(saved):
    path = saved(**PLAN)[1]
    data = SavedPlan.model_validate_json(path.read_text())
    plan = data.plan.model_copy(update={"issues": []})
    plan.get_mapping("quantity").confidence = 0.3
    result = onboard(
        FIELDS,
        data.source_path,
        mapping_step=fixed_plan_step(plan),
        onboarding_config=CONFIG,
    )
    save_plan(result, path)
    result = again(path, accepted=["order_date", "quantity"])
    assert result.status == "success"
    assert any("confidence 0.30" in i.message for i in result.plan.settled)


def test_a_question_about_the_whole_plan_needs_every_field(saved):
    question = MappingIssue(field_name=None, kind="other", message="Two companies?")
    _, path = saved(issues=[question], **PLAN)
    result = again(path, accepted=["order_date"])
    assert [i.message for i in result.plan.issues] == ["Two companies?"]
    save_plan(result, path)
    result = again(path, accepted=list(PLAN))
    assert result.status == "success"
    assert "Two companies?" in {i.message for i in result.plan.settled}


def test_an_issue_of_an_unknown_field_is_no_dead_end(saved):
    issue = MappingIssue(field_name="order_dat", kind="other", message="m")
    _, path = saved(issues=[issue], **PLAN)
    assert again(path, accepted=["order_date"]).status == "success"


def test_accepting_one_of_two_columns(saved):
    result, path = saved(**PLAN)
    data = SavedPlan.model_validate_json(path.read_text())
    data.plan.mappings.append(mapping("order_date", "Date 2"))
    path.write_text(data.model_dump_json())
    with pytest.raises(ValueError, match="several columns for order_date"):
        again(path, accepted=["order_date"])


def test_other_settings_could_hide_a_question(saved):
    _, path = saved(**PLAN)
    with pytest.raises(ValueError, match="other ranking or validation settings"):
        again(path, {"order_date": "Date 1"}, onboarding_config=None)


def test_a_file_changed_during_the_run(tmp_path):
    """The plan is about what was read, not about what is there when it is saved."""
    source = tmp_path / "orders.tsv"
    source.write_text(ROWS)

    def step(session, context):
        source.write_text(ROWS.replace("A1", "B1"))
        return plan_of(**PLAN)

    result = onboard(FIELDS, source, mapping_step=step, onboarding_config=CONFIG)
    path = save_plan(result, tmp_path / "x.plan.json")
    with pytest.raises(ValueError, match="changed since"):
        again(path, {"order_date": "Date 1"})


def test_a_renamed_copy_is_read_as_the_first_time(saved, tmp_path):
    """A quote means nothing in a .tsv file, and much in a .txt file."""
    _, path = saved(ROWS.replace("\tQty", '\t"Qty'), **{**PLAN, "quantity": '"Qty'})
    copy = (tmp_path / "orders.tsv").rename(tmp_path / "orders.bak")
    result = again(path, {"order_date": "Date 1"}, source_path=copy)
    assert result.status == "success"


def test_an_agent_cannot_confirm():
    """Its answer has no such field, and no mapping starts out confirmed."""
    assert mapping("order_id", "ID").confirmed is False
