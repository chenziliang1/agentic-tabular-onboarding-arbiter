"""
What checks, findings and the rows sent back say about the values: they are
judged as they are loaded, and rows sent back load as they did.
"""

import datetime
import re
import zipfile

import polars as pl
import pytest
import xlsxwriter

from onboarding_arbiter.api import (
    DateParser,
    DatetimeParser,
    FieldSpec,
    FloatParser,
    IntParser,
    MappingIssue,
    Policy,
    StrParser,
    confirm,
    fixed_plan_step,
    onboard,
    save_plan,
)
from onboarding_arbiter.core.candidates import build_mapping_context
from onboarding_arbiter.core.plan_validation import validate_plan
from onboarding_arbiter.core.read_table import read_table
from onboarding_arbiter.core.report import make_report_paths, write_report
from tests.fixtures import make_fields, order_id_spec, plan_of, write_file


def spec(name: str, parser, **more) -> FieldSpec:
    more.setdefault("required", False)
    return FieldSpec(
        field_name=name,
        display_name=name.replace("_", " ").title(),
        description="x",
        parser=parser,
        **more,
    )


def rejected_rows(result, tmp_path):
    paths = make_report_paths(result, slug="t", output_dir=tmp_path / "out")
    write_report(result, paths)
    return paths.rejected


class TestTypedValuesSentBack:
    """Typed values go back as text that the field reads as they were read."""

    def test_numbers_under_a_decimal_comma(self, tmp_path):
        weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
        fields = make_fields(order_id_spec(), spec("weight", weight))
        df = pl.DataFrame({"ID": ["A", None, "C"], "Weight": [2.5, 1.234, 7.0]})
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
        result = onboard(fields, df, name="orders", mapping_step=step)
        assert result.typed_df["weight"].to_list() == [2.5, 7.0]
        assert result.how_to_write["weight"].startswith("a number, such as 1234,50")
        back = read_table(rejected_rows(result, tmp_path))
        # 1,234 would be read as 1234 with a decimal point: 1,2340 cannot be.
        assert back.df["Weight"].to_list() == ["1,2340"]

    def test_dates_in_the_fields_own_format(self, tmp_path):
        ship = spec("ship_date", DateParser(formats=("%Y-%d-%m",)))
        fields = make_fields(order_id_spec(), ship)
        days = [datetime.date(2026, 10, 5), datetime.date(2026, 10, 6)]
        df = pl.DataFrame({"ID": ["A", None], "Ship": days})
        step = fixed_plan_step(plan_of(order_id="ID", ship_date="Ship"))
        result = onboard(fields, df, name="orders", mapping_step=step)
        back = read_table(rejected_rows(result, tmp_path))
        assert back.df["Ship"].to_list() == ["2026-06-10"]
        fixed = back.df.select("ID", "Ship").with_columns(pl.lit("B").alias("ID"))
        again = onboard(fields, fixed, name="fixed", mapping_step=step)
        assert again.typed_df["ship_date"].to_list() == [days[1]]


def percent_book(path, rows):
    book = xlsxwriter.Workbook(str(path))
    sheet, percent = book.add_worksheet(), book.add_format({"num_format": "0%"})
    sheet.write_row(0, 0, ["ID", "Boxes", "Discount (%)"])
    for row, (key, boxes, discount) in enumerate(rows, start=1):
        sheet.write_string(row, 0, key)
        sheet.write_string(row, 1, boxes)
        if isinstance(discount, str):
            sheet.write_string(row, 2, discount)
        else:
            sheet.write_number(row, 2, discount, percent)
    book.close()
    return path


PERCENT_FIELDS = make_fields(
    order_id_spec(),
    spec("boxes", IntParser(), required=True),
    spec("discount", FloatParser(allow_percent=True)),
)
PERCENT_PLAN = plan_of(order_id="ID", boxes="Boxes", discount="Discount (%)")


