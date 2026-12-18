"""
What checks, findings and the rows sent back say about the values: they are
judged as they are loaded, and rows sent back load as they did.
"""

import datetime
import re
import zipfile

import polars as pl
import xlsxwriter

from onboarding_arbiter.api import (
    DateParser,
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
        assert back.df["Weight"].to_list() == ["1,234"]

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
