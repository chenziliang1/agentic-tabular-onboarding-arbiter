import enum
import re

import pytest

from onboarding_arbiter.api import (
    OnboardingConfig,
    confirm,
    fixed_plan_step,
    onboard,
    save_plan,
)
from onboarding_arbiter.core.agent import AgentConfig, cross_field_facts
from onboarding_arbiter.core.candidates import (
    RankingConfig,
    build_mapping_context,
    compare_columns,
)
from onboarding_arbiter.core.field_spec import Policy
from onboarding_arbiter.core.mapping_plan import (
    ColumnMapping,
    MappingIssue,
    MappingPlan,
)
from onboarding_arbiter.core.parsers import (
    DateParser,
    DatetimeParser,
    EnumParser,
    FloatParser,
    IntParser,
    StrParser,
)
from onboarding_arbiter.core.plan_validation import (
    FieldDays,
    FieldSizes,
    FieldSum,
    ValidationConfig,
    attach_issue_evidence,
    check_field_relations,
    describe_field_days,
    describe_field_order,
    describe_field_sizes,
    describe_field_sum,
    validate_plan,
)
from onboarding_arbiter.core.read_table import ROW_NO_COLUMN, RawTable
from onboarding_arbiter.core.reading import parse_reading
from onboarding_arbiter.core.sender_note import make_sender_note
from tests.fixtures import (
    make_fields,
    mapping,
    note_spec,
    order_date_spec,
    order_id_spec,
    plan_of,
    quantity_spec,
    write_file,
    write_table,
)

FIELDS = make_fields()
#: order_id, order_date, quantity: for the tie and rejected column checks.
DATED_FIELDS = make_fields(order_id_spec(), order_date_spec(), quantity_spec())


def validate(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
    validation_config: ValidationConfig | None = None,
    ranking_config: RankingConfig | None = None,
) -> MappingPlan:
    context = build_mapping_context(
        field_def_enum, raw_table, ranking_config=ranking_config
    )
    return validate_plan(
        field_def_enum,
        raw_table,
        plan,
        context,
        validation_config=validation_config,
        ranking_config=ranking_config,
    )


def kinds(plan: MappingPlan) -> list[tuple[str | None, str]]:
    return [(issue.field_name, issue.kind) for issue in plan.issues]


@pytest.fixture
def table(tmp_path) -> RawTable:
    # A1 repeats; row 4 has no ID.
    return write_table(tmp_path, "ID\tQty\tMemo\nA1\t1\tx\nA2\t2\t\nA1\t3\ty\n\t4\tz\n")


@pytest.fixture
def unique_table(tmp_path) -> RawTable:
    return write_table(tmp_path, "ID\tQty\tMemo\nA1\t1\tx\nA2\t2\t\n")


@pytest.fixture
def dated_table(tmp_path) -> RawTable:
    # Date 1 and Date 2: same tier (2, keyword "date"), both parse fully.
    return write_table(
        tmp_path,
        "ID\tDate 1\tDate 2\tQty\n"
        "A1\t2026-10-01\t2026-10-03\t1\n"
        "A2\t2026-10-05\t2026-10-04\t2\n"
        "A3\t2026-10-06\t2026-10-09\t3\n",
    )


def test_validation_config_resolves_field_override():
    config = ValidationConfig(review_threshold=0.7)
    assert config.review_threshold_for(quantity_spec()) == 0.7
    assert config.review_threshold_for(quantity_spec(review_threshold=0.0)) == 0.0


class TestStructure:
    def test_valid(self, unique_table):
        plan = plan_of(order_id="ID", quantity="Qty", note=None)
        validated = validate(FIELDS, unique_table, plan)
        assert validated.is_resolved
        assert validated == plan

    def test_problems(self, unique_table):
        plan = MappingPlan(
            mappings=[
                mapping("order_id", "ID"),
                mapping("quantity", "Qty"),
                mapping("quantity", "Qty2"),
                mapping("bogus", None),
            ],
            issues=[MappingIssue(field_name="ghost", kind="other", message="?")],
        )
        validated = validate(FIELDS, unique_table, plan)
        assert kinds(validated) == [
            ("ghost", "other"),
            ("quantity", "invalid_plan"),  # Qty2 does not exist
            (None, "invalid_plan"),  # unknown field bogus
            (None, "invalid_plan"),  # issue for unknown field ghost
            ("quantity", "invalid_plan"),  # mapped twice
            ("note", "invalid_plan"),  # neither mapped nor an issue
        ]
        assert validated.mappings == plan.mappings

    def test_field_covered_by_issue(self, unique_table):
        plan = MappingPlan(
            mappings=[mapping("order_id", "ID"), mapping("note", None)],
            issues=[
                MappingIssue(field_name="quantity", kind="no_candidate", message="none")
            ],
        )
        assert kinds(validate(FIELDS, unique_table, plan)) == [
            ("quantity", "no_candidate")
        ]


class TestColumnsAndConfidence:
    def test_reused_column(self, unique_table):
        plan = plan_of(order_id="ID", quantity="Qty", note="Qty")
        validated = validate(FIELDS, unique_table, plan)
        assert kinds(validated) == [(None, "ambiguous")]
        assert validated.issues[0].candidates == ["Qty"]
        assert "quantity, note" in validated.issues[0].message

    def test_reused_column_allowed(self, unique_table):
        plan = plan_of(order_id="ID", quantity="Qty", note="Qty")
        config = ValidationConfig(allow_column_reuse=True)
        assert validate(FIELDS, unique_table, plan, config).is_resolved

    def test_required_without_column(self, unique_table):
        plan = plan_of(order_id="ID", quantity=None, note=None)
        assert kinds(validate(FIELDS, unique_table, plan)) == [
            ("quantity", "no_candidate")
        ]

    def test_low_confidence(self, unique_table):
        plan = MappingPlan(
            mappings=[
                mapping("order_id", "ID", 0.6),
                mapping("quantity", "Qty", 0.8),
                mapping("note", None, 0.1),
            ]
        )
        assert kinds(validate(FIELDS, unique_table, plan)) == [
            ("order_id", "ambiguous")
        ]
        strict = validate(
            FIELDS, unique_table, plan, ValidationConfig(review_threshold=0.9)
        )
        assert kinds(strict) == [("order_id", "ambiguous"), ("quantity", "ambiguous")]
        field_override = make_fields(
            order_id_spec(), quantity_spec(review_threshold=0.85), note_spec()
        )
        assert kinds(validate(field_override, unique_table, plan)) == [
            ("order_id", "ambiguous"),
            ("quantity", "ambiguous"),
        ]


class TestIdentifier:
    def test_duplicate_identifier(self, table):
        plan = plan_of(order_id="ID", quantity="Qty", note="Memo")
        validated = validate(FIELDS, table, plan)
        assert kinds(validated) == [("order_id", "duplicate_identifier")]
        assert "A1" in validated.issues[0].message

    def test_values_are_compared_as_read(self, tmp_path):
        """1200 and 1,200 are one number, as the executor counts them."""
        fields = make_fields(order_id_spec(parser=IntParser()), quantity_spec())
        text = "ID\tQty\n1200\t3\n1,200\t4\n77\t5\n77\t6\n"
        validated = validate(
            fields, write_table(tmp_path, text), plan_of(order_id="ID", quantity="Qty")
        )
        [issue] = validated.issues
        assert issue.kind == "duplicate_identifier"
        assert issue.message.endswith("appear more than once: 1200 / 1,200, 77")
        attached = attach_issue_evidence(fields, write_table(tmp_path, text), validated)
        assert attached.issues[0].evidence.duplicate_values == {
            "1200 / 1,200": [1, 2],
            "77": [3, 4],
        }

    def test_rows_set_aside_are_not_compared(self, tmp_path):
        """
        The second R1 has a quantity that does not read and is set aside before
        duplicates are counted, as the executor does: no question.
        """
        rows = "".join(f"R{i}\t{i}\tn\n" for i in range(2, 12))
        text = "ID\tQty\tMemo\nR1\t5\tx\nR1\tabc\ty\n" + rows
        plan = plan_of(order_id="ID", quantity="Qty", note="Memo")
        assert validate(FIELDS, write_table(tmp_path, text), plan).issues == []
        # Read alike, the two rows are a question.
        text = text.replace("abc", "6")
        validated = validate(FIELDS, write_table(tmp_path, text), plan)
        assert kinds(validated) == [("order_id", "duplicate_identifier")]

    def test_left_to_executor_unless_error(self, table):
        plan = plan_of(order_id="ID", quantity="Qty", note="Memo")
        keep_first = make_fields(
            order_id_spec(on_duplicate=Policy.KEEP_FIRST), quantity_spec(), note_spec()
        )
        assert validate(keep_first, table, plan).is_resolved

    def test_identifier_not_mapped(self, table):
        plan = MappingPlan(
            mappings=[mapping("quantity", "Qty"), mapping("note", "Memo")],
            issues=[MappingIssue(field_name="order_id", kind="ambiguous", message="?")],
        )
        assert kinds(validate(FIELDS, table, plan)) == [("order_id", "ambiguous")]
        missing_column = plan_of(order_id="Nope", quantity="Qty", note=None)
        assert kinds(validate(FIELDS, table, missing_column)) == [
            ("order_id", "invalid_plan")
        ]

    def test_reported_issue_not_repeated(self, table):
        agent_issue = MappingIssue(
            field_name="order_id", kind="duplicate_identifier", message="dupes"
        )
        plan = plan_of(order_id="ID", quantity="Qty", note="Memo")
        plan.issues.append(agent_issue)
        assert validate(FIELDS, table, plan).issues == [agent_issue]


