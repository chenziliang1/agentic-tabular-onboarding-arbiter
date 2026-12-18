from pathlib import Path

import pytest

from onboarding_arbiter.core.evaluation import (
    CaseScore,
    EvaluationSummary,
    GoldenCase,
    WrongField,
    get_golden_case,
    score_case,
    summarize_scores,
)
from onboarding_arbiter.core.executor import OnboardingResult
from onboarding_arbiter.core.mapping_plan import AgentRun, MappingIssue, MappingPlan
from onboarding_arbiter.core.plan_validation import ValidationConfig
from tests.fixtures import make_fields, mapping, plan_of

#: order_id and quantity are required, note is optional.
FIELDS = make_fields()

CLEAN = GoldenCase(
    path=Path("data/01-clean.tsv"),
    sources={"order_id": "ID", "quantity": "Qty", "note": None},
    expected_status="success",
)
AMBIGUOUS = GoldenCase(
    path=Path("data/02-ambiguous.tsv"),
    sources={"order_id": "ID", "note": None},
    issue_fields={"quantity": ["Qty 1", "Qty 2"]},
    expected_status="needs_review",
    expected_issue_kinds=["ambiguous"],
)
MISSING = GoldenCase(
    path=Path("data/03-missing.tsv"),
    sources={"order_id": "ID", "note": None},
    issue_fields={"quantity": []},
    issue_kinds={},
    expected_status="needs_review",
)


def result_of(plan: MappingPlan, status="success", agent_run=None) -> OnboardingResult:
    return OnboardingResult(
        status=status, source_path="x.tsv", plan=plan, agent_run=agent_run
    )


class TestGoldenCase:
    def test_plan(self):
        assert CLEAN.filename == "01-clean.tsv"
        plan = CLEAN.plan()
        assert [(m.field_name, m.source_column) for m in plan.mappings] == [
            ("order_id", "ID"),
            ("quantity", "Qty"),
            ("note", None),
        ]
        assert plan.is_resolved

    def test_issue_kinds(self):
        assert AMBIGUOUS.issue_kind("quantity") == "ambiguous"
        assert MISSING.issue_kind("quantity") == "no_candidate"
        bad = AMBIGUOUS.model_copy(update={"issue_kinds": {"quantity": "bad_values"}})
        assert bad.plan().issues[0].kind == "bad_values"
        assert AMBIGUOUS.plan().issues[0].candidates == ["Qty 1", "Qty 2"]

    def test_get_golden_case(self):
        cases = [CLEAN, AMBIGUOUS]
        assert get_golden_case(cases, "02-ambiguous.tsv") is AMBIGUOUS
        with pytest.raises(KeyError):
            get_golden_case(cases, "nope.tsv")


class TestScoreCase:
    def test_correct_run(self):
        tokens = dict(total_tokens=1000, cache_read_tokens=700, output_tokens=50)
        run = AgentRun(**tokens, seconds=2.0)
        score = score_case(FIELDS, CLEAN, result_of(CLEAN.plan(), agent_run=run))
        assert isinstance(score, CaseScore)
        assert (score.fields, score.correct_fields) == (3, 3)
        assert (score.required_fields, score.correct_required_fields) == (2, 2)
        assert score.silent_errors == []
        assert score.status_ok is True
        assert tokens.items() <= score.model_dump().items()
        assert score.seconds == 2.0

    def test_issue_on_a_correct_mapping_still_counts(self):
        plan = CLEAN.plan()
        plan.issues.append(
            MappingIssue(
                field_name="order_id", kind="duplicate_identifier", message="!"
            )
        )
        score = score_case(FIELDS, CLEAN, result_of(plan, status="needs_review"))
        assert score.correct_fields == 3
        assert score.issue_fields == ["order_id"]
        assert score.status_ok is False

    def test_silent_errors(self):
        # quantity mapped to the wrong column; note given a column it should not have.
        plan = plan_of(order_id="ID", quantity="Qty 2", note="Memo")
        score = score_case(FIELDS, CLEAN, result_of(plan))
        assert score.correct_fields == 1
        assert score.silent_errors == ["quantity", "note"]
        # Resolving a field the golden case leaves to a person is silent too.
        plan = plan_of(order_id="ID", quantity="Qty 1", note=None)
        score = score_case(FIELDS, AMBIGUOUS, result_of(plan))
        assert score.silent_errors == ["quantity"]

    def test_issues(self):
        score = score_case(
            FIELDS, AMBIGUOUS, result_of(AMBIGUOUS.plan(), status="needs_review")
        )
        assert score.correct_fields == 3
        assert score.issue_fields == ["quantity"]
        # An issue where a mapping was expected is cautious, not silent.
        plan = MappingPlan(
            mappings=[mapping("order_id", "Nope"), mapping("note", None)],
            issues=[
                MappingIssue(field_name="order_id", kind="ambiguous", message="?"),
                MappingIssue(field_name="quantity", kind="ambiguous", message="?"),
            ],
        )
        score = score_case(FIELDS, CLEAN, result_of(plan, status="needs_review"))
        assert score.correct_fields == 1
        assert score.silent_errors == []
        assert score.issue_fields == ["order_id", "quantity"]