class TestExcelCells:
    def test_number_cells_among_text_go_back_as_number_cells(self, tmp_path):
        """
        Under a % in the header, a cell of 10% holds 0.1 and the text 0.1 means
        0.1%: sent back as text, the cell would load a hundred times smaller.
        """
        rows = [("X1", "many", "15"), ("X2", "many", 0.1)]
        rows += [(f"B{i}", "1", 0.2) for i in range(9)]
        path = percent_book(tmp_path / "mix.xlsx", rows)
        among_text = read_table(path).number_cells_among_text
        assert among_text == {"Discount (%)": list(range(2, 12))}
        step = fixed_plan_step(PERCENT_PLAN)
        first = onboard(PERCENT_FIELDS, path, mapping_step=step)
        plan_path = save_plan(first, tmp_path / "mix.plan.json")
        result = confirm(PERCENT_FIELDS, plan_path, {}, accepted=["discount"])
        assert result.status == "partial"
        rejected = rejected_rows(result, tmp_path)
        with zipfile.ZipFile(rejected) as book:
            xml = book.read("xl/worksheets/sheet1.xml").decode()
        assert re.search(r'<c r="D3"( s="\d+")?><v>0.1</v>', xml)  # no t="s": a number
        back = read_table(rejected)
        assert back.number_cells_among_text == {"Discount (%)": [2]}
        # Loaded again, the column is still asked about, not read as 0.001.
        again = onboard(
            PERCENT_FIELDS, rejected, mapping_step=fixed_plan_step(PERCENT_PLAN)
        )
        messages = [issue.message for issue in again.plan.issues]
        assert any("(cells of Excel and text)" in m for m in messages)

    def test_placeholders_in_a_column_of_percent_cells(self, tmp_path):
        rows = [("X1", "1", 0.1), ("X2", "1", "-"), ("X3", "1", 0.25)]
        path = percent_book(tmp_path / "dash.xlsx", rows)
        assert read_table(path).number_columns == ["Discount (%)"]
        step = fixed_plan_step(PERCENT_PLAN)
        result = onboard(PERCENT_FIELDS, path, mapping_step=step)
        assert result.status == "success"
        assert result.typed_df["discount"].to_list() == [0.1, None, 0.25]


class TestChecksCountLoadedRows:
    def test_repeats_set_aside_for_an_earlier_field(self, tmp_path):
        email = spec(
            "email",
            StrParser(),
            required=True,
            is_nullable=False,
            is_distinct=True,
            on_duplicate=Policy.KEEP_FIRST,
        )
        fields = make_fields(email, order_id_spec())
        text = "Email,ID\na@x,M1\nb@x,M2\na@x,M2\nc@x,M3\n"
        path = write_file(tmp_path, text, "a.csv")
        step = fixed_plan_step(plan_of(email="Email", order_id="ID"))
        result = onboard(fields, path, mapping_step=step)
        assert result.status == "partial"
        assert result.typed_df["order_id"].to_list() == ["M1", "M2", "M3"]

    def test_unreadable_values_loaded_empty_count_as_missing(self, tmp_path):
        visits = spec(
            "visits", IntParser(), required=True, on_parse_error=Policy.SET_NULL
        )
        fields = make_fields(order_id_spec(), visits)
        values = ["3"] * 9 + [""] * 9 + ["many", "lots"]
        text = "ID,Visits\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
        path = write_file(tmp_path, text, "a.csv")
        step = fixed_plan_step(plan_of(order_id="ID", visits="Visits"))
        result = onboard(fields, path, mapping_step=step)
        [issue] = result.plan.issues
        assert issue.kind == "bad_values"
        assert "only 9 of 20 rows; 2 more cannot be read" in issue.message
        # Written in full, but not so that the field can read them.
        values = ["3"] * 9 + ["many"] * 11
        text = "ID,Visits\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
        path = write_file(tmp_path, text, "b.csv")
        [issue] = onboard(fields, path, mapping_step=step).plan.issues
        assert "11 of them cannot be read" in issue.message
        assert issue.suggestion.startswith("Write every Visits value as")

    def test_other_currencies_only_where_there_is_an_amount(self, tmp_path):
        amount = spec("amount", FloatParser(currency_symbols=("$", "USD")))
        fields = make_fields(order_id_spec(), amount)
        rows = [(f"A{i}", "12.50", "USD") for i in range(8)]
        rows += [("A8", "", "EUR"), ("A9", "", "EUR")]
        text = "ID,Amount,Currency\n" + "".join(",".join(r) + "\n" for r in rows)
        path = write_file(tmp_path, text, "a.csv")
        step = fixed_plan_step(plan_of(order_id="ID", amount="Amount"))
        assert onboard(fields, path, mapping_step=step).status == "success"
        with_amount = text.replace("A8,,EUR", "A8,3.00,EUR")
        path = write_file(tmp_path, with_amount, "b.csv")
        [issue] = onboard(fields, path, mapping_step=step).plan.issues
        assert "says EUR in 1 of 10 rows" in issue.message

    def test_the_header_unit_names_loaded_rows_only(self, tmp_path):
        weight = FloatParser(units={"kg": 1, "t": 1000})
        fields = make_fields(order_id_spec(), spec("weight", weight))
        path = write_file(tmp_path, "ID,Weight (t)\nA,1\n,2\nC,3\n", "a.csv")
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight (t)"))
        result = onboard(fields, path, mapping_step=step)
        [finding] = [f for f in result.findings if "header" in f.message]
        assert finding.row_nos == [1, 3]
        assert finding.affected_count == 2


