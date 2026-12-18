import datetime
import enum
import zoneinfo

import polars as pl
import pytest

from onboarding_arbiter.core.executor import (
    REASON_COLUMN,
    OnboardingResult,
    execute,
    needs_review_result,
    renamed_column_findings,
)
from onboarding_arbiter.core.field_spec import Policy
from onboarding_arbiter.core.mapping_plan import MappingIssue, MappingPlan
from onboarding_arbiter.core.parsers import DatetimeParser
from onboarding_arbiter.core.read_table import RawTable
from onboarding_arbiter.core.report import render_report
from tests.fixtures import (
    make_fields as _make_fields,
)
from tests.fixtures import note_spec, order_id_spec, plan_of, quantity_spec, write_table


def make_fields(**qty_overrides) -> type[enum.Enum]:
    """
    order_id keeps the first of repeated values; quantity must not be empty
    unless overridden.
    """
    return _make_fields(
        order_id_spec(on_duplicate=Policy.KEEP_FIRST),
        quantity_spec(**{"is_nullable": False, **qty_overrides}),
        note_spec(),
    )


def make_plan(note: str | None = "Memo") -> MappingPlan:
    return plan_of(order_id="ID", quantity="Qty", note=note)


CLEAN = "ID\tQty\tMemo\nA1\t1,200\thi\nA2\t3\t\n"
DIRTY = "ID\tQty\tMemo\nA1\t1\tx\nA2\tbad\ty\nA3\t\tz\nA1\t4\tw\nA4\t5\tv\n"


class TestExecute:
    def test_success_and_three_tables(self, tmp_path):
        result = execute(make_fields(), write_table(tmp_path, CLEAN), make_plan())
        assert isinstance(result, OnboardingResult)
        assert result.status == "success"
        assert result.findings == []
        assert result.quarantine_df.height == 0
        assert result.mapped_df.to_dicts() == [
            {"_row_no": 1, "order_id": "A1", "quantity": "1,200", "note": "hi"},
            {"_row_no": 2, "order_id": "A2", "quantity": "3", "note": ""},
        ]
        assert result.normalized_df["quantity"].to_list() == ["1200", "3"]
        assert result.normalized_df["note"].to_list() == ["hi", None]
        assert result.typed_df["quantity"].to_list() == [1200, 3]
        assert result.typed_df.schema["quantity"] == pl.Int64

    def test_whole_numbers_with_a_zero_fraction(self, tmp_path):
        """As pandas writes a whole number column with an empty cell."""
        text = 'ID,Qty\nA1,2.0\nA2,12.5\nA3,"1,200.00"\n'
        table = write_table(tmp_path, text, "a.csv")
        result = execute(make_fields(), table, make_plan(note=None))
        assert result.typed_df["quantity"].to_list() == [2, 1200]
        assert result.quarantine_df["ID"].to_list() == ["A2"]
        assert result.findings[0].kind == "parse_failure"
        assert result.findings[0].examples == ["12.5"]

    def test_unmapped_optional_field(self, tmp_path):
        result = execute(
            make_fields(), write_table(tmp_path, CLEAN), make_plan(note=None)
        )
        assert result.status == "success"
        for df in (result.mapped_df, result.normalized_df, result.typed_df):
            assert df["note"].to_list() == [None, None]

    def test_default_policies(self, tmp_path):
        result = execute(make_fields(), write_table(tmp_path, DIRTY), make_plan())
        assert result.status == "partial"
        assert result.typed_df["_row_no"].to_list() == [1, 5]
        assert result.quarantine_df[REASON_COLUMN].to_list() == [
            "quantity: parse_failure",
            "quantity: null_value",
            "order_id: duplicate_value",
        ]
        assert result.quarantine_df["ID"].to_list() == ["A2", "A3", "A1"]
        kinds = [(f.severity, f.kind, f.field_name, f.row_nos) for f in result.findings]
        assert kinds == [
            ("warning", "parse_failure", "quantity", [2]),
            ("warning", "null_value", "quantity", [3]),
            ("warning", "duplicate_value", "order_id", [4]),
        ]
        assert result.findings[0].examples == ["bad"]
        assert result.findings[0].source_column == "Qty"
        assert result.findings[2].action_taken == "rows quarantined"
        assert all(f.rows_quarantined for f in result.findings)
        assert result.source_path.endswith("a.tsv")

    def test_error_fails_the_run(self, tmp_path):
        result = execute(
            make_fields(on_null=Policy.ERROR), write_table(tmp_path, DIRTY), make_plan()
        )
        assert result.status == "failed"
        assert result.typed_df is None
        assert result.quarantine_df is None
        assert [f.severity for f in result.findings].count("error") == 1

    def test_set_null_and_warn(self, tmp_path):
        fields = make_fields(is_nullable=True, on_parse_error=Policy.SET_NULL)
        result = execute(
            fields,
            write_table(tmp_path, "ID\tQty\nA1\tbad\nA2\t2\n"),
            make_plan(note=None),
        )
        assert result.status == "success"  # set_null findings are info
        assert result.mapped_df["quantity"].to_list() == ["bad", "2"]
        assert result.typed_df["quantity"].to_list() == [None, 2]
        assert result.findings[0].severity == "info"
        fields = make_fields(is_nullable=True, on_parse_error=Policy.WARN)
        result = execute(
            fields,
            write_table(tmp_path, "ID\tQty\nA1\tbad\nA2\t2\n"),
            make_plan(note=None),
        )
        assert result.status == "partial"
        assert result.typed_df["quantity"].to_list() == [None, 2]
        assert result.findings[0].action_taken.startswith("kept")
        assert result.findings[0].rows_quarantined is False

    def test_warn_on_null(self, tmp_path):
        result = execute(
            make_fields(on_null=Policy.WARN),
            write_table(tmp_path, "ID\tQty\nA1\t\n"),
            make_plan(note=None),
        )
        assert result.status == "partial"
        assert result.typed_df["quantity"].to_list() == [None]
        assert result.findings[0].action_taken == "kept"

    def test_duplicate_policies(self, tmp_path):
        text = "ID\tQty\nA1\t1\nA1\t2\nA1\t3\nB\t4\n"
        result = execute(
            make_fields(), write_table(tmp_path, text), make_plan(note=None)
        )
        assert result.typed_df["_row_no"].to_list() == [1, 4]  # keep_first on order_id
        assert result.findings[0].row_nos == [2, 3]
        result = execute(
            make_fields(is_distinct=True, on_duplicate=Policy.DROP_ROW),
            write_table(tmp_path, "ID\tQty\nA1\t1\nA2\t1\nA3\t2\n"),
            make_plan(note=None),
        )
        assert result.typed_df["_row_no"].to_list() == [3]
        result = execute(
            make_fields(is_distinct=True, on_duplicate=Policy.WARN),
            write_table(tmp_path, "ID\tQty\nA1\t1\nA2\t1\n"),
            make_plan(note=None),
        )
        assert result.typed_df["_row_no"].to_list() == [1, 2]
        assert result.findings[0].kind == "duplicate_value"

    def test_examples_capped_and_distinct(self, tmp_path):
        rows = "".join(f"A{i}\tx{i % 7}\n" for i in range(20))
        result = execute(
            make_fields(),
            write_table(tmp_path, "ID\tQty\n" + rows),
            make_plan(note=None),
        )
        finding = result.findings[0]
        assert finding.affected_count == 20
        assert len(finding.row_nos) == 20
        assert finding.examples == ["x0", "x1", "x2", "x3", "x4"]

    def test_none_cells_from_excel(self):
        df = pl.DataFrame({"_row_no": [1, 2], "ID": ["A1", "A2"], "Qty": [None, "2"]})
        table = RawTable(source_path="a.xlsx", df=df, columns=["ID", "Qty"])
        result = execute(make_fields(), table, make_plan(note=None))
        assert result.findings[0].kind == "null_value"
        assert result.findings[0].examples == []

    def test_datetime_with_timezone(self, tmp_path):
        fields = make_fields(
            parser=DatetimeParser(formats=("%Y-%m-%d %H:%M",), timezone="Asia/Tokyo")
        )
        result = execute(
            fields,
            write_table(tmp_path, "ID\tQty\nA1\t2026-10-05 09:30\n"),
            make_plan(note=None),
        )
        zone = zoneinfo.ZoneInfo("Asia/Tokyo")
        assert result.typed_df["quantity"].to_list() == [
            datetime.datetime(2026, 10, 5, 9, 30, tzinfo=zone)
        ]
        assert result.normalized_df["quantity"].to_list() == [
            "2026-10-05T09:30:00+09:00"
        ]

    def test_unresolved_plan_rejected(self, tmp_path):
        plan = MappingPlan(
            issues=[
                MappingIssue(field_name="quantity", kind="no_candidate", message="none")
            ]
        )
        with pytest.raises(ValueError):
            execute(make_fields(), write_table(tmp_path, CLEAN), plan)