class TestTieCheck:
    def test_tie_becomes_an_issue(self, dated_table):
        plan = plan_of(order_id="ID", order_date="Date 1", quantity="Qty")
        validated = validate(DATED_FIELDS, dated_table, plan)
        assert kinds(validated) == [("order_date", "ambiguous")]
        issue = validated.issues[0]
        assert issue.candidates == ["Date 1", "Date 2"]
        assert "same name tier (2) and parse rate (1.00)" in issue.message
        # The mapping is kept, to show what the agent leaned towards.
        assert validated.get_mapping("order_date").source_column == "Date 1"

    def test_can_be_turned_off(self, dated_table):
        plan = plan_of(order_id="ID", order_date="Date 1", quantity="Qty")
        config = ValidationConfig(review_ties=False)
        assert validate(DATED_FIELDS, dated_table, plan, config).is_resolved

    @pytest.mark.parametrize("column", ["Date 1", "Date 7", "Date 16", "Date 20"])
    def test_a_full_shortlist_hides_no_tie(self, tmp_path, column):
        """Whether a person is asked must not depend on the place in the file."""
        names = [f"Date {n}" for n in range(1, 21)]
        table = write_table(
            tmp_path,
            "\t".join(["ID", "Qty", *names])
            + "\nA1\t1"
            + "\t2026-10-01" * 20
            + "\nA2\t2"
            + "\t2026-10-02" * 20
            + "\n",
        )
        plan = plan_of(order_id="ID", order_date=column, quantity="Qty")
        (issue,) = validate(DATED_FIELDS, table, plan).issues
        assert (issue.kind, issue.candidates[0]) == ("ambiguous", column)
        assert set(issue.candidates) == set(names)

    @pytest.mark.parametrize("column", ["Date", "Date__16", "Date__20"])
    def test_repeated_headers_tie_by_the_name_in_the_file(self, tmp_path, column):
        spec = order_date_spec(candidate_columns=("date",), keywords=())
        fields = make_fields(order_id_spec(), spec)
        header = "\t".join(["ID", *["Date"] * 20])
        rows = "".join(f"A{n}" + f"\t2026-10-0{n}" * 20 + "\n" for n in range(1, 4))
        table = write_table(tmp_path, f"{header}\n{rows}")
        plan = plan_of(order_id="ID", order_date=column)
        (issue,) = validate(fields, table, plan).issues
        assert len(issue.candidates) == 20

    def test_used_columns_do_not_tie(self, dated_table):
        # Date 2 feeds another field, so it is not a rival.
        plan = plan_of(
            order_id="ID", order_date="Date 1", quantity="Qty", ghost="Date 2"
        )
        config = ValidationConfig(allow_column_reuse=True)
        validated = validate(DATED_FIELDS, dated_table, plan, config)
        assert ("order_date", "ambiguous") not in kinds(validated)

    def test_no_tie_for_distinct_evidence(self, tmp_path):
        raw_table = write_table(
            tmp_path,
            "ID\tOrder Date\tShip Date\tQty\nA1\t2026-10-01\t2026-10-02\t1\n",
        )
        plan = plan_of(order_id="ID", order_date="Order Date", quantity="Qty")
        assert validate(DATED_FIELDS, raw_table, plan).is_resolved

    def test_no_tie_between_nameless_columns(self, tmp_path):
        # When and Then parse alike but their names say nothing (tier 4), so a
        # tie between them carries no name evidence and is not checked.
        raw_table = write_table(
            tmp_path, "ID\tWhen\tThen\tQty\nA1\t2026-10-01\t2026-10-02\t1\n"
        )
        plan = plan_of(order_id="ID", order_date="When", quantity="Qty")
        assert validate(DATED_FIELDS, raw_table, plan).is_resolved

    def test_long_texts_tie_only_on_exact_names(self, tmp_path):
        # Any text parses, so equal parse rates say nothing: content decides.
        note = note_spec(is_long_text=True, keywords=("note",))
        fields = make_fields(order_id_spec(), note)
        raw_table = write_table(tmp_path, "ID\tNote A\tNote B\nA1\tx\ty\n")
        plan = plan_of(order_id="ID", note="Note A")
        assert validate(fields, raw_table, plan).is_resolved
        twice = write_table(tmp_path, "ID\tNote\tNote\nA1\tx\ty\n", name="b.tsv")
        validated = validate(fields, twice, plan_of(order_id="ID", note="Note"))
        assert kinds(validated) == [("note", "ambiguous")]

    def test_a_tie_under_a_persons_reading(self, tmp_path):
        """
        Read as the schema says, `Placed` holds no dates and is in no list; as a
        person said to read it, it ties with `Due`, which reads either way.
        """
        spec = order_date_spec(parser=DateParser(formats=("%m/%d/%Y",)))
        fields = make_fields(order_id_spec(), spec)
        text = "ID\tPlaced date\tDue date\nA1\t25/10/2026\t01/02/2026\n"
        text += "A2\t26/10/2026\t03/04/2026\n"
        reading = parse_reading(spec, "DD/MM/YYYY")
        for confirmed in (False, True):
            chosen = ColumnMapping(
                field_name="order_date",
                source_column="Placed date",
                confidence=0.95,
                rationale="test",
                reading=reading,
                confirmed=confirmed,
            )
            plan = MappingPlan(mappings=[mapping("order_id", "ID"), chosen])
            validated = validate(fields, write_table(tmp_path, text), plan)
            doubts = validated.settled if confirmed else validated.issues
            assert [(i.kind, i.candidates) for i in doubts] == [
                ("ambiguous", ["Placed date", "Due date"])
            ]

    def test_no_tie_for_unlisted_column(self, dated_table):
        # Qty is not on order_date's shortlist at all.
        plan = plan_of(order_id="ID", order_date="Qty", quantity="Date 1")
        config = ValidationConfig(
            allow_column_reuse=True, review_rejected_columns=False
        )
        assert validate(DATED_FIELDS, dated_table, plan, config).is_resolved

    def test_field_missing_from_context(self, dated_table):
        plan = plan_of(order_id="ID", order_date="Date 1", quantity="Qty")
        context = build_mapping_context(DATED_FIELDS, dated_table)
        context.fields = []
        validated = validate_plan(DATED_FIELDS, dated_table, plan, context)
        assert validated.is_resolved