def test_a_column_named_like_the_reason_column_is_kept(tmp_path):
    fields = make_fields(order_id_spec())
    path = write_file(tmp_path, "ID,_reason\nA,ok\n,damaged box\n", "a.csv")
    result = onboard(fields, path, mapping_step=fixed_plan_step(plan_of(order_id="ID")))
    back = read_table(rejected_rows(result, tmp_path))
    # Read again, the column keeps its header, under another name inside.
    assert back.renamed_columns == {"_reason__2": "_reason"}
    assert back.df["_reason__2"].to_list() == ["damaged box"]


def test_an_agents_doubt_stays_settled_when_its_column_is_chosen(tmp_path):
    """Code cannot measure it, so it stays with the answer, in the report."""
    fields = make_fields(order_id_spec(), spec("note", StrParser()))
    path = write_file(tmp_path, "ID,Memo\nA,x1\nB,x2\n", "a.csv")
    plan = plan_of(order_id="ID", note="Memo")
    plan.mappings[1].confirmed = True
    doubt = MappingIssue(
        field_name="note",
        kind="bad_values",
        candidates=["Memo"],
        message="Memo holds machine output, not notes",
        confidence=0.6,
    )
    plan.settled = [doubt]
    table = read_table(path)
    context = build_mapping_context(fields, table)
    validated = validate_plan(fields, table, plan, context)
    assert [i.message for i in validated.settled] == [doubt.message]