def test_summarize_scores():
    scores = [
        score_case(
            FIELDS,
            CLEAN,
            result_of(CLEAN.plan(), agent_run=AgentRun(total_tokens=100, seconds=1.0)),
        ),
        score_case(
            FIELDS,
            AMBIGUOUS,
            result_of(plan_of(order_id="ID", quantity="Qty 1", note=None)),
        ),
    ]
    summary = summarize_scores(scores)
    assert isinstance(summary, EvaluationSummary)
    assert summary.files == 2
    assert summary.mapping_accuracy == pytest.approx(5 / 6)
    assert summary.required_mapping_accuracy == pytest.approx(3 / 4)
    assert summary.silent_error_rate == pytest.approx(1 / 6)
    assert summary.review_rate == 0.0
    assert summary.status_accuracy == 0.5
    assert summary.mean_tokens == 50.0
    assert summary.mean_seconds == 0.5
    assert summarize_scores([]).mapping_accuracy == 0.0


def test_errors_caught_by_the_checks_show_in_the_proposed_plan():
    """Wrong as returned, a question after validation: not silent, but counted."""
    wrong = plan_of(order_id="Other", quantity="Qty", note=None)
    issue = MappingIssue(field_name="order_id", kind="ambiguous", message="m")
    result = result_of(wrong.model_copy(update={"issues": [issue]}), "needs_review")
    result.proposed_plan = wrong
    score = score_case(FIELDS, CLEAN, result)
    assert (score.silent_errors, score.proposed_silent_errors) == ([], ["order_id"])
    assert score.proposed_correct_fields == 2
    summary = summarize_scores([score])
    assert summary.proposed_silent_error_rate == pytest.approx(1 / 3)
    assert summary.silent_error_rate == 0.0


REPEATED = GoldenCase(
    path=Path("data/04-repeated.tsv"),
    sources={"order_id": "ID", "quantity": "Qty", "note": None},
    issue_kinds={"order_id": "duplicate_identifier"},
    expected_status="needs_review",
    expected_issue_kinds=["duplicate_identifier"],
)


@pytest.mark.parametrize(
    "kind, candidates, case, correct",
    [
        ("duplicate_identifier", ["ID"], REPEATED, 3),
        ("duplicate_identifier", ["Other"], REPEATED, 2),
        ("duplicate_identifier", ["ID", "Other"], REPEATED, 2),
        ("ambiguous", ["ID"], REPEATED, 2),
        ("duplicate_identifier", ["ID"], CLEAN, 2),  # there are none in this file
    ],
)
def test_a_fact_about_the_right_column_is_the_right_column(
    kind, candidates, case, correct
):
    """Prompts ask to report repeated identifiers as an issue, without a mapping."""
    plan = plan_of(quantity="Qty", note=None)
    issue = MappingIssue(
        field_name="order_id", kind=kind, candidates=candidates, message="m"
    )
    plan = plan.model_copy(update={"issues": [issue]})
    score = score_case(FIELDS, case, result_of(plan, "needs_review"))
    assert (score.correct_fields, score.silent_errors) == (correct, [])


def test_low_confidence_is_a_question_before_the_checks_too():
    """The arbiter's gate and plan validation apply the same threshold."""
    plan = plan_of(quantity="Qty", note=None)
    unsure = mapping("order_id", "Other", confidence=0.3)
    plan = plan.model_copy(update={"mappings": [*plan.mappings, unsure]})
    issue = MappingIssue(field_name="order_id", kind="other", message="m")
    result = result_of(plan.model_copy(update={"issues": [issue]}), "needs_review")
    result.proposed_plan = plan
    assert score_case(FIELDS, CLEAN, result).proposed_silent_errors == []
    strict = ValidationConfig(review_threshold=0.2)
    score = score_case(FIELDS, CLEAN, result, strict)
    assert score.proposed_silent_errors == ["order_id"]


def test_a_needless_question_about_another_field_stays_wrong():
    """The file has repeated order ids; that says nothing about its quantities."""
    issue = MappingIssue(
        field_name="quantity",
        kind="duplicate_identifier",
        candidates=["Qty"],
        message="m",
    )
    plan = plan_of(order_id="ID", note=None).model_copy(update={"issues": [issue]})
    score = score_case(FIELDS, REPEATED, result_of(plan, "needs_review"))
    assert score.correct_fields == 2