class TestRejectedColumnCheck:
    @pytest.fixture
    def half_bad(self, tmp_path) -> RawTable:
        # Order Date parses 50%, below the default 80%.
        return write_table(
            tmp_path,
            "ID\tOrder Date\tShip Date\tQty\n"
            "A1\t2026-10-01\t2026-10-02\t1\n"
            "A2\t01.10.2026\t2026-10-03\t2\n",
        )

    def test_mapping_below_min_parse_rate(self, half_bad):
        plan = plan_of(order_id="ID", order_date="Order Date", quantity="Qty")
        validated = validate(DATED_FIELDS, half_bad, plan)
        assert kinds(validated) == [("order_date", "bad_values")]
        assert (
            "only 50% of its values parse, below the 80%" in validated.issues[0].message
        )
        assert validated.issues[0].candidates == ["Order Date"]

    def test_exact_name_dropped_for_no_column(self, half_bad):
        """Mapping an optional field to no column ignores the column just as much."""
        fields = make_fields(
            order_id_spec(), order_date_spec(required=False), quantity_spec()
        )
        plan = plan_of(order_id="ID", order_date=None, quantity="Qty")
        validated = validate(fields, half_bad, plan)
        assert kinds(validated) == [("order_date", "bad_values")]
        assert validated.issues[0].candidates == ["Order Date"]
        assert "The agent used no column instead" in validated.issues[0].message

    def test_ignored_exact_name(self, half_bad):
        plan = plan_of(order_id="ID", order_date="Ship Date", quantity="Qty")
        validated = validate(DATED_FIELDS, half_bad, plan)
        assert kinds(validated) == [("order_date", "bad_values")]
        assert validated.issues[0].candidates == ["Order Date", "Ship Date"]
        assert "The agent used `Ship Date` instead" in validated.issues[0].message

    def test_switch_and_thresholds(self, half_bad):
        plan = plan_of(order_id="ID", order_date="Order Date", quantity="Qty")
        config = ValidationConfig(review_rejected_columns=False)
        assert validate(DATED_FIELDS, half_bad, plan, config).is_resolved
        lenient = RankingConfig(min_parse_rate=0.4)
        assert validate(
            DATED_FIELDS, half_bad, plan, ranking_config=lenient
        ).is_resolved
        # A field override of 0.0 means "accept any parse rate", not "unset".
        zero = make_fields(
            order_id_spec(), order_date_spec(min_parse_rate=0.0), quantity_spec()
        )
        assert validate(zero, half_bad, plan).is_resolved

    def test_empty_column_is_not_rejected(self, tmp_path):
        """It has no bad values; see TestEmptyRequiredColumn."""
        raw_table = write_table(tmp_path, "ID\tQty\tQuantity\nA1\t1\t\nA2\t2\t\n")
        plan = plan_of(order_id="ID", quantity="Quantity", note=None)
        assert kinds(validate(FIELDS, raw_table, plan)) == [
            ("quantity", "no_candidate")
        ]


class TestAttachIssueEvidence:
    def test_ambiguous(self, dated_table):
        plan = MappingPlan(
            issues=[
                MappingIssue(
                    field_name="order_date",
                    kind="ambiguous",
                    candidates=["Date 1", "Date 2", "Nope"],
                    message="?",
                )
            ]
        )
        evidence = (
            attach_issue_evidence(DATED_FIELDS, dated_table, plan).issues[0].evidence
        )
        assert [c.column for c in evidence.columns] == ["Date 1", "Date 2"]
        assert evidence.comparisons[0].counts == {
            "a_less_than_b": 2,
            "a_equal_b": 0,
            "a_greater_than_b": 1,
        }
        assert evidence.sample_columns == ["_row_no", "Date 1", "Date 2"]
        assert [row[0] for row in evidence.sample_rows] == [1, 2, 3]

    def test_rows_capped(self, tmp_path):
        rows = "".join(
            f"A{i}\t2026-10-01\t2026-10-0{i % 9 + 1}\t1\n" for i in range(30)
        )
        raw_table = write_table(tmp_path, "ID\tDate 1\tDate 2\tQty\n" + rows)
        plan = MappingPlan(
            issues=[
                MappingIssue(
                    field_name="order_date",
                    kind="ambiguous",
                    candidates=["Date 1", "Date 2"],
                    message="?",
                )
            ]
        )
        evidence = (
            attach_issue_evidence(DATED_FIELDS, raw_table, plan).issues[0].evidence
        )
        assert len(evidence.sample_rows) == 8
        assert evidence.sample_rows[0][0] == 1

    def test_missing_and_bad_values(self, unique_table):
        for kind in ("no_candidate", "bad_values"):
            plan = MappingPlan(
                issues=[MappingIssue(field_name="quantity", kind=kind, message="?")]
            )
            evidence = (
                attach_issue_evidence(FIELDS, unique_table, plan).issues[0].evidence
            )
            assert [c.column for c in evidence.columns] == ["Qty", "ID", "Memo"]
            assert evidence.sample_rows == []

    def test_duplicates(self, table):
        plan = MappingPlan(
            issues=[
                MappingIssue(
                    field_name="order_id",
                    kind="duplicate_identifier",
                    candidates=["ID"],
                    message="?",
                )
            ]
        )
        evidence = attach_issue_evidence(FIELDS, table, plan).issues[0].evidence
        assert evidence.duplicate_values == {"A1": [1, 3]}
        assert [row[0] for row in evidence.sample_rows] == [1, 3]

    def test_other_issues_left_alone(self, table):
        plan = MappingPlan(
            issues=[
                MappingIssue(field_name=None, kind="other", message="?"),
                MappingIssue(
                    field_name="order_id",
                    kind="ambiguous",
                    candidates=["Nope"],
                    message="?",
                ),
            ]
        )
        issues = attach_issue_evidence(FIELDS, table, plan).issues
        assert [issue.evidence for issue in issues] == [None, None]


def date_spec(field_name: str, **overrides):
    return order_date_spec(
        field_name=field_name,
        display_name=field_name,
        **{"required": False, "keywords": (), **overrides},
    )


class TestFieldOrders:
    FIELDS = make_fields(
        order_id_spec(),
        date_spec("ordered"),
        date_spec("shipped"),
        date_spec("arrived"),
    )
    ORDER = ("ordered", "shipped", "arrived")
    # Columns A, B, and C of a row or two could often be the other way round:
    # TestSwaps asks about that.
    CONFIG = ValidationConfig(field_orders=[ORDER], review_swaps=False)

    def check(self, tmp_path, rows, **sources):
        table = write_table(tmp_path, "ID\tA\tB\tC\n" + rows)
        sources = {"ordered": "A", "shipped": "B", "arrived": "C", **sources}
        plan = plan_of(order_id="ID", **sources)
        plan = validate(self.FIELDS, table, plan, self.CONFIG)
        return attach_issue_evidence(self.FIELDS, table, plan).issues

    def test_equal_values_are_in_order(self, tmp_path):
        rows = "1\t2026-01-01\t2026-01-01\t2026-01-02\n"
        assert self.check(tmp_path, rows) == []

    def test_swapped_columns(self, tmp_path):
        rows = (
            "1\t2026-01-01\t2026-01-02\t2026-01-03\n"
            "2\t2026-02-01\t2026-02-02\t2026-02-03\n"
        )
        [issue] = self.check(tmp_path, rows, ordered="B", shipped="A")
        assert (issue.field_name, issue.kind) == (None, "order_conflict")
        assert issue.candidates == ["B", "A"]  # arrived is in order with both
        assert "ordered is never later than shipped" in issue.message
        assert (
            "ordered (`B`) is later than shipped (`A`) in 2 of the 2 rows"
            in issue.message
        )
        assert issue.evidence.sample_columns == [ROW_NO_COLUMN, "B", "A"]
        assert len(issue.evidence.sample_rows) == 2

    def test_one_row_is_enough_and_is_shown(self, tmp_path):
        good = "".join(f"{i}\t2026-01-01\t2026-01-02\t2026-01-03\n" for i in range(20))
        rows = good + "20\t2026-05-05\t2026-01-02\t2026-06-03\n"
        [issue] = self.check(tmp_path, rows)
        assert "in 1 of the 21 rows" in issue.message
        assert "(row 21)" in issue.message
        assert [r[1:] for r in issue.evidence.sample_rows] == [
            ["2026-05-05", "2026-01-02"]
        ]

    def test_every_conflict_has_a_row_among_the_examples(self, tmp_path):
        early = "".join(
            f"{i}\t2026-01-02\t2026-01-01\t2026-01-09\n" for i in range(1, 31)
        )
        rows = early + "31\t2026-01-01\t2026-01-05\t2026-01-03\n"
        [issue] = self.check(tmp_path, rows)
        assert "19, 20, and 10 more)" in issue.message
        assert "(row 31)" in issue.message
        row_nos = [r[0] for r in issue.evidence.sample_rows]
        assert row_nos == [1, 2, 3, 4, 5, 6, 7, 31]

    def test_percent_and_decimal_of_the_same_value_are_equal(self, tmp_path):
        parser = FloatParser(allow_percent=True)
        fields = make_fields(
            order_id_spec(),
            money_spec("low", parser=parser),
            money_spec("high", parser=parser),
        )
        config = ValidationConfig(field_orders=[("low", "high")])
        plan = plan_of(order_id="ID", low="Low", high="High")
        for low, broken in (("35%", False), ("35.0001%", True)):
            table = write_table(tmp_path, f"ID\tLow\tHigh\n1\t{low}\t0.35\n")
            assert bool(validate(fields, table, plan, config).issues) is broken

    def test_times_are_compared_as_instants(self, tmp_path):
        """At the end of summer time one hour happens twice on the clock."""
        parser = DatetimeParser(
            formats=("%Y-%m-%dT%H:%M%z",), timezone="America/New_York"
        )
        fields = make_fields(
            order_id_spec(),
            date_spec("a", parser=parser),
            date_spec("b", parser=parser),
        )
        config = ValidationConfig(field_orders=[("a", "b")])
        plan = plan_of(order_id="ID", a="A", b="B")
        earlier, later = "2026-11-01T05:30+0000", "2026-11-01T06:10+0000"
        for a, b, broken in ((earlier, later, False), (later, earlier, True)):
            table = write_table(tmp_path, f"ID\tA\tB\n1\t{a}\t{b}\n")
            assert bool(validate(fields, table, plan, config).issues) is broken
            counts = compare_columns(fields.a.value, table, "A", "B").counts
            assert counts["a_greater_than_b"] == int(broken)

    @pytest.mark.parametrize("middle", ["", "someday"])
    def test_a_gap_in_the_middle_hides_nothing(self, tmp_path, middle):
        rows = f"1\t2026-01-09\t{middle}\t2026-01-03\n"
        assert "ordered (`A`) is later than arrived (`C`)" in str(
            [i.message for i in self.check(tmp_path, rows)]
        )
        [issue] = self.check(tmp_path, rows, shipped=None)
        assert issue.candidates == ["A", "C"]

    def test_unreadable_values_and_missing_columns_are_left_to_others(self, tmp_path):
        rows = "1\tsoon\t\t2026-01-03\n"
        kinds = [i.kind for i in self.check(tmp_path, rows, arrived="Nope")]
        assert "order_conflict" not in kinds

    def test_numbers(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            quantity_spec(),
            quantity_spec(field_name="limit", candidate_columns=()),
        )
        table = write_table(tmp_path, "ID\tQty\tLimit\n1\t10\t9\n")
        plan = plan_of(order_id="ID", quantity="Qty", limit="Limit")
        config = ValidationConfig(field_orders=[("quantity", "limit")])
        [issue] = validate(fields, table, plan, config).issues
        assert "quantity is never larger than limit." in issue.message

    def test_description(self):
        specs = {f.value.field_name: f.value for f in self.FIELDS}
        assert describe_field_order(self.ORDER, specs) == (
            "ordered is never later than shipped, and shipped is never later than arrived."
        )

    @pytest.mark.parametrize(
        "order, error",
        [
            (("ordered",), "two or more"),
            (("ordered", "ordered"), "two or more"),
            (("ordered", "nope"), "unknown fields: ['nope']"),
            (("order_id", "text"), "has an order"),
            (("ordered", "at"), "one type"),
            (("at", "at_utc"), "timezone"),
        ],
    )
    def test_orders_that_cannot_be_checked(self, order, error):
        formats = ("%Y-%m-%d %H:%M",)
        fields = make_fields(
            order_id_spec(),
            note_spec(field_name="text"),
            date_spec("ordered"),
            date_spec("at", parser=DatetimeParser(formats=formats)),
            date_spec("at_utc", parser=DatetimeParser(formats=formats, timezone="UTC")),
        )
        with pytest.raises(ValueError, match=re.escape(error)):
            check_field_relations(fields, ValidationConfig(field_orders=[order]))