class TestRoundTrips:
    def test_numbers_under_a_percent_header_get_their_sign(self, tmp_path):
        """Alone in the rejected file, 0.5 would raise the question whether they are shares."""
        fields = make_fields(
            order_id_spec(), spec("off", FloatParser(allow_percent=True))
        )
        text = "ID,Off (%)\n" + "".join(f"A{i},12.5\n" for i in range(9))
        text += ",0.5\n"
        path = write_file(tmp_path, text, "a.csv")
        step = fixed_plan_step(plan_of(order_id="ID", off="Off (%)"))
        result = onboard(fields, path, mapping_step=step)
        back = read_table(rejected_rows(result, tmp_path))
        assert back.df["Off (%)"].to_list() == ["0.5%"]
        fixed = back.df.select("ID", "Off (%)").with_columns(pl.lit("B").alias("ID"))
        again = onboard(fields, fixed, name="fixed", mapping_step=step)
        assert again.status == "success"
        assert again.typed_df["off"].to_list() == [0.005]

    def test_excel_percentages_in_a_csv_file(self, tmp_path, monkeypatch):
        from onboarding_arbiter.core import report

        monkeypatch.setattr(report, "EXCEL_MAX_ROWS", 1)
        rows = [("X1", "many", "15"), ("X2", "many", 0.1)]
        rows += [(f"B{i}", "1", 0.2) for i in range(9)]
        path = percent_book(tmp_path / "mix.xlsx", rows)
        step = fixed_plan_step(PERCENT_PLAN)
        first = onboard(PERCENT_FIELDS, path, mapping_step=step)
        plan_path = save_plan(first, tmp_path / "mix.plan.json")
        result = confirm(PERCENT_FIELDS, plan_path, {}, accepted=["discount"])
        assert result.typed_df is not None
        csv_path = report.rejected_csv_path(rejected_rows(result, tmp_path))
        back = read_table(csv_path)
        # As read: the text 15 as it stood, the cell of 10% as 0.1.
        assert back.df["Discount (%)"].to_list() == ["1500%", "10%"]
        fixed = back.df.select("ID", "Boxes", "Discount (%)").with_columns(
            pl.lit("1").alias("Boxes")
        )
        again = onboard(PERCENT_FIELDS, fixed, name="fixed", mapping_step=step)
        assert again.typed_df["discount"].to_list() == [15.0, 0.1]

    def test_a_persons_reading_of_typed_numbers(self, tmp_path):
        weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
        fields = make_fields(order_id_spec(), spec("weight", weight))
        df = pl.DataFrame({"ID": ["A", None], "Weight": [2.5, 1.234]})
        plan = plan_of(order_id="ID", weight="Weight")
        plan.mappings[1].reading = {"decimal_comma": False}
        result = onboard(fields, df, name="o", mapping_step=fixed_plan_step(plan))
        back = read_table(rejected_rows(result, tmp_path))
        assert back.df["Weight"].to_list() == [
            "1.2340"
        ]  # as the person reads it, which the declared reading cannot

    def test_an_hour_that_comes_twice_stays_as_it_was(self, tmp_path):
        """Written in the field's format, 01:30 would load an hour off: it stays ISO, and fails visibly."""
        moment = DatetimeParser(
            formats=("%Y-%d-%m %H:%M:%S",), timezone="America/New_York"
        )
        fields = make_fields(order_id_spec(), spec("at", moment))
        utc = datetime.UTC
        times = [datetime.datetime(2026, 10, 5, 12, tzinfo=utc)] * 9
        times.append(datetime.datetime(2026, 11, 1, 6, 30, tzinfo=utc))
        ids = [f"A{i}" for i in range(9)] + [None]
        df = pl.DataFrame({"ID": ids, "At": times})
        step = fixed_plan_step(plan_of(order_id="ID", at="At"))
        result = onboard(fields, df, name="o", mapping_step=step)
        back = read_table(rejected_rows(result, tmp_path))
        assert back.df["At"].to_list() == ["2026-11-01 06:30:00+00:00"]

    def test_conversions_of_loaded_rows_only(self, tmp_path):
        weight = FloatParser(units={"kg": 1, "lb": 0.45359237})
        fields = make_fields(order_id_spec(), spec("weight", weight))
        text = "ID,Weight\nA,2\nB,3\n,6 lb\n"
        path = write_file(tmp_path, text, "a.csv")
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
        result = onboard(fields, path, mapping_step=step)
        reading = result.value_readings["weight"]
        assert (reading.parsed, reading.converted) == (2, 0)


def test_duplicates_as_a_failing_run_counts_them(tmp_path):
    """execute() counts repeats on rows left also when another field fails the run."""
    qty = spec("quantity", IntParser(), on_parse_error=Policy.ERROR)
    note = spec(
        "note", StrParser(), required=True, is_nullable=False, on_null=Policy.DROP_ROW
    )
    fields = make_fields(order_id_spec(), qty, note)
    text = "ID,Qty,Note\nM1,1,a\nM1,2,\nM2,x,b\n"
    path = write_file(tmp_path, text, "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", quantity="Qty", note="Note"))
    issues = onboard(fields, path, mapping_step=step).plan.issues
    assert "duplicate_identifier" not in [issue.kind for issue in issues]


