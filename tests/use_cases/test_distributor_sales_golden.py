"""
The mock files of the distributor sales use case, onboarded with the golden
plan instead of the agent: when the agent answers correctly, the rest of the
system must produce exactly the golden outcome. Also the scenarios each file
exists for: a plausible wrong answer is caught by plan validation.
"""

import pytest

from onboarding_arbiter.api import (
    ColumnMapping,
    GoldenCase,
    MappingPlan,
    OnboardingResult,
    build_mapping_context,
    fixed_plan_step,
    onboard,
    read_table,
    render_report,
    score_case,
    summarize_scores,
)
from onboarding_arbiter.use_cases.distributor_sales.config import (
    ONBOARDING_CONFIG,
)
from onboarding_arbiter.use_cases.distributor_sales.golden import (
    DATA_DIR,
    GOLDEN_CASES,
    get_golden_case,
)
from onboarding_arbiter.use_cases.distributor_sales.schema import (
    OrderFields,
)

FIELD_NAMES = [member.name for member in OrderFields]


def run(case: GoldenCase, plan: MappingPlan | None = None) -> OnboardingResult:
    """
    Onboard a mock file with a fixed plan: the golden one unless given.
    """
    return onboard(
        OrderFields,
        case.path,
        mapping_step=fixed_plan_step(plan or case.plan()),
        onboarding_config=ONBOARDING_CONFIG,
    )


def golden_plan_with(case: GoldenCase, field_name: str, source: str) -> MappingPlan:
    """
    The golden plan with one field answered differently, as an agent might.
    """
    plan = case.plan()
    mappings = [m for m in plan.mappings if m.field_name != field_name]
    mappings.append(
        ColumnMapping(
            field_name=field_name,
            source_column=source,
            confidence=0.9,
            rationale="the only plausible column",
        )
    )
    return MappingPlan(mappings=mappings)


class TestGoldenCases:
    def test_cover_every_file_and_field(self):
        files = sorted(p.name for p in DATA_DIR.glob("*.tsv"))
        assert [case.filename for case in GOLDEN_CASES] == files
        for case in GOLDEN_CASES:
            assert sorted([*case.sources, *case.issue_fields]) == sorted(FIELD_NAMES)

    def test_get_golden_case(self):
        assert get_golden_case("01-clean.tsv").path == DATA_DIR / "01-clean.tsv"
        with pytest.raises(KeyError):
            get_golden_case("nope.tsv")


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_ranking(case: GoldenCase):
    """
    Candidate ranking puts every expected source column first, finds no column
    for an optional field that has none, and leaves the agent a real choice
    for the fields that should become issues.
    """
    context = build_mapping_context(OrderFields, read_table(case.path))
    candidates = {f.field_name: f.candidates for f in context.fields}
    for field_name, source in case.sources.items():
        if source is None:
            assert candidates[field_name] == []
        else:
            assert candidates[field_name][0].column == source
    for field_name, columns in case.issue_fields.items():
        ranked = candidates[field_name]
        sure = {c.column for c in ranked if c.compatibility == "compatible"}
        if case.issue_kind(field_name) == "bad_values":
            # The right column's values fail too often, so it is never compatible.
            assert not set(columns) & sure
            continue
        if not columns:
            # No column holds it. Whole amounts such as 24.00 read as whole
            # numbers, so a column of money may be a partial candidate.
            assert not sure
            continue
        # The columns tied at the best name tier are the ones the agent cannot tell apart.
        tied: list[str] = []
        if ranked:
            best_tier = ranked[0].name_tier
            tied = [c.column for c in ranked if c.name_tier == best_tier]
        assert sorted(tied) == sorted(columns)


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_golden_plan_end_to_end(case: GoldenCase):
    """
    With the agent's answer fixed to the golden plan, validation and execution
    produce the expected status, issues, quarantine, and findings, and the
    evaluation scores every field as correct.
    """
    result = run(case)
    assert result.status == case.expected_status
    kinds = sorted(issue.kind for issue in result.plan.issues)
    assert kinds == case.expected_issue_kinds
    severities = [finding.severity for finding in result.findings]
    assert severities.count("warning") == case.expected_warnings
    assert severities.count("info") == case.expected_infos
    if result.quarantine_df is not None:
        assert result.quarantine_df.height == case.expected_quarantine
        assert (
            result.typed_df.height == result.context.n_rows - case.expected_quarantine
        )
    score = score_case(OrderFields, case, result)
    assert score.correct_fields == score.fields
    assert score.silent_errors == []
    assert score.status_ok


def test_golden_evaluation_summary():
    scores = [score_case(OrderFields, case, run(case)) for case in GOLDEN_CASES]
    summary = summarize_scores(scores)
    assert summary.mapping_accuracy == 1.0
    assert summary.silent_error_rate == 0.0
    assert summary.status_accuracy == 1.0