def money_spec(field_name: str, **overrides):
    defaults = dict(parser=FloatParser(allow_thousands_sep=True), required=False)
    return quantity_spec(
        field_name=field_name,
        display_name=field_name,
        candidate_columns=(),
        **{**defaults, **overrides},
    )


class TestFieldSums:
    FIELDS = make_fields(
        order_id_spec(), money_spec("net"), money_spec("tax"), money_spec("gross")
    )
    SUM = FieldSum(parts=("net", "tax"), total="gross")

    def check(self, tmp_path, rows, field_sum=SUM, **sources):
        table = write_table(tmp_path, "ID\tA\tB\tC\n" + rows)
        sources = {"net": "A", "tax": "B", "gross": "C", **sources}
        config = ValidationConfig(field_sums=[field_sum], review_swaps=False)
        plan = plan_of(order_id="ID", **sources)
        plan = validate(self.FIELDS, table, plan, config)
        return attach_issue_evidence(self.FIELDS, table, plan).issues

    @pytest.mark.parametrize(
        "row",
        [
            "100\t19\t119",
            "0.1\t0.2\t0.3",
            "100\t19\t119.01",  # off by one cent, as rounding can be
            "100\t19\t118.99",
            "1,234.50\t0\t1,234.50",
            "-100\t-19\t-119",
            "9007199254.11\t0.11\t9007199254.23",
        ],
    )
    def test_rows_that_add_up(self, tmp_path, row):
        assert self.check(tmp_path, f"1\t{row}\n") == []

    def test_swapped_columns(self, tmp_path):
        rows = "1\t100\t19\t119\n2\t200\t0\t200\n3\t50\t5\t55\n"
        [issue] = self.check(tmp_path, rows, net="C", gross="A")
        assert (issue.field_name, issue.kind) == (None, "sum_conflict")
        assert issue.candidates == ["C", "B", "A"]
        assert issue.message == (
            "In correct data, net plus tax equals gross in every row. With the chosen columns, "
            "net (`C`) plus tax (`B`) differs from gross (`A`) by more than 0.01 "
            "in 2 of the 3 rows where all of them have a value (rows 1, 3)."
        )
        assert issue.evidence.sample_columns == [ROW_NO_COLUMN, "C", "B", "A"]
        assert [r[1:] for r in issue.evidence.sample_rows] == [
            ["119", "19", "100"],
            ["55", "5", "50"],
        ]

    def test_tolerance(self, tmp_path):
        row = "1\t100\t19\t119.02\n"
        assert [i.kind for i in self.check(tmp_path, row)] == ["sum_conflict"]
        loose = self.SUM.model_copy(update={"tolerance": 0.02})
        assert self.check(tmp_path, row, loose) == []
        exact = self.SUM.model_copy(update={"tolerance": 0.0})
        assert self.check(tmp_path, "1\t0.1\t0.2\t0.3\n", exact) == []

    def test_missing_values_and_columns_are_not_zero(self, tmp_path):
        rows = "1\t100\t\t119\n2\t100\tsome\t119\n"
        assert "sum_conflict" not in [i.kind for i in self.check(tmp_path, rows)]
        rows = "1\t100\t19\t130\n"
        assert self.check(tmp_path, rows, tax=None) == []
        kinds = [i.kind for i in self.check(tmp_path, rows, tax="Nope")]
        assert kinds == ["invalid_plan"]

    @pytest.mark.parametrize(
        "row",
        [
            "1.7e308\t1.7e308\t1.7e308",
            "1e308\t1e308\t5",
            "1.7e308\t1\t5",
            "1\t2\t1.7e308",
            "1000000000000\t0\t1000000000001",
            "5000000000000\t550000000000\t5550000000000.05",
        ],
    )
    def test_extreme_numbers(self, tmp_path, row):
        assert [i.kind for i in self.check(tmp_path, f"1\t{row}\n")] == ["sum_conflict"]

    def test_whole_numbers_are_added_exactly(self, tmp_path):
        names = ("a", "b", "c")
        fields = make_fields(
            order_id_spec(), *(money_spec(n, parser=IntParser()) for n in names)
        )
        field_sum = FieldSum(parts=("a", "b"), total="c", tolerance=0)
        config = ValidationConfig(field_sums=[field_sum])
        plan = plan_of(order_id="ID", a="A", b="B", c="C")
        for total, kinds_ in (
            (9007199254740993, []),
            (9007199254740992, ["sum_conflict"]),
        ):
            text = f"ID\tA\tB\tC\n1\t9007199254740992\t1\t{total}\n"
            issues = validate(fields, write_table(tmp_path, text), plan, config).issues
            assert [i.kind for i in issues] == kinds_

    def test_only_complete_rows_are_counted(self, tmp_path):
        rows = "1\t100\t\t119\n2\t100\t19\t119\n3\t100\t19\t130\n"
        [issue] = self.check(tmp_path, rows)
        assert (
            "in 1 of the 2 rows where all of them have a value (row 3)" in issue.message
        )

    def test_description(self):
        assert describe_field_sum(self.SUM) == "net plus tax equals gross in every row."
        loose = self.SUM.model_copy(update={"tolerance": 5.0})
        assert describe_field_sum(loose) == (
            "net plus tax equals gross in every row, give or take 5."
        )

    @pytest.mark.parametrize(
        "parts, total, error",
        [
            (("net", "net"), "gross", "different fields"),
            (("net", "tax"), "net", "different fields"),
            (("net", "vat"), "gross", "unknown fields: ['vat']"),
            (("net", "tax"), "order_id", "int or float"),
        ],
    )
    def test_sums_that_cannot_be_checked(self, parts, total, error):
        config = ValidationConfig(field_sums=[FieldSum(parts=parts, total=total)])
        with pytest.raises(ValueError, match=re.escape(error)):
            check_field_relations(self.FIELDS, config)

    def test_a_misspelled_rule_is_not_skipped(self, tmp_path):
        field_sum = FieldSum(parts=("net", "vat"), total="gross")
        with pytest.raises(ValueError, match="unknown fields"):
            self.check(tmp_path, "1\t100\t19\t119\n", field_sum)