def test_other_currencies_counted_over_all_amounts(tmp_path):
    usd = FloatParser(currency_symbols=("$", "USD"))
    fields = make_fields(order_id_spec(), spec("rent", usd), spec("fee", usd))
    rows = []
    for i in range(20):
        rent, fee = ("10", "") if i < 10 else ("", "5")
        rows.append(f"A{i},{rent},{fee},{'EUR' if i in (3, 13) else 'USD'}\n")
    path = write_file(tmp_path, "ID,Rent,Fee,Currency\n" + "".join(rows), "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", rent="Rent", fee="Fee"))
    [issue] = onboard(fields, path, mapping_step=step).plan.issues
    assert "says EUR in 2 of 20 rows" in issue.message


def test_a_format_with_letters_is_answered_as_it_is():
    from onboarding_arbiter.core.reading import format_as_reading

    assert format_as_reading("%d/%m/%Y %H:%M") == "DD/MM/YYYY hh:mm"
    assert format_as_reading("%d/%m/%Y %Hh%M") == "%d/%m/%Y %Hh%M"
    assert format_as_reading("%d.%m.%Y %H:%M Uhr") == "%d.%m.%Y %H:%M Uhr"


class TestNumbersOnlyOneReadingReads:
    """Where a decimal comma is in question, rows sent back cannot be read as other numbers."""

    def test_three_digits_behind_the_mark(self, tmp_path):
        written, other_reading = "1,234", {"decimal_comma": False}
        weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
        fields = make_fields(order_id_spec(), spec("weight", weight))
        text = f"ID;Weight\nA;2,5\n;{written}\n"
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
        result = onboard(fields, write_file(tmp_path, text, "a.csv"), mapping_step=step)
        [back] = read_table(rejected_rows(result, tmp_path)).df["Weight"].to_list()
        assert back == written + "0"
        fixed = pl.DataFrame({"ID": ["B"], "Weight": [back]})
        again = onboard(fields, fixed, name="fixed", mapping_step=step)
        assert again.typed_df["weight"].to_list() == [1.234]
        plan = plan_of(order_id="ID", weight="Weight")
        plan.mappings[1].reading = other_reading
        other = onboard(fields, fixed, name="other", mapping_step=fixed_plan_step(plan))
        assert other.typed_df is None or other.typed_df["weight"].to_list() != [1234.0]

    def test_a_thousand_loses_its_mark(self, tmp_path):
        weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
        fields = make_fields(order_id_spec(), spec("weight", weight))
        text = "ID;Weight\nA;2,5\n;1.234\n"
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
        result = onboard(fields, write_file(tmp_path, text, "a.csv"), mapping_step=step)
        back = read_table(rejected_rows(result, tmp_path)).df["Weight"].to_list()
        assert back == ["1234"]

    def test_excel_cells_for_a_decimal_comma_in_a_csv_file(self, tmp_path, monkeypatch):
        import xlsxwriter

        from onboarding_arbiter.core import report

        monkeypatch.setattr(report, "EXCEL_MAX_ROWS", 1)
        weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
        fields = make_fields(order_id_spec(), spec("weight", weight))
        path = tmp_path / "a.xlsx"
        book = xlsxwriter.Workbook(str(path))
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Weight"])
        rows = [("A", 2.5), ("B", 4), ("C", 5), ("", 1.234), ("", 3)]
        for row, (key, number) in enumerate(rows, 1):
            sheet.write_string(row, 0, key)
            sheet.write_number(row, 1, number)
        book.close()
        step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
        result = onboard(fields, path, mapping_step=step)
        csv_path = report.rejected_csv_path(rejected_rows(result, tmp_path))
        back = read_table(csv_path).df["Weight"].to_list()
        assert back == ["1,2340", "3"]
        fixed = pl.DataFrame({"ID": ["B", "C"], "Weight": back})
        again = onboard(fields, fixed, name="fixed", mapping_step=step)
        assert again.typed_df["weight"].to_list() == [1.234, 3.0]