def test_renamed_column_findings(tmp_path):
    table = write_table(tmp_path, "ID\tQty\tQty\nA1\t1\t2\n")
    findings = renamed_column_findings(table)
    assert [(f.severity, f.kind, f.source_column) for f in findings] == [
        ("info", "duplicate_column_name", "Qty__2")
    ]
    result = execute(make_fields(), table, make_plan(note=None))
    assert result.status == "success"
    assert result.findings == findings


def test_needs_review_result(tmp_path):
    table = write_table(tmp_path, "ID\tID\n1\t2\n")
    plan = MappingPlan(
        issues=[
            MappingIssue(field_name="quantity", kind="no_candidate", message="none")
        ]
    )
    result = needs_review_result(table, plan)
    assert result.status == "needs_review"
    assert result.source_path == table.source_path
    assert result.typed_df is None
    assert len(result.findings) == 1


class TestNothingLoaded:
    """A result without a row is no success, not even in part."""

    def test_every_row_set_aside(self, tmp_path):
        table = write_table(tmp_path, "ID\tQty\tMemo\nA1\tbad\tx\nA2\t\ty\n")
        result = execute(make_fields(), table, make_plan())
        assert result.status == "failed"
        assert result.typed_df is None
        assert result.quarantine_df.height == 2
        assert [f.message for f in result.findings if f.severity == "error"] == [
            "not one row could be loaded"
        ]
        report = render_report(result)
        assert "## Why it failed" in report and "## What was set aside" in report

    def test_only_a_header(self, tmp_path):
        table = write_table(tmp_path, "ID\tQty\tMemo\n")
        result = execute(make_fields(), table, make_plan())
        assert result.status == "failed"
        assert "no rows below its header" in result.findings[0].message