class TestFieldSizes:
    FIELDS = TestFieldSums.FIELDS
    SIZES = FieldSizes(smallest_first=("tax", "net", "gross"))

    def check(self, tmp_path, rows, sizes=SIZES, **sources):
        table = write_table(tmp_path, "ID\tA\tB\tC\n" + rows)
        sources = {"net": "A", "tax": "B", "gross": "C", **sources}
        config = ValidationConfig(field_sizes=[sizes], review_swaps=False)
        plan = validate(self.FIELDS, table, plan_of(order_id="ID", **sources), config)
        return attach_issue_evidence(self.FIELDS, table, plan).issues

    @pytest.mark.parametrize(
        "row",
        [
            "100\t19\t119",
            "-100\t-19\t-119",  # a refund
            "0\t0\t0",
            "100\t0\t100",
            "100.01\t0\t100",  # off by one cent, as rounding can be
            "100\t\t119",
        ],
    )
    def test_rows_that_fit(self, tmp_path, row):
        assert self.check(tmp_path, f"1\t{row}\n") == []

    def test_swapped_parts(self, tmp_path):
        """Net and tax still add up to gross when swapped; only their size tells."""
        rows = "1\t100\t19\t119\n2\t-50\t-5\t-55\n3\t0\t0\t0\n"
        [issue] = self.check(tmp_path, rows, net="B", tax="A")
        assert (issue.field_name, issue.kind) == (None, "order_conflict")
        assert issue.candidates == ["A", "B"]
        assert issue.message == (
            "In correct data, tax is never larger than net, and net is never larger than "
            "gross, ignoring the sign. With the chosen columns, tax (`A`) is more than 0.01 "
            "larger than net (`B`) in 2 of the 3 rows where all of them have a value (rows 1, 2)."
        )
        assert [r[1:] for r in issue.evidence.sample_rows] == [
            ["100", "19"],
            ["-50", "-5"],
        ]

    def test_swapped_total_without_a_tax_column(self, tmp_path):
        rows = "1\t100\t19\t119\n"
        [issue] = self.check(tmp_path, rows, net="C", gross="A", tax=None)
        assert issue.candidates == ["C", "A"]

    def test_a_gap_in_the_middle_hides_nothing(self, tmp_path):
        [issue] = self.check(tmp_path, "1\t\t19\t5\n")
        assert issue.candidates == ["B", "C"]

    def test_tolerance(self, tmp_path):
        row = "1\t100.02\t0\t100\n"
        assert len(self.check(tmp_path, row)) == 1
        loose = self.SIZES.model_copy(update={"tolerance": 0.02})
        assert self.check(tmp_path, row, loose) == []

    def test_extreme_numbers(self, tmp_path):
        for row in (
            "1.7e308\t1\t5",
            "1e308\t1\t1",
            "1000000000001\t0\t1000000000000",
        ):
            [issue] = self.check(tmp_path, f"1\t{row}\n")
            assert (
                "net (`A`) is more than 0.01 larger than gross (`C`)" in issue.message
            )
            assert "tax (`B`) is" not in issue.message
        for row in ("100\t19\t1.7e308", "1.7e308\t1\t1.7e308", "-1.7e308\t1\t1.7e308"):
            assert self.check(tmp_path, f"1\t{row}\n") == []

    def test_description(self):
        pair = FieldSizes(smallest_first=("tax", "net"), tolerance=2)
        assert describe_field_sizes(pair) == (
            "tax is never larger than net, ignoring the sign, give or take 2."
        )
        exact = pair.model_copy(update={"tolerance": 0.0})
        assert describe_field_sizes(exact) == (
            "tax is never larger than net, ignoring the sign."
        )

    @pytest.mark.parametrize(
        "names, error",
        [
            (("tax", "tax"), "different fields"),
            (("tax", "vat"), "unknown fields: ['vat']"),
            (("tax", "order_id"), "int or float"),
        ],
    )
    def test_sizes_that_cannot_be_checked(self, names, error):
        config = ValidationConfig(field_sizes=[FieldSizes(smallest_first=names)])
        with pytest.raises(ValueError, match=re.escape(error)):
            check_field_relations(self.FIELDS, config)


def count_spec(field_name: str, **overrides):
    defaults = dict(required=False, candidate_columns=())
    return quantity_spec(
        field_name=field_name, display_name=field_name, **{**defaults, **overrides}
    )


class TestFieldDays:
    FIELDS = make_fields(
        order_id_spec(),
        date_spec("out"),
        date_spec("due"),
        date_spec("back"),
        count_spec("days"),
        count_spec("late"),
    )
    DAYS = FieldDays(days="days", start="out", end="back", offset=1)
    LATE = FieldDays(days="late", start="due", end="back", at_least_zero=True)
    RULES = (DAYS, LATE)

    def check(self, tmp_path, rows, rules=RULES, **sources):
        table = write_table(tmp_path, "ID\tA\tB\tC\tD\tE\n" + rows)
        columns = {"out": "A", "due": "B", "back": "C", "days": "D", "late": "E"}
        plan = plan_of(order_id="ID", **{**columns, **sources})
        config = ValidationConfig(field_days=list(rules), review_swaps=False)
        plan = validate(self.FIELDS, table, plan, config)
        return attach_issue_evidence(self.FIELDS, table, plan).issues

    ON_TIME = "1\t2026-01-01\t2026-01-05\t2026-01-05\t5\t0\n"
    LATE_BACK = "2\t2026-01-01\t2026-01-03\t2026-01-05\t5\t2\n"
    EARLY_BACK = "3\t2026-01-01\t2026-01-09\t2026-01-02\t2\t0\n"
    SAME_DAY = "4\t2026-01-01\t2026-01-01\t2026-01-01\t1\t0\n"

    def test_rows_that_count_right(self, tmp_path):
        rows = self.ON_TIME + self.LATE_BACK + self.EARLY_BACK + self.SAME_DAY
        assert self.check(tmp_path, rows) == []

    def test_a_wrong_count(self, tmp_path):
        rows = self.ON_TIME + "2\t2026-01-01\t2026-01-03\t2026-01-05\t4\t2\n"
        [issue] = self.check(tmp_path, rows)
        assert (issue.field_name, issue.kind) == (None, "sum_conflict")
        assert issue.candidates == ["A", "C", "D"]
        assert issue.message == (
            "In correct data, days is the number of days from out to back plus 1 in every row. "
            "With the chosen columns, days (`D`) is not the number of days from out (`A`) to "
            "back (`C`) plus 1 in 1 of the 2 rows where all of them have a value (row 2)."
        )
        assert issue.evidence.sample_columns == [ROW_NO_COLUMN, "A", "C", "D"]
        assert [r[1:] for r in issue.evidence.sample_rows] == [
            ["2026-01-01", "2026-01-05", "4"]
        ]
        assert issue.sender_text.startswith("days (`D`) is not the number of days")
        assert "in row 2. That should not happen." in issue.sender_text

    def test_a_count_below_zero(self, tmp_path):
        """Early back is 0 days late, unless the rule lets the count go below 0."""
        rows = self.EARLY_BACK
        assert self.check(tmp_path, rows) == []
        signed = self.LATE.model_copy(update={"at_least_zero": False})
        [issue] = self.check(tmp_path, rows, (signed,))
        assert "late (`E`) is not the number of days from due (`B`)" in issue.message
        rows = "3\t2026-01-01\t2026-01-09\t2026-01-02\t2\t-7\n"
        assert self.check(tmp_path, rows, (signed,)) == []

    def test_the_offset(self, tmp_path):
        exclusive = self.DAYS.model_copy(update={"offset": 0})
        assert len(self.check(tmp_path, self.ON_TIME, (exclusive,))) == 1
        rows = "1\t2026-01-01\t2026-01-05\t2026-01-05\t4\t0\n"
        assert self.check(tmp_path, rows, (exclusive,)) == []

    def test_a_decoy_date_is_caught(self, tmp_path):
        """A date that keeps every order, but not the count of days late."""
        # F is when the bill is to be paid: after the day out, as a due date is.
        rows = "ID\tA\tB\tC\tD\tE\tF\n" + (self.LATE_BACK + self.ON_TIME).replace(
            "\n", "\t2026-02-01\n"
        )
        table = write_table(tmp_path, rows)
        columns = dict(out="A", due="F", back="C", days="D", late="E")
        plan = plan_of(order_id="ID", **columns)
        config = ValidationConfig(field_orders=[("out", "due")], review_swaps=False)
        assert validate(self.FIELDS, table, plan, config).issues == []
        config = config.model_copy(update={"field_days": [self.LATE]})
        [issue] = validate(self.FIELDS, table, plan, config).issues
        assert "late (`E`) is not the number of days from due (`F`)" in issue.message
        assert "(row 1)" in issue.message

    def test_empty_and_unreadable_values_and_missing_columns(self, tmp_path):
        rows = (
            "1\t2026-01-01\t2026-01-05\t2026-01-05\t\t\n"
            "2\t2026-01-01\tsoon\tlater\tfive\t2\n"
            "3\t2026-01-01\t2026-01-05\t2026-01-05\t5\t0\n"
        )
        # Left to the executor, which reports such values row by row.
        assert "sum_conflict" not in {i.kind for i in self.check(tmp_path, rows)}
        wrong = "1\t2026-01-01\t2026-01-05\t2026-01-05\t9\t9\n"
        assert len(self.check(tmp_path, wrong)) == 2
        assert self.check(tmp_path, wrong, out=None, due=None) == []

    def test_description(self):
        assert describe_field_days(self.DAYS) == (
            "days is the number of days from out to back plus 1 in every row."
        )
        assert describe_field_days(self.LATE) == (
            "late is the number of days from due to back (0 when that is below 0) in every row."
        )
        before = self.DAYS.model_copy(update={"offset": -2})
        assert "from out to back minus 2 in" in describe_field_days(before)

    def test_agents_are_told(self):
        specs = [f.value for f in self.FIELDS]
        config = ValidationConfig(field_days=list(self.RULES))
        facts = cross_field_facts(specs, AgentConfig(), config)
        assert facts == [describe_field_days(rule) for rule in self.RULES]

    @pytest.mark.parametrize(
        "rule, error",
        [
            (dict(days="days", start="out", end="out"), "different fields"),
            (dict(days="days", start="out", end="gone"), "unknown fields: ['gone']"),
            (dict(days="due", start="out", end="back"), "an int field"),
            (dict(days="days", start="late", end="back"), "two date fields"),
            (dict(days="days", start="out", end="at"), "two date fields"),
        ],
    )
    def test_rules_that_cannot_be_checked(self, rule, error):
        fields = make_fields(
            *(f.value for f in self.FIELDS),
            date_spec("at", parser=DatetimeParser(formats=("%Y-%m-%d %H:%M",))),
        )
        config = ValidationConfig(field_days=[FieldDays(**rule)])
        with pytest.raises(ValueError, match=re.escape(error)):
            check_field_relations(fields, config)