def test_only_amounts_in_rows_of_another_currency_are_named(tmp_path):
    usd = FloatParser(currency_symbols=("$", "USD"))
    fields = make_fields(order_id_spec(), spec("rent", usd), spec("fee", usd))
    rows = []
    for i in range(20):
        rent, fee = ("10", "") if i < 10 else ("", "5")
        rows.append(f"A{i},{rent},{fee},{'EUR' if i == 3 else 'USD'}\n")
    path = write_file(tmp_path, "ID,Rent,Fee,Currency\n" + "".join(rows), "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", rent="Rent", fee="Fee"))
    [issue] = onboard(fields, path, mapping_step=step).plan.issues
    assert issue.candidates == ["Currency", "Rent"]


def test_day_and_month_of_formats_given_as_they_are():
    from onboarding_arbiter.core.plan_validation import _comes_first

    assert _comes_first("%d/%m/%Y %Hh%M")
    assert not _comes_first("%m/%d/%Y %Hh%M")
    assert _comes_first("%d-%b-%Y %Hh%M")
    assert _comes_first("DD/MM/YYYY")


def test_unreadable_and_empty_both_told(tmp_path):
    visits = spec("visits", IntParser(), required=True, on_parse_error=Policy.SET_NULL)
    fields = make_fields(order_id_spec(), visits)
    values = ["3"] * 9 + ["many"] * 7 + [""] * 4
    text = "ID,Visits\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
    path = write_file(tmp_path, text, "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", visits="Visits"))
    [issue] = onboard(fields, path, mapping_step=step).plan.issues
    assert "7 of the 16 written cannot be, and 4 rows are empty" in issue.sender_text
    assert issue.suggestion.endswith("and fill in the 4 empty rows.")


def test_a_run_that_loaded_everything_still_tells_of_values_left_empty(tmp_path):
    visits = spec("visits", IntParser(), on_parse_error=Policy.SET_NULL)
    fields = make_fields(order_id_spec(), visits)
    text = "ID,Visits\n" + "".join(f"A{i},{i}\n" for i in range(9)) + "B,many\n"
    path = write_file(tmp_path, text, "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", visits="Visits"))
    result = onboard(fields, path, mapping_step=step)
    assert result.status == "success"
    paths = make_report_paths(result, slug="t", output_dir=tmp_path / "out")
    write_report(result, paths)
    note = paths.sender_note.read_text()
    assert "We loaded 10 of 10 rows" in note
    assert "`many`" in note


def test_a_rejected_file_tells_of_values_a_person_kept(tmp_path):
    from onboarding_arbiter.api import confirm, save_plan

    visits = spec("visits", IntParser(), required=True, on_parse_error=Policy.DROP_ROW)
    note = spec("note", StrParser(), required=True)
    fields = make_fields(order_id_spec(), visits, note)
    values = ["3"] * 6 + ["many"] * 4
    text = "ID,Visits\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
    path = write_file(tmp_path, text, "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", visits="Visits", note=None))
    first = onboard(fields, path, mapping_step=step)
    saved = save_plan(first, tmp_path / "a.plan.json")
    result = confirm(fields, saved, {"visits": "Visits", "note": None})
    assert result.status == "rejected"
    paths = make_report_paths(result, slug="t", output_dir=tmp_path / "out")
    write_report(result, paths)
    told = paths.sender_note.read_text()
    assert "### Visits, column `Visits`" in told


def test_a_symbol_ending_in_a_point_is_not_part_of_the_number():
    from onboarding_arbiter.core.notation import _one_reading

    assert _one_reading("kr.1,234") == ["kr.1,2340", "kr.1234"]
    assert _one_reading("1,234 kr.") == ["1,2340 kr.", "1234 kr."]
    assert _one_reading("1.234,5") == []