class TestScenarios:
    def test_renamed_columns_are_tier1(self):
        context = build_mapping_context(
            OrderFields, read_table(get_golden_case("02-renamed.tsv").path)
        )
        for field in context.fields:
            assert field.candidates[0].name_tier == 1

    def test_dirty_values_parse_rates(self):
        context = build_mapping_context(
            OrderFields, read_table(get_golden_case("03-dirty-values.tsv").path)
        )
        top = {f.field_name: f.candidates[0] for f in context.fields}
        assert top["order_date"].parse_rate == pytest.approx(28 / 30)
        assert top["quantity"].parse_rate == 1.0  # 44.0 too
        assert top["quantity"].converted == "4%: trailing .0 removed (1)"
        assert top["amount"].parse_rate == pytest.approx(29 / 30)
        assert top["status"].parse_rate == pytest.approx(25 / 27)
        assert sorted(top["status"].failed_examples) == [
            "awaiting payment",
            "shipped, then returned by customer",
        ]

    def test_dirty_values_result_tables(self):
        """
        The three result tables of 03-dirty-values show the data lifecycle: a
        cell set to null keeps its raw value in the Mapped Table only.
        """
        result = run(get_golden_case("03-dirty-values.tsv"))
        assert result.mapped_df["_row_no"][2] == 3
        assert result.mapped_df["status"][2] == "awaiting payment"
        assert result.normalized_df["status"][2] is None
        assert result.typed_df["status"][2] is None
        assert result.typed_df["status"].null_count() == 5
        assert result.quarantine_df["_row_no"].to_list() == [5, 8, 17, 21, 25]
        assert result.typed_df.filter(_row_no=12)["quantity"].to_list() == [44]

    def test_ambiguous_dates_cannot_be_picked(self):
        """
        In 04, Date 1 and Date 2 tie on name and parse rate, and neither is
        always earlier: picking one is turned into an ambiguous issue.
        """
        case = get_golden_case("04-ambiguous.tsv")
        result = run(case, golden_plan_with(case, "order_date", "Date 1"))
        assert result.status == "needs_review"
        issue = result.plan.issues[0]
        assert (issue.field_name, issue.kind) == ("order_date", "ambiguous")
        assert issue.candidates == ["Date 1", "Date 2"]
        assert issue.evidence.comparisons[0].counts == {
            "a_less_than_b": 13,
            "a_equal_b": 0,
            "a_greater_than_b": 12,
        }

    @pytest.mark.parametrize("source", ["Order Date", "Ship Date"])
    def test_threshold_edge_cannot_be_overruled(self, source):
        """
        In 08, a quarter of Order Date is in a rejected format: mapping it would
        set a quarter of the orders aside, and mapping Ship Date instead would
        be a silent error. Both become a bad_values issue.
        """
        case = get_golden_case("08-large-threshold-edge.tsv")
        context = build_mapping_context(OrderFields, read_table(case.path))
        order_date = [f for f in context.fields if f.field_name == "order_date"][0]
        assert [(c.column, c.compatibility) for c in order_date.candidates] == [
            ("Ship Date", "compatible"),
            ("Order Date", "partial"),
        ]
        result = run(case, golden_plan_with(case, "order_date", source))
        issue = result.plan.issues[0]
        assert (issue.field_name, issue.kind) == ("order_date", "bad_values")
        assert "only 75% of its values parse, below the 80%" in issue.message

    def test_broken_names_the_duplicates(self):
        result = run(get_golden_case("05-broken.tsv"))
        duplicate = [
            issue
            for issue in result.plan.issues
            if issue.kind == "duplicate_identifier"
        ][0]
        assert "ON-7003" in duplicate.message
        assert "ON-7011" in duplicate.message
        assert duplicate.evidence.duplicate_values == {
            "ON-7003": [3, 7],
            "ON-7011": [11, 15],
        }


class TestReports:
    def test_renamed(self):
        lines = render_report(run(get_golden_case("02-renamed.tsv"))).splitlines()
        assert lines[0] == "# `02-renamed.tsv`: success"
        assert "All 25 rows were loaded. 5 of 5 fields have a column." in lines
        assert (
            "| quantity | — | — | — | t4 · 100% | — | **t1 · 100%** | — | — | — |"
            in lines
        )

    def test_dirty_values(self):
        lines = render_report(run(get_golden_case("03-dirty-values.tsv"))).splitlines()
        assert (
            "25 of 30 rows were loaded; 5 were set aside. 5 of 5 fields have a column."
            in lines
        )
        assert (
            "| quantity | null value | 2 | 8, 21 | N/A, - | rows quarantined |" in lines
        )
        assert (
            "| status | parse failure | 2 | 3, 14 | awaiting payment, shipped, then returned by customer | cells set to null |"
            in lines
        )
        assert (
            "| 25 | BL-30025 | 2026-10-14 | 2026-10-19 | 60 | 1.440,00 | Returned (damaged cases) | amount: parse_failure |"
            in lines
        )

    def test_broken(self):
        lines = render_report(run(get_golden_case("05-broken.tsv"))).splitlines()
        assert (
            "2 questions need your decision before this file can be loaded. Nothing was loaded yet."
            in lines
        )
        assert "### 1. `quantity`: no column holds it" in lines
        assert "### 2. `order_id`: values repeat" in lines
        assert "| `ON-7003` | 3, 7 |" in lines
        assert any(line.startswith("| 3 | ON-7003 |") for line in lines)