class TestSwaps:
    """Two columns that could be the other way round, and nothing says which."""

    FIELDS = make_fields(
        order_id_spec(),
        date_spec("out"),
        date_spec("due", keywords=("due",)),
        date_spec("back", keywords=("back",)),
        date_spec("billed"),
    )
    # As for tool rentals: a field due date and a day back after the day out.
    CONFIG = ValidationConfig(field_orders=[("out", "back", "billed"), ("out", "due")])
    # Both X and Y are on or after Out.
    ROWS = (
        "ID\tOut\tX\tY\n"
        "1\t2026-01-01\t2026-01-05\t2026-01-03\n"
        "2\t2026-01-02\t2026-01-02\t2026-01-09\n"
    )

    def check(self, tmp_path, rows=ROWS, config=CONFIG, plan=None, **sources):
        table = write_table(tmp_path, rows)
        if plan is None:
            plan = plan_of(**{"order_id": "ID", "out": "Out", **sources})
        return validate(self.FIELDS, table, plan, config)

    @pytest.mark.parametrize("due, back", [("X", "Y"), ("Y", "X")])
    def test_either_way_round_is_asked(self, tmp_path, due, back):
        plan = self.check(tmp_path, due=due, back=back, billed=None)
        assert kinds(plan) == [("due", "ambiguous"), ("back", "ambiguous")]
        first, second = plan.issues
        assert first.candidates == [due, back]
        assert second.candidates == [back, due]
        assert first.message.startswith(
            f"`{due}` and `{back}` could hold due and back either way round: swapped,"
        )
        assert first.message.endswith(f"The agent took `{due}` for due (0.95): test")
        assert second.sender_text.endswith("Which of them holds back?")

    def test_one_question_for_each_field(self, tmp_path):
        """Three dates after the day out, each with a rule of its own that cannot be checked."""
        fields = make_fields(
            order_id_spec(), *(date_spec(n) for n in ("out", "a", "b", "c", "y", "z"))
        )
        orders = [("out", "a"), ("out", "b", "y"), ("out", "c", "z")]
        config = ValidationConfig(field_orders=orders)
        rows = self.ROWS.replace("X\tY", "X\tY\tZ").replace(
            "2026-01-03\n", "2026-01-03\t2026-01-04\n"
        )
        rows = rows.replace("2026-01-09\n", "2026-01-09\t2026-01-02\n")
        table = write_table(tmp_path, rows)
        plan = plan_of(order_id="ID", out="Out", a="X", b="Y", c="Z", y=None, z=None)
        issues = validate(fields, table, plan, config).issues
        assert [(i.field_name, i.candidates) for i in issues] == [
            ("a", ["X", "Y", "Z"]),
            ("b", ["Y", "X", "Z"]),
            ("c", ["Z", "X", "Y"]),
        ]
        assert issues[0].message.startswith(
            "`X`, `Y` and `Z` could hold a, b and c in another order: swapped,"
        )

    def test_whatever_the_confidence(self, tmp_path):
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        for m in plan.mappings:
            m.confidence = 1.0
        assert len(self.check(tmp_path, plan=plan).issues) == 2

    def test_a_rule_that_breaks_when_swapped_tells(self, tmp_path):
        rows = (
            "ID\tOut\tX\tY\tZ\n"
            "1\t2026-01-01\t2026-01-05\t2026-01-03\t2026-01-04\n"
            "2\t2026-01-02\t2026-01-02\t2026-01-09\t2026-01-09\n"
        )
        # Back is never after the bill; X is, once.
        plan = self.check(tmp_path, rows, due="X", back="Y", billed="Z")
        assert plan.issues == []

    def test_names_tell(self, tmp_path):
        rows = self.ROWS.replace("X\tY", "Due Day\tBack Day")
        plan = self.check(tmp_path, rows, due="Due Day", back="Back Day", billed=None)
        assert plan.issues == []
        # The other way round the names do not fit: that is asked too.
        plan = self.check(tmp_path, rows, due="Back Day", back="Due Day", billed=None)
        assert len(plan.issues) == 2

    def test_values_tell(self, tmp_path):
        dotted = DateParser(formats=("%Y-%m-%d", "%d.%m.%Y"))
        fields = make_fields(
            *(f.value for f in self.FIELDS if f.name != "back"),
            date_spec("back", parser=dotted),
        )
        rows = self.ROWS.replace("2026-01-09", "31.01.2026")
        table = write_table(tmp_path, rows)
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        assert validate(fields, table, plan, self.CONFIG).issues == []

    def test_rules_that_say_the_same_of_both_tell_nothing(self, tmp_path):
        """Two amounts below the total, or a date without any rule."""
        fields = make_fields(
            order_id_spec(),
            *(count_spec(name) for name in ("fee", "tax", "total")),
        )
        sizes = [
            FieldSizes(smallest_first=("fee", "total")),
            FieldSizes(smallest_first=("tax", "total")),
        ]
        table = write_table(tmp_path, "ID\tA\tB\tC\n1\t1\t2\t9\n")
        plan = plan_of(order_id="ID", fee="A", tax="B", total="C")
        assert (
            validate(fields, table, plan, ValidationConfig(field_sizes=sizes)).issues
            == []
        )
        config = ValidationConfig(field_orders=[("out", "back")])
        plan = self.check(tmp_path, config=config, due="X", back="Y", billed=None)
        assert plan.issues == []

    def test_a_count_of_days_tells(self, tmp_path):
        fields = make_fields(*(f.value for f in self.FIELDS), count_spec("days"))
        rule = FieldDays(days="days", start="out", end="back", offset=1)
        config = self.CONFIG.model_copy(update={"field_days": [rule]})
        table = write_table(
            tmp_path,
            self.ROWS.replace("\n1\t", "\tD\n1\t", 1)
            .replace("2026-01-03\n", "2026-01-03\t3\n")
            .replace("2026-01-09\n", "2026-01-09\t8\n"),
        )
        plan = plan_of(
            order_id="ID", out="Out", due="X", back="Y", billed=None, days="D"
        )
        assert validate(fields, table, plan, config).issues == []

    def test_what_is_asked_already_is_not_asked_again(self, tmp_path):
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        plan.mappings[2].confirmed = True
        assert self.check(tmp_path, plan=plan).issues == []
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        plan.mappings[2].confidence = 0.5
        assert kinds(self.check(tmp_path, plan=plan)) == [("due", "ambiguous")]
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        plan.issues = [MappingIssue(field_name="back", kind="other", message="hm")]
        assert kinds(self.check(tmp_path, plan=plan)) == [("back", "other")]

    def test_a_broken_rule_is_asked_once(self, tmp_path):
        rows = self.ROWS.replace("2026-01-03\n", "2025-12-30\n")
        plan = self.check(tmp_path, rows, due="X", back="Y", billed=None)
        assert kinds(plan) == [(None, "order_conflict")]

    def test_can_be_turned_off(self, tmp_path):
        config = self.CONFIG.model_copy(update={"review_swaps": False})
        assert (
            self.check(tmp_path, config=config, due="X", back="Y", billed=None).issues
            == []
        )

    def test_a_person_answers(self, tmp_path):
        path = write_file(tmp_path, self.ROWS)
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        onboarding_config = OnboardingConfig(validation=self.CONFIG)
        result = onboard(
            self.FIELDS,
            path,
            mapping_step=fixed_plan_step(plan),
            onboarding_config=onboarding_config,
        )
        assert result.status == "needs_review"
        note = make_sender_note(result)
        assert [item.field.label for item in note.questions] == ["due", "back"]
        assert note.questions[0].problem == (
            "`X` and `Y` could hold due and back either way round, and nothing "
            "in the file tells which is which. Which of them holds due?"
        )
        saved = save_plan(result, tmp_path / "plan.json")
        for answer in ({"due": "Y", "back": "X"}, {"due": "X"}):
            again = confirm(
                self.FIELDS,
                saved,
                answer,
                accepted=["back"] if len(answer) == 1 else [],
                onboarding_config=onboarding_config,
            )
            assert again.status == "success"
            assert {i.kind for i in again.plan.settled} == {"ambiguous"}