def test_a_column_that_takes_no_comma_is_said_and_not_offered(tmp_path):
    net = FloatParser(allow_thousands_sep=True)
    fields = make_fields(order_id_spec(), spec("net", net), spec("fee", net))
    path = tmp_path / "a.xlsx"
    book = xlsxwriter.Workbook(str(path))
    sheet = book.add_worksheet()
    sheet.write_row(0, 0, ["ID", "Net", "Fee"])
    rows = [("A", "1.101", "1.500"), ("B", "2.250", "3.250"), ("C", "3.125", 4.125)]
    for row, (key, one, other) in enumerate(rows, 1):
        sheet.write_string(row, 0, key)
        sheet.write_string(row, 1, one)
        sheet.write(row, 2, other)
    book.close()
    step = fixed_plan_step(plan_of(order_id="ID", net="Net", fee="Fee"))
    [issue] = onboard(fields, path, mapping_step=step).plan.issues
    assert "--read net=1.234,56" in issue.suggestion
    assert "--read fee=1.234,56" not in issue.suggestion
    # Read right is said with the reading they have, not with --accept.
    assert (
        "read right, answer --read net=1,234.56 --read fee=1,234.56."
        in issue.suggestion
    )
    assert "`Fee` cannot be read with a decimal comma" in issue.suggestion


def test_a_csv_file_of_excel_cells_is_described_as_it_is_written(tmp_path, monkeypatch):
    from onboarding_arbiter.core import report

    monkeypatch.setattr(report, "EXCEL_MAX_ROWS", 1)
    weight = FloatParser(decimal_comma=True, allow_thousands_sep=True)
    fields = make_fields(order_id_spec(), spec("weight", weight))
    path = tmp_path / "a.xlsx"
    book = xlsxwriter.Workbook(str(path))
    sheet = book.add_worksheet()
    sheet.write_row(0, 0, ["ID", "Weight"])
    for row, (key, number) in enumerate([("A", 2.5), ("B", 4), ("", 1.5), ("", 3)], 1):
        sheet.write_string(row, 0, key)
        sheet.write_number(row, 1, number)
    book.close()
    step = fixed_plan_step(plan_of(order_id="ID", weight="Weight"))
    result = onboard(fields, path, mapping_step=step)
    assert result.how_to_write["weight"] == "a number, such as 1234.50"
    paths = make_report_paths(result, slug="t", output_dir=tmp_path / "out")
    write_report(result, paths)
    assert result.how_to_write_in_csv == {"weight": "a number, such as 1234,50"}
    assert "held numbers" not in paths.sender_note.read_text()


def test_a_point_between_thousands_is_no_fraction_for_a_whole_number(tmp_path):
    """1.200 may be twelve hundred: the column stays a candidate, if a partial one."""
    from onboarding_arbiter.core.candidates import RankingConfig, assess_column

    values = ["1.200", "2.500", "850", "3.000", "12", "4.750", "1.050", "640"]
    text = "ID,Quantity\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
    table = read_table(write_file(tmp_path, text, "a.csv"))
    quantity = spec("quantity", IntParser())
    candidate = assess_column(quantity, table, "Quantity", RankingConfig())
    assert candidate.compatibility == "partial"


@pytest.mark.parametrize(
    ("values", "compatibility"),
    [
        # Money: whole amounts read as whole numbers, but it is no count.
        (["25.00", "30.00", "12.00", "8.50"], "incompatible"),
        (["25.00", "30.00", "12.00", "40.00"], "incompatible"),
        # As pandas writes whole numbers, some of them broken.
        (["12.0", "3.0", "7.0", "oops", "oops", "5.0"], "partial"),
        (["12.0", "3.0", "", "7.0"], "compatible"),
    ],
)
def test_a_column_written_with_fractions_is_no_whole_number(
    tmp_path, values, compatibility
):
    from onboarding_arbiter.core.candidates import RankingConfig, assess_column

    text = "ID,Amount\n" + "".join(f"A{i},{v}\n" for i, v in enumerate(values))
    table = read_table(write_file(tmp_path, text, "a.csv"))
    candidate = assess_column(
        spec("quantity", IntParser()), table, "Amount", RankingConfig()
    )
    assert candidate.compatibility == compatibility