def test_no_column_before_the_checks():
    """
    Code always asks when a required field has none. For an optional one, an
    agent's doubt is a question only if the result holds one: plan validation
    asks only when an unused column might hold the field.
    """
    wanted = CLEAN.model_copy(update={"sources": {**CLEAN.sources, "note": "Memo"}})
    plan = MappingPlan(
        mappings=[
            mapping("order_id", "ID"),
            mapping("quantity", None),
            mapping("note", None, confidence=0.3),
        ]
    )
    score = score_case(FIELDS, wanted, result_of(plan))
    assert score.proposed_silent_errors == ["note"]
    issue = MappingIssue(field_name="note", kind="ambiguous", message="m")
    result = result_of(plan.model_copy(update={"issues": [issue]}), "needs_review")
    result.proposed_plan = plan
    assert score_case(FIELDS, wanted, result).proposed_silent_errors == []
    sure = plan.model_copy(
        update={"mappings": [*plan.mappings[:2], mapping("note", None)]}
    )
    result.proposed_plan = sure
    assert score_case(FIELDS, wanted, result).proposed_silent_errors == ["note"]


def test_a_wrong_field_says_what_was_chosen_and_why():
    """Enough to go back to the reasons without rerunning anything."""
    proposed = MappingPlan(
        mappings=[
            mapping("order_id", "Other", 0.9, "the name says id"),
            mapping("quantity", "Qty 2", 0.85, "numbers that fit"),
            mapping("note", None),
        ]
    )
    final = MappingPlan(
        mappings=[mapping("order_id", "Other", 0.9, "the name says id")]
        + [mapping("note", None)],
        issues=[
            MappingIssue(field_name="quantity", kind="bad_values", message="1 in 3 bad")
        ],
    )
    result = result_of(final, "needs_review")
    result.proposed_plan = proposed
    result.run_dir = Path("runs/20261218T000000Z-01-clean-abc123")
    score = score_case(FIELDS, CLEAN, result)
    assert score.run_dir == result.run_dir
    assert (score.mode, score.repeat) == (None, None)  # evaluate sets them
    wrong_id = WrongField(
        field_name="order_id",
        chosen_column="Other",
        expected_columns=["ID"],
        confidence=0.9,
        rationale="the name says id",
    )
    assert score.silent_error_details == [wrong_id]
    assert score.proposed_silent_error_details == [
        wrong_id,
        WrongField(
            field_name="quantity",
            chosen_column="Qty 2",
            expected_columns=["Qty"],
            confidence=0.85,
            rationale="numbers that fit",
        ),
    ]
    assert score.asked_instead == [
        WrongField(
            field_name="quantity", expected_columns=["Qty"], question="1 in 3 bad"
        )
    ]
    # The details sit beside the names and change no number.
    assert score.silent_errors == ["order_id"]
    assert score.proposed_silent_errors == ["order_id", "quantity"]
    assert score.correct_fields == 1


def test_a_wrong_field_where_a_person_should_decide():
    plan = plan_of(order_id="ID", quantity="Qty 1", note=None)
    score = score_case(FIELDS, AMBIGUOUS, result_of(plan))
    (detail,) = score.silent_error_details
    assert detail.field_name == "quantity"
    assert detail.chosen_column == "Qty 1"
    assert detail.expected_question is True
    assert detail.expected_columns == ["Qty 1", "Qty 2"]
    assert score.run_dir is None


def test_a_question_about_a_field_left_empty_is_not_asked_instead():
    """The golden case fills no note, so asking about it misses nothing."""
    plan = plan_of(order_id="ID", quantity="Qty", note=None)
    issue = MappingIssue(field_name="note", kind="other", message="m")
    result = result_of(plan.model_copy(update={"issues": [issue]}), "needs_review")
    assert score_case(FIELDS, CLEAN, result).asked_instead == []
    plan = plan_of(order_id="ID", quantity=None, note=None)
    issue = issue.model_copy(update={"field_name": "quantity"})
    result = result_of(plan.model_copy(update={"issues": [issue]}), "needs_review")
    [asked] = score_case(FIELDS, CLEAN, result).asked_instead
    assert asked.field_name == "quantity"


def test_scores_written_before_the_details_still_load():
    old = {
        "filename": "01-clean.tsv",
        "fields": 3,
        "correct_fields": 2,
        "required_fields": 2,
        "correct_required_fields": 2,
        "silent_errors": ["note"],
        "issue_fields": [],
        "proposed_correct_fields": 2,
        "proposed_silent_errors": ["note"],
        "status": "success",
        "expected_status": "success",
        "total_tokens": 10,
        "seconds": 1.0,
    }
    score = CaseScore.model_validate(old)
    assert (score.mode, score.repeat, score.run_dir) == (None, None, None)
    assert score.silent_error_details == score.asked_instead == []
    assert summarize_scores([score]).silent_error_rate == pytest.approx(1 / 3)
    plan = plan_of(order_id="ID", quantity="Qty 2", note=None)
    new = score_case(FIELDS, CLEAN, result_of(plan))
    assert CaseScore.model_validate_json(new.model_dump_json()) == new