class TestSwapsOfDatesReadInTwoWays:
    """
    Dates whose day and month could be the other way round in every row: the
    question of how they are written must not hide or answer the question of
    which column is which.
    """

    FIELDS = make_fields(
        order_id_spec(),
        *(
            date_spec(name, parser=DateParser(formats=("%m/%d/%Y",)))
            for name in ("out", "due", "back", "billed")
        ),
    )
    CONFIG = OnboardingConfig(validation=TestSwaps.CONFIG)
    # TestSwaps.ROWS, written month first, every day 12 or less.
    ROWS = (
        "ID\tOut\tX\tY\n"
        "1\t01/01/2026\t01/05/2026\t01/03/2026\n"
        "2\t01/02/2026\t01/02/2026\t01/09/2026\n"
    )
    MONTH_FIRST = {name: "MM/DD/YYYY" for name in ("out", "due", "back")}

    def start(self, tmp_path):
        path = write_file(tmp_path, self.ROWS)
        plan = plan_of(order_id="ID", out="Out", due="X", back="Y", billed=None)
        result = onboard(
            self.FIELDS,
            path,
            mapping_step=fixed_plan_step(plan),
            onboarding_config=self.CONFIG,
        )
        return result, save_plan(result, tmp_path / "plan.json")

    def confirm(self, saved, columns=None, accepted=(), readings=None):
        return confirm(
            self.FIELDS,
            saved,
            columns or {},
            accepted,
            readings=readings,
            onboarding_config=self.CONFIG,
        )

    def test_both_are_asked_at_once(self, tmp_path):
        result, _ = self.start(tmp_path)
        assert kinds(result.plan) == [
            (None, "unclear_values"),
            ("due", "ambiguous"),
            ("back", "ambiguous"),
        ]
        reading = result.plan.issues[0]
        # Read right is said with a reading: --accept would also say that
        # each column is the right one.
        assert "--accept" not in reading.suggestion
        assert (
            "if they are read right, answer --read out=MM/DD/YYYY "
            "--read due=MM/DD/YYYY --read back=MM/DD/YYYY."
        ) in reading.suggestion

    def test_a_reading_does_not_answer_which_column_is_which(self, tmp_path):
        _, saved = self.start(tmp_path)
        read = self.confirm(saved, accepted=["order_id"], readings=self.MONTH_FIRST)
        assert read.status == "needs_review"
        assert kinds(read.plan) == [("due", "ambiguous"), ("back", "ambiguous")]
        assert "unclear_values" in {i.kind for i in read.plan.settled}
        saved = save_plan(read, tmp_path / "read.plan.json")
        # Read the same way again, or only one of the two answered: still asked.
        again = self.confirm(saved, readings={"due": "MM/DD/YYYY", "back": ""})
        assert kinds(again.plan) == [("due", "ambiguous"), ("back", "ambiguous")]
        again = self.confirm(saved, readings={"due": "MM/DD/YYYY"})
        assert kinds(again.plan) == [("back", "ambiguous")]
        half = self.confirm(saved, accepted=["due"])
        assert kinds(half.plan) == [("back", "ambiguous")]
        # Answered: then it loads as the person said.
        answered = self.confirm(saved, {"due": "Y", "back": "X"})
        assert answered.status == "success", answered.plan.issues
        first = answered.typed_df.row(0, named=True)
        assert [str(first[name]) for name in ("out", "due", "back")] == [
            "2026-01-01",
            "2026-01-03",
            "2026-01-05",
        ]
        accepted = self.confirm(saved, accepted=["due", "back"])
        assert accepted.status == "success", accepted.plan.issues

    def test_a_reading_with_the_column_answers_both(self, tmp_path):
        _, saved = self.start(tmp_path)
        result = self.confirm(
            saved, {"due": "X", "back": "Y"}, ["order_id"], readings=self.MONTH_FIRST
        )
        assert result.status == "success", result.plan.issues

    def test_a_column_answered_before_stays_answered(self, tmp_path):
        _, saved = self.start(tmp_path)
        first = self.confirm(saved, {"due": "X", "back": "Y"})
        assert kinds(first.plan) == [(None, "unclear_values")]
        saved = save_plan(first, tmp_path / "first.plan.json")
        result = self.confirm(saved, accepted=["order_id"], readings=self.MONTH_FIRST)
        assert result.status == "success", result.plan.issues


class TestEmptyRequiredColumn:
    """A column that holds nothing is as bad as none."""

    def check(self, tmp_path, filled, n_rows=10, confirmed=False, **config):
        rows = [f"A{i}\t{i if i < filled else ''}" for i in range(n_rows)]
        table = write_table(tmp_path, "ID\tQty\n" + "\n".join(rows) + "\n")
        plan = plan_of(order_id="ID", quantity="Qty", note=None)
        for m in plan.mappings:
            m.confirmed = confirmed
        return validate(FIELDS, table, plan, ValidationConfig(**config))

    @pytest.mark.parametrize("confirmed", [False, True])
    def test_nothing_in_it(self, tmp_path, confirmed):
        plan = self.check(tmp_path, 0, confirmed=confirmed)
        assert kinds(plan) == [("quantity", "no_candidate")]
        assert "`Qty` is empty in every row" in plan.issues[0].message

    def test_hardly_anything_in_it(self, tmp_path):
        plan = self.check(tmp_path, 4)
        assert kinds(plan) == [("quantity", "bad_values")]
        assert "only 4 of 10 rows" in plan.issues[0].message

    def test_a_person_may_accept_gaps(self, tmp_path):
        plan = self.check(tmp_path, 4, confirmed=True)
        assert plan.is_resolved
        assert [issue.kind for issue in plan.settled] == ["bad_values"]

    def test_gaps_up_to_a_limit(self, tmp_path):
        assert self.check(tmp_path, 5).is_resolved
        assert self.check(tmp_path, 1, min_filled_rate=0.1).is_resolved

    def test_an_optional_field_may_be_empty(self, tmp_path):
        table = write_table(tmp_path, "ID\tQty\tMemo\nA1\t1\t\nA2\t2\t\n")
        plan = plan_of(order_id="ID", quantity="Qty", note="Memo")
        assert validate(FIELDS, table, plan).is_resolved


class TestLeftOut:
    """An optional field without a column, though one is there for it."""

    FIELDS = make_fields(order_id_spec(), quantity_spec(), note_spec())
    ROWS = "ID\tQty\tNote\tNotes\nA1\t1\tx\ty\nA2\t2\tx\tz\n"

    def check(self, tmp_path, rows=ROWS, confidence=0.95, rationale="r", **sources):
        plan = plan_of(**{"order_id": "ID", "quantity": "Qty", "note": None} | sources)
        plan.mappings[-1] = mapping("note", None, confidence, rationale)
        return validate(self.FIELDS, write_table(tmp_path, rows), plan)

    def test_an_exact_name(self, tmp_path):
        (issue,) = self.check(tmp_path).issues
        assert (issue.field_name, issue.kind) == ("note", "ambiguous")
        assert issue.candidates == ["Note"]
        assert "would stay empty, although `Note` has a name" in issue.message
        assert "the field is optional" in issue.suggestion

    def test_a_similar_name_only_when_the_agent_was_not_sure(self, tmp_path):
        rows = self.ROWS.replace("Note\t", "Extra\t")
        assert self.check(tmp_path, rows).is_resolved
        (issue,) = self.check(tmp_path, rows, 0.3, "").issues
        assert issue.candidates == ["Notes"]
        assert "(0.30): no reason given" in issue.message

    def test_nothing_is_missed(self, tmp_path):
        rows = self.ROWS.replace("Note\tNotes", "Extra\tMore")
        assert self.check(tmp_path, rows, 0.3).is_resolved
        rows = self.ROWS.replace("\tx\t", "\t\t")  # it is there, but empty
        assert self.check(tmp_path, rows).is_resolved

    def test_a_person_may_leave_it_empty(self, tmp_path):
        table = write_table(tmp_path, self.ROWS)
        plan = plan_of(order_id="ID", quantity="Qty", note=None)
        plan.mappings[-1].confirmed = True
        checked = validate(self.FIELDS, table, plan)
        assert checked.is_resolved
        assert [issue.kind for issue in checked.settled] == ["ambiguous"]


class TestLeftOutByValues:
    """
    An optional field without a column, though an unused column holds values
    that fit it under another name.
    """

    STATUS = note_spec(
        field_name="status",
        display_name="Status",
        parser=EnumParser(values=("COMPLETED", "CANCELLED", "RETURNED")),
    )
    CODE = note_spec(
        field_name="code", display_name="Code", parser=StrParser(regex=r"[A-Z]-\d+")
    )
    COUNT = note_spec(field_name="count", display_name="Count", parser=IntParser())
    ROWS = "ID\tQty\tProgress\nA1\t1\tCOMPLETED\nA2\t2\tCANCELLED\nA3\t3\t\n"

    def check(self, tmp_path, spec, rows=ROWS, confidence=0.95, issues=()):
        fields = make_fields(order_id_spec(), quantity_spec(), spec)
        plan = plan_of(order_id="ID", quantity="Qty")
        plan.mappings.append(mapping(spec.field_name, None, confidence))
        plan.issues = list(issues)
        return validate(fields, write_table(tmp_path, rows), plan)

    @pytest.mark.parametrize("confidence", [0.95, 0.5])
    def test_choices(self, tmp_path, confidence):
        (issue,) = self.check(tmp_path, self.STATUS, confidence=confidence).issues
        assert (issue.field_name, issue.kind) == ("status", "ambiguous")
        assert issue.candidates == ["Progress"]
        assert issue.message.startswith(
            "status would stay empty, although `Progress` has values that fit it and is not used."
        )
        assert issue.suggestion.startswith("Say whether `Progress` holds Status.")

    def test_a_pattern(self, tmp_path):
        rows = "ID\tQty\tRef\nA1\t1\tB-1\nA2\t2\tB-2\n"
        (issue,) = self.check(tmp_path, self.CODE, rows).issues
        assert issue.candidates == ["Ref"]

    def test_a_sure_agent_only_for_values_that_could_hardly_be_else(self, tmp_path):
        rows = "ID\tQty\tProgress\nA1\t1\tCOMPLETED\nA2\t2\tcompleted\n"
        assert self.check(tmp_path, self.STATUS, rows).is_resolved  # one value
        rows = self.ROWS.replace("\t\n", "\tlost\n")
        assert self.check(tmp_path, self.STATUS, rows).is_resolved  # one fails
        rows = "ID\tQty\tPacks\nA1\t1\t4\nA2\t2\t5\n"
        assert self.check(tmp_path, self.COUNT, rows).is_resolved  # plain numbers
        (issue,) = self.check(tmp_path, self.COUNT, rows, 0.5).issues
        assert issue.candidates == ["Packs"]

    def test_not_a_column_another_field_uses_or_asks_about(self, tmp_path):
        rows = "ID\tQty\tProgress\nCOMPLETED\t1\tx\nCANCELLED\t2\ty\n"
        assert self.check(tmp_path, self.STATUS, rows).is_resolved
        other = MappingIssue(
            field_name="quantity",
            kind="ambiguous",
            candidates=["Progress"],
            message="m",
        )
        plan = self.check(tmp_path, self.STATUS, issues=[other])
        assert kinds(plan) == [("quantity", "ambiguous")]

    @pytest.mark.parametrize("first", ["deposit_method", "payment_method"])
    def test_not_a_column_with_the_name_of_another_left_out_field(
        self, tmp_path, first
    ):
        # Asked about for the field it is named after, whichever comes first.
        methods = EnumParser(values=("CARD", "CASH"))
        specs = {
            name: note_spec(field_name=name, display_name=display, parser=methods)
            for name, display in [
                ("deposit_method", "Deposit Method"),
                ("payment_method", "Payment Method"),
            ]
        }
        second = next(name for name in specs if name != first)
        fields = make_fields(
            order_id_spec(), quantity_spec(), specs[first], specs[second]
        )
        plan = plan_of(order_id="ID", quantity="Qty")
        plan.mappings += [mapping(first, None, 0.95), mapping(second, None, 0.95)]
        rows = "ID\tQty\tPayment Method\nA1\t1\tCARD\nA2\t2\tCASH\n"
        checked = validate(fields, write_table(tmp_path, rows), plan)
        assert kinds(checked) == [("payment_method", "ambiguous")]
        # Once a person says the field it is named after has no column, it is
        # a question for the other field.
        for each in plan.mappings:
            each.confirmed = each.field_name == "payment_method"
        checked = validate(fields, write_table(tmp_path, rows), plan)
        assert kinds(checked) == [("deposit_method", "ambiguous")]

    def test_with_a_column_that_has_its_name(self, tmp_path):
        rows = "ID\tQty\tStatus\tProgress\nA1\t1\tCOMPLETED\tRETURNED\nA2\t2\tCOMPLETED\tCANCELLED\n"
        (issue,) = self.check(tmp_path, self.STATUS, rows).issues
        assert issue.candidates == ["Status", "Progress"]
        assert (
            "although `Status` has a name and values that fit it and `Progress` has values "
            "that fit it, and none of them is used." in issue.message
        )


class TestSuggestions:
    def test_a_misnamed_column_is_not_a_broken_one(self, tmp_path):
        rows = "ID\tQuantity\tPacks\nA1\tred\t1\nA2\tblue\t2\n"
        plan = plan_of(order_id="ID", quantity="Packs", note=None)
        (issue,) = validate(FIELDS, write_table(tmp_path, rows), plan).issues
        assert issue.suggestion.startswith("If `Packs` holds Quantity, confirm it")

    def test_an_agent_without_a_reason(self, tmp_path):
        table = write_table(tmp_path, "ID\tQty\nA1\t1\nA2\tx\n")
        plan = plan_of(order_id="ID", quantity="Qty", note=None)
        plan.issues = [
            MappingIssue(field_name="quantity", kind="bad_values", message=" "),
            MappingIssue(field_name="note", kind="other", message=""),
        ]
        values, other = validate(FIELDS, table, plan).issues
        assert "only 50% of its values parse" in values.message
        assert "as a whole number, such as 1200" in values.suggestion
        assert other.message == "the agent reported other without a reason"
