"""
Sources other than text and Excel: OpenDocument spreadsheets, Parquet, JSON
and JSON lines, and DataFrames handed over in memory. Typed values become the
strings that the default parsers read back exactly, and a typed number, like
an Excel number cell, has no second reading.
"""

import datetime
import decimal
import json
import math
import zipfile
from xml.sax.saxutils import escape

import polars as pl
import pytest

from onboarding_arbiter.api import (
    BoolParser,
    DateParser,
    DatetimeParser,
    FieldSpec,
    FloatParser,
    IntParser,
    confirm,
    fixed_plan_step,
    make_report_paths,
    onboard,
    read_table,
    save_plan,
    table_from_frame,
    write_report,
)
from onboarding_arbiter.cli import build_parser
from onboarding_arbiter.core.agent import OnboardingSession
from onboarding_arbiter.core.candidates import build_mapping_context
from onboarding_arbiter.core.dossier import Dossier
from onboarding_arbiter.core.typed_cells import frame_to_grid, plain_number
from onboarding_arbiter.core.workspace import Workspace
from tests.fixtures import make_fields, order_id_spec, plan_of, write_file


def spec(name, parser, required=True) -> FieldSpec:
    label = name.replace("_", " ").title()
    return FieldSpec(
        field_name=name,
        display_name=label,
        description=f"The {label.lower()}.",
        parser=parser,
        required=required,
    )


FIELDS = make_fields(
    order_id_spec(),
    spec("boxes", IntParser()),
    spec("net", FloatParser()),
    spec("sent", DateParser(formats=("%m/%d/%Y",))),
    spec("paid", BoolParser()),
    spec("note", FloatParser(), required=False),
)
#: Columns of the small table below, as the header cleaning names them.
PLAN = plan_of(
    order_id="ID", boxes="Boxes", net="Net", sent="Sent", paid="Paid", note="net__2"
)
#: The rows every format is tried with: whole numbers, decimals, dates, truth
#: values, nulls, a missing key, a blank header, and a header repeated in other
#: letters.
ROWS = [
    {"ID": "A1", "Boxes": 3, "Net": 1.101, "Sent": "2026-10-05", "Paid": True,
     "": "x", "net": 0.5},
    {"ID": "A2", "Boxes": 12, "Net": 1200.0, "Sent": "2026-02-01", "Paid": False,
     "": None},
    {"ID": "A3", "Boxes": None, "Net": 0.0000001, "Sent": None, "Paid": None,
     "": "z", "net": None},
]  # fmt: skip
EXPECTED = {
    "order_id": ["A1", "A2", "A3"],
    "boxes": [3, 12, None],
    "net": [1.101, 1200.0, 0.0000001],
    "sent": [datetime.date(2026, 10, 5), datetime.date(2026, 2, 1), None],
    "paid": [True, False, None],
    "note": [0.5, None, None],
}


def frame() -> pl.DataFrame:
    """The rows as typed columns, with dates as dates."""
    df = pl.DataFrame(
        {
            "ID": [row["ID"] for row in ROWS],
            "Boxes": pl.Series([row["Boxes"] for row in ROWS], dtype=pl.Int64),
            "Net": [row["Net"] for row in ROWS],
            "Sent": [row["Sent"] for row in ROWS],
            "Paid": [row["Paid"] for row in ROWS],
            "": [row[""] for row in ROWS],
            "net": [row.get("net") for row in ROWS],
        }
    )
    return df.with_columns(pl.col("Sent").str.to_date())


def json_text(rows) -> str:
    return json.dumps(rows, ensure_ascii=False)


def write_ods(path, rows):
    """
    An OpenDocument spreadsheet written by hand: nothing installed writes one.
    A cell is a string, a number (int or float), a truth value, or None.
    """

    def cell(value):
        if value is None:
            return "<table:table-cell/>"
        if isinstance(value, bool):
            text = str(value).lower()
            return (
                f'<table:table-cell office:value-type="boolean" '
                f'office:boolean-value="{text}"><text:p>{text.upper()}</text:p>'
                "</table:table-cell>"
            )
        if isinstance(value, (int, float)):
            return (
                f'<table:table-cell office:value-type="float" office:value="{value!r}">'
                f"<text:p>{value}</text:p></table:table-cell>"
            )
        return (
            '<table:table-cell office:value-type="string">'
            f"<text:p>{escape(value)}</text:p></table:table-cell>"
        )

    body = "".join(
        "<table:table-row>" + "".join(map(cell, row)) + "</table:table-row>"
        for row in rows
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?><office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'office:version="1.2"><office:body><office:spreadsheet>'
        f'<table:table table:name="Sheet1">{body}</table:table>'
        "</office:spreadsheet></office:body></office:document-content>"
    )
    kind = "application/vnd.oasis.opendocument.spreadsheet"
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?><manifest:manifest '
        'xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
        'manifest:version="1.2"><manifest:file-entry manifest:full-path="/" '
        f'manifest:media-type="{kind}"/><manifest:file-entry '
        'manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    with zipfile.ZipFile(path, "w") as book:
        book.writestr(zipfile.ZipInfo("mimetype"), kind)
        book.writestr("META-INF/manifest.xml", manifest, zipfile.ZIP_DEFLATED)
        book.writestr("content.xml", content, zipfile.ZIP_DEFLATED)
    return path


class TestPlainNumbers:
    @pytest.mark.parametrize(
        "value, text",
        [
            (0.1, "0.1"),
            (12.0, "12"),
            (-0.0, "0"),
            (1e16, "10000000000000000"),
            (1e-7, "0.0000001"),
            (123456789.123456789, "123456789.12345679"),
            (decimal.Decimal("1234.50"), "1234.5"),
            (decimal.Decimal("1E+5"), "100000"),
            (decimal.Decimal("0.000"), "0"),
            (decimal.Decimal("3.14159265358979323846264338327950288"),
             "3.14159265358979323846264338327950288"),
            (float("inf"), "inf"),
            (float("-inf"), "-inf"),
        ],
    )  # fmt: skip
    def test_digits_without_exponent(self, value, text):
        assert plain_number(value) == text

    def test_nan_is_empty(self):
        assert plain_number(float("nan")) is None

    @pytest.mark.parametrize(
        "value", [0.1, 1 / 3, 1e300, 5e-324, 1.7976931348623157e308, -2.5e-10]
    )
    def test_floats_read_back_exactly(self, value):
        text = plain_number(value)
        assert "e" not in text.lower()
        assert FloatParser().parse(text).value == value

    def test_infinity_is_no_number(self):
        assert not FloatParser().parse(plain_number(math.inf)).ok


class TestTypedColumns:
    def test_every_type_as_text(self):
        df = pl.DataFrame(
            {
                "int": [1, None, 2**62],
                "f32": pl.Series([0.1, 1e20, None], dtype=pl.Float32),
                "dec": pl.Series(
                    [decimal.Decimal("1234.50"), decimal.Decimal("-0.001"), None],
                    dtype=pl.Decimal(10, 3),
                ),
                "bool": [True, False, None],
                "date": [datetime.date(2026, 10, 5), None, datetime.date(1999, 1, 2)],
                "time": [datetime.time(14, 30), datetime.time(1, 2, 3, 4), None],
                "list": [[1, 2], [], None],
                "struct": [{"a": 1, "b": "é"}, {"a": None, "b": "y"}, None],
                "null": [None, None, None],
                "cat": pl.Series(["a", None, "b"], dtype=pl.Categorical),
            }
        )
        grid = frame_to_grid(df)
        cells = {name: grid.body[str(i)].to_list() for i, name in enumerate(df.columns)}
        assert cells == {
            "int": ["1", None, "4611686018427387904"],
            "f32": ["0.1", "100000000000000000000", None],
            "dec": ["1234.5", "-0.001", None],
            "bool": ["true", "false", None],
            "date": ["2026-10-05", None, "1999-01-02"],
            "time": ["14:30:00", "01:02:03.000004", None],
            "list": ["[1,2]", "[]", None],
            "struct": ['{"a":1,"b":"é"}', '{"a":null,"b":"y"}', None],
            "null": [None, None, None],
            "cat": ["a", None, "b"],
        }
        assert [df.columns[i] for i in grid.number_columns] == ["int", "f32", "dec"]
        assert [df.columns[i] for i in grid.date_columns] == ["date"]
        # A column of a frame has one type, so no number is among text.
        assert not grid.number_cells

    def test_a_column_of_nan_only_is_no_number_column(self):
        grid = frame_to_grid(pl.DataFrame({"a": [math.nan, None]}))
        assert grid.body["0"].to_list() == [None, None]
        assert grid.number_columns == [] and not grid.number_cells

    def test_dates_with_times(self):
        moment = datetime.datetime(2026, 10, 5, 14, 30, 1, 500000)
        df = pl.DataFrame({"at": [moment, datetime.datetime(2026, 10, 5), None]})
        df = df.with_columns(
            zoned=pl.col("at").dt.replace_time_zone("Europe/Berlin"),
            nanos=pl.col("at").cast(pl.Datetime("ns")) + pl.duration(nanoseconds=7),
        )
        grid = frame_to_grid(df)
        at, zoned, nanos = (grid.body[str(i)].to_list() for i in range(3))
        assert at == ["2026-10-05 14:30:01.500", "2026-10-05 00:00:00", None]
        assert zoned[0] == "2026-10-05 14:30:01.500+02:00"
        # Below a microsecond no parser goes: such a value is not read at all.
        assert nanos[0] == "2026-10-05 14:30:01.500000007"
        naive = DatetimeParser(formats=("%d.%m.%Y %H:%M",))
        assert naive.parse(at[0]).value == moment
        assert "has a timezone offset" in naive.parse(zoned[0]).error
        utc = DatetimeParser(formats=("%d.%m.%Y %H:%M",), timezone="UTC")
        assert utc.parse(zoned[0]).value.hour == 12
        assert not naive.parse(nanos[0]).ok
        assert DateParser(formats=("%d/%m/%Y",)).parse(at[1]).value == moment.date()

    @pytest.mark.parametrize(
        "series",
        [
            pl.Series("raw", [b"\x00"]),
            pl.Series("took", [datetime.timedelta(seconds=3)]),
        ],
    )
    def test_values_without_a_written_form(self, series):
        with pytest.raises(ValueError, match="column 'raw'|column 'took'"):
            frame_to_grid(series.to_frame())


def check_rows(result, fields=FIELDS):
    assert result.status == "success", result.plan.issues
    assert result.typed_df.drop("_row_no").to_dict(as_series=False) == {
        name: values for name, values in EXPECTED.items() if name in fields.__members__
    }


class TestFormatsEndToEnd:
    def test_parquet(self, tmp_path):
        path = tmp_path / "orders.parquet"
        frame().write_parquet(path)
        table = read_table(path)
        assert table.file_format == "parquet"
        assert table.columns == [
            "ID",
            "Boxes",
            "Net",
            "Sent",
            "Paid",
            "column_6",
            "net__2",
        ]
        assert table.unnamed_columns == ["column_6"]
        assert table.renamed_columns == {"net__2": "net"}
        assert table.number_columns == ["Boxes", "Net", "net__2"]
        assert table.date_columns == ["Sent"]
        assert not table.number_cells and not table.percent_cells
        assert table.df["Net"].to_list() == ["1.101", "1200", "0.0000001"]
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        check_rows(result)
        assert result.read_options == {"file_format": "parquet"}

    def test_json_array(self, tmp_path):
        path = write_file(tmp_path, json_text(ROWS), "orders.json")
        table = read_table(path)
        assert table.file_format == "json"
        # Every key, in the order the keys first appear; one missing is empty.
        assert table.columns == [
            "ID",
            "Boxes",
            "Net",
            "Sent",
            "Paid",
            "column_6",
            "net__2",
        ]
        assert table.df["net__2"].to_list() == ["0.5", None, None]
        assert table.df["Paid"].to_list() == ["true", "false", None]
        assert table.number_columns == ["Boxes", "Net", "net__2"]
        assert table.date_columns == []  # JSON has no dates, only text
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        check_rows(result)

    @pytest.mark.parametrize("suffix", [".jsonl", ".ndjson"])
    def test_json_lines(self, tmp_path, suffix):
        lines = "\n".join(json.dumps(row) for row in ROWS)
        path = write_file(tmp_path, f"{lines}\n\n", f"orders{suffix}")
        table = read_table(path)
        assert table.file_format == "jsonl"
        assert table.n_rows == 3
        check_rows(onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN)))

    def test_json_lines_end_at_newlines_only(self, tmp_path):
        # JSON allows U+2028 and the like inside a string, unescaped.
        text = '{"a": "x\u2028y\u0085z"}\r\n{"a": "w"}\n'
        table = read_table(write_file(tmp_path, text, "a.jsonl"))
        assert table.df["a"].to_list() == ["x\u2028y\u0085z", "w"]

    def test_json_lines_of_an_old_mac(self, tmp_path):
        for text in (
            '{"a":\r 1}\n{"a": 2}\n',  # JSON allows \r between values
            '{"a": 1}\r{"a": 2}\r',
            '{"a": 1}\r{"a": 2}\n',
            '{"a": 1}\r\n{"a": 2}',
        ):
            table = read_table(write_file(tmp_path, text, "a.jsonl"))
            assert table.df["a"].to_list() == ["1", "2"]
        bad = write_file(tmp_path, '{"a": 1}\r\n\r{"a": \n', "b.jsonl")
        with pytest.raises(ValueError, match="line 3 of 'b.jsonl'"):
            read_table(bad)

    def test_ods(self, tmp_path):
        header = ["ID", "Boxes", "Net", "Sent", "Paid", "", "net"]
        rows = [[row.get(name) for name in header] for row in ROWS]
        path = write_ods(tmp_path / "orders.ods", [header, *rows])
        table = read_table(path)
        assert table.file_format == "excel"
        assert table.columns[5:] == ["column_6", "net__2"]
        assert table.number_columns == ["Boxes", "Net", "net__2"]
        assert table.number_cells and table.percent_cells
        check_rows(onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN)))

    def test_in_memory(self, tmp_path):
        result = onboard(
            FIELDS, frame(), name="orders", mapping_step=fixed_plan_step(PLAN)
        )
        check_rows(result)
        assert result.source_path == "orders" and result.in_memory
        assert result.read_options == {}
        assert result.source_sha256 == table_from_frame(frame(), "x").content_sha256

    def test_the_format_named_for_another_suffix(self, tmp_path):
        path = write_file(tmp_path, json_text(ROWS), "orders.txt")
        assert read_table(path, "json").n_rows == 3
        check_rows(
            onboard(
                FIELDS, path, mapping_step=fixed_plan_step(PLAN), file_format="json"
            )
        )


class TestJsonShapes:
    def test_nested_values_are_compact_json(self, tmp_path):
        rows = [{"ID": "A", "Tags": ["x", 1.50], "At": {"x": 1, "y": None}}]
        table = read_table(write_file(tmp_path, json_text(rows), "a.json"))
        assert table.df["Tags"].to_list() == ['["x",1.5]']
        assert table.df["At"].to_list() == ['{"x":1,"y":null}']

    def test_digits_as_written(self, tmp_path):
        text = '[{"a": 1.10, "b": 1e3, "c": 123456789012345678901234567890.5}]'
        table = read_table(write_file(tmp_path, text, "a.json"))
        assert table.df.row(0)[1:] == (
            "1.1",
            "1000",
            "123456789012345678901234567890.5",
        )

    def test_a_column_of_numbers_and_text(self, tmp_path):
        rows = [{"ID": "A", "Net": 1.5}, {"ID": "B", "Net": "1.101"}]
        table = read_table(write_file(tmp_path, json_text(rows), "a.json"))
        assert table.number_columns == []
        assert table.number_cells  # as an Excel column of numbers and text

    def test_a_utf8_mark_and_another_encoding(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_bytes('[{"名称": "é"}]'.encode("utf-8-sig"))
        assert read_table(path).columns == ["名称"]
        path.write_bytes('[{"名称": "é"}]'.encode("gb18030"))
        with pytest.raises(ValueError, match="name its encoding"):
            read_table(path)
        assert read_table(path, encoding="gb18030").df["名称"].to_list() == ["é"]

    @pytest.mark.parametrize(
        "text, message",
        [
            ('{"ID": "A"}', "holds an object; it must hold an array of objects"),
            ("3", "holds int"),
            ('[{"ID": "A"}, ["B"]]', 'element 2 of .* is \\["B"\\], not an object'),
            ('[{"ID": "A"}, null]', "element 2 of .* is null"),
            ('[{"a": NaN}]', "NaN is not a value of JSON"),
            ('[{"a": 1, "a": 2}]', "the key 'a' is in one object twice"),
            ('[{"a": 1}', "is not JSON"),
            ("[]", "has no columns"),
            ("[{}, {}]", "has no columns"),
        ],
    )
    def test_what_is_refused(self, tmp_path, text, message):
        with pytest.raises(ValueError, match=message):
            read_table(write_file(tmp_path, text, "a.json"))

    def test_a_line_that_is_not_json(self, tmp_path):
        path = write_file(tmp_path, '{"a": 1}\n{"a": \n', "a.jsonl")
        with pytest.raises(ValueError, match="line 2 of 'a.jsonl' is not JSON"):
            read_table(path)
        path = write_file(tmp_path, '{"a": 1}\n\n[1.50]\n', "b.jsonl")
        with pytest.raises(ValueError, match="line 3 of 'b.jsonl' is \\[1.5\\]"):
            read_table(path)

    @pytest.mark.parametrize(
        "options, message",
        [
            ({"sheet": "Sheet1"}, "has no sheets"),
            ({"separator": ";"}, "separator is for text files"),
        ],
    )
    def test_options_of_other_formats(self, tmp_path, options, message):
        path = write_file(tmp_path, "[]", "a.json")
        with pytest.raises(ValueError, match=message):
            read_table(path, **options)
        parquet = tmp_path / "a.parquet"
        pl.DataFrame({"a": [1]}).write_parquet(parquet)
        with pytest.raises(ValueError, match=message):
            read_table(parquet, **options)
        with pytest.raises(ValueError, match="encoding is for text files"):
            read_table(parquet, encoding="utf-8")

    def test_a_file_that_is_no_parquet(self, tmp_path):
        path = write_file(tmp_path, "ID\nA\n", "a.parquet")
        with pytest.raises(ValueError, match="cannot be read as a Parquet file"):
            read_table(path)


NET = make_fields(order_id_spec(), spec("net", FloatParser()))


class TestTypedNumbersHaveOneReading:
    def onboard(self, tmp_path, rows, fields=NET, name="a.json", **plan):
        path = write_file(tmp_path, json_text(rows), name)
        step = fixed_plan_step(plan_of(order_id="ID", **plan))
        return onboard(fields, path, mapping_step=step)

    def test_a_typed_number_is_not_asked_about(self, tmp_path):
        rows = [{"ID": "A", "Net": 1.101}, {"ID": "B", "Net": 2.202}]
        result = self.onboard(tmp_path, rows, net="Net")
        assert result.status == "success"
        assert result.typed_df["net"].to_list() == [1.101, 2.202]

    def test_text_of_json_is_asked_about_as_before(self, tmp_path):
        rows = [{"ID": "A", "Net": "1.101"}, {"ID": "B", "Net": "2.202"}]
        result = self.onboard(tmp_path, rows, net="Net")
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]
        csv = write_file(tmp_path, "ID,Net\nA,1.101\nB,2.202\n", "a.csv")
        same = onboard(
            NET, csv, mapping_step=fixed_plan_step(plan_of(order_id="ID", net="Net"))
        )
        assert [i.message for i in same.plan.issues] == [
            i.message for i in result.plan.issues
        ]

    def test_an_empty_string_keeps_a_column_of_numbers(self, tmp_path):
        rows = [{"ID": "A", "Net": 1.101}, {"ID": "B", "Net": 2.202}]
        rows += [{"ID": "C", "Net": ""}, {"ID": "D", "Net": "  "}]
        result = self.onboard(tmp_path, rows, net="Net")
        assert result.status == "success", result.plan.issues
        assert result.typed_df["net"].to_list() == [1.101, 2.202, None, None]

    def test_typed_numbers_say_nothing_about_text(self, tmp_path):
        # 12.5 is a typed number, so it says nothing about how 1.101 is written.
        rows = [{"ID": "A", "Net": "1.101", "Gross": 12.5}]
        result = self.onboard(tmp_path, rows, net="Net")
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]
        # Its column holds numbers only, so text may have a decimal comma.
        assert "--read net=1.234,56" in result.plan.issues[0].suggestion
        # A number among text may have been text: no decimal comma then.
        rows = [{"ID": "A", "Net": "1.101", "Gross": 12.5}, {"ID": "B", "Gross": "x"}]
        result = self.onboard(tmp_path, rows, net="Net")
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]
        assert "1.234,56" not in result.plan.issues[0].suggestion

    def test_no_decimal_comma_for_numbers_among_text(self, tmp_path):
        fields = make_fields(
            order_id_spec(), spec("net", FloatParser(decimal_comma=True))
        )
        rows = [{"ID": "A", "Net": "1.234,50", "Qty": 2}, {"ID": "B", "Qty": "two"}]
        with pytest.raises(ValueError, match="this table has typed numbers among text"):
            self.onboard(tmp_path, rows, fields, net="Net")
        # Numbers in a column of their own are read with a point, text as said.
        rows = [{"ID": "A", "Net": "1.234,50", "Qty": 2, "Gross": 1.5}]
        result = self.onboard(tmp_path, rows, fields, net="Net")
        assert result.typed_df["net"].to_list() == [1234.5]
        result = self.onboard(tmp_path, rows, fields, net="Gross")
        assert result.typed_df["net"].to_list() == [1.5]
        frame_ = pl.DataFrame({"ID": ["A"], "Net": ["1.234,50"], "Qty": [2]})
        step = fixed_plan_step(plan_of(order_id="ID", net="Net"))
        result = onboard(fields, frame_, name="o", mapping_step=step)
        assert result.typed_df["net"].to_list() == [1234.5]

    def test_only_bad_numbers_are_told_where_a_decimal_comma_is_declared(
        self, tmp_path
    ):
        """Number cells are read with a point, also for the evidence and tools."""
        fields = make_fields(
            order_id_spec(), spec("net", FloatParser(decimal_comma=True))
        )
        frame_ = pl.DataFrame({"ID": list("ABCD"), "Net": [1.5, 2.25, 3.75, math.inf]})
        step = fixed_plan_step(plan_of(order_id="ID", net="Net"))
        result = onboard(fields, frame_, name="o", mapping_step=step)
        [issue] = result.plan.issues
        assert issue.kind == "bad_values"
        assert issue.evidence.failed_rows == [4]
        table = table_from_frame(frame_, "o")
        with Workspace(table) as workspace:
            session = OnboardingSession(fields, table, workspace)
            found = session.get_column_values("Net", field_name="net", only_failed=True)
        assert [v["row_no"] for v in found["values"]] == [4]

    @pytest.mark.parametrize(
        "header, values, conflict",
        [
            ("Amount (thousands)", [12.5, 3.2, 7.75], "in 'thousands'"),
            ("Weight (kg or lb)", [12.5, 3.2, 7.75], "in kg or lb"),
            ("Discount (%)", [0.1, 0.25, 0.5], "in '%'"),
        ],
    )
    def test_a_header_is_asked_about_where_a_decimal_comma_is_declared(
        self, header, values, conflict
    ):
        """Typed numbers read with a point, so what the header says counts."""
        parser = FloatParser(
            decimal_comma=True, units={"kg": 1.0, "lb": 0.45359237}, allow_percent=True
        )
        fields = make_fields(order_id_spec(), spec("net", parser))
        df = pl.DataFrame({"ID": ["A", "B", "C"], header: values})
        step = fixed_plan_step(plan_of(order_id="ID", net=header))
        result = onboard(fields, df, name="o", mapping_step=step)
        [issue] = result.plan.issues
        assert issue.kind == "unclear_values"
        assert f"says its numbers are {conflict}" in issue.message
        assert "decimal comma" not in issue.message

    def test_a_finding_names_how_the_column_was_read(self):
        early = DateParser(formats=("%d/%m/%Y",), earliest=datetime.date(2000, 1, 1))
        fields = make_fields(order_id_spec(), spec("sent", early))
        # Nine good days and one placeholder: few enough to load the rest.
        days = [datetime.date(2026, 10, d) for d in range(1, 10)]
        days.append(datetime.date(1900, 1, 1))
        df = pl.DataFrame({"ID": [f"A{i}" for i in range(10)], "Sent": days})
        step = fixed_plan_step(plan_of(order_id="ID", sent="Sent"))
        result = onboard(fields, df, name="o", mapping_step=step)
        [finding] = [f for f in result.findings if f.kind == "parse_failure"]
        assert "formats tried in order: %Y-%m-%d" in finding.message
        assert "%d/%m/%Y" not in finding.message

    def test_zero_is_zero_whatever_its_exponent(self, tmp_path):
        text = '[{"ID": "A", "Qty": 0e-500}, {"ID": "B", "Qty": 0E+1000}]'
        table = read_table(write_file(tmp_path, text, "a.json"))
        assert table.df["Qty"].to_list() == ["0", "0"]
        assert plain_number(decimal.Decimal("-0E-900")) == "0"

    def test_numbers_beyond_a_float_are_bad_values(self, tmp_path):
        # As written in the file: Python would make 1e400 an infinity at once.
        text = '[{"ID": "A", "Net": 1e400}, {"ID": "B", "Net": 1e-400},'
        text += ' {"ID": "C", "Net": 1e999999999}, {"ID": "D", "Net": 2.5}]'
        path = write_file(tmp_path, text, "a.json")
        # Without writing out a billion zeros.
        assert read_table(path).df["Net"].to_list()[2] == "1E+999999999"
        step = fixed_plan_step(plan_of(order_id="ID", net="Net"))
        result = onboard(NET, path, mapping_step=step)
        assert [i.kind for i in result.plan.issues] == ["bad_values"]
        assert result.plan.issues[0].evidence.failed_rows == [1, 2, 3]

    def test_a_percent_header_counts_for_typed_numbers(self, tmp_path):
        # Unlike a cell of Excel that shows 12.5%, a typed 12.5 holds 12.5.
        fields = make_fields(
            order_id_spec(), spec("discount", FloatParser(allow_percent=True))
        )
        rows = [{"ID": f"A{i}", "Discount (%)": 12.5} for i in range(3)]
        result = self.onboard(tmp_path, rows, fields, discount="Discount (%)")
        assert result.typed_df["discount"].to_list() == [0.125] * 3
        shares = [{"ID": f"A{i}", "Discount (%)": 0.5} for i in range(3)]
        result = self.onboard(tmp_path, shares, fields, discount="Discount (%)")
        assert result.status == "needs_review"
        assert "0.5% or 50%" in str(result.plan.issues)


class TestTypedDates:
    def test_typed_dates_are_not_asked_about(self, tmp_path):
        days = [datetime.date(2026, 2, 1), datetime.date(2026, 3, 4)]
        df = pl.DataFrame({"ID": ["A", "B"], "Sent": days})
        fields = make_fields(
            order_id_spec(), spec("sent", DateParser(formats=("%Y-%d-%m",)))
        )
        step = fixed_plan_step(plan_of(order_id="ID", sent="Sent"))
        result = onboard(fields, df, name="orders", mapping_step=step)
        assert result.status == "success"
        assert result.typed_df["sent"].to_list() == days
        # The same dates as text are read in the field's format.
        text = df.with_columns(pl.col("Sent").dt.to_string("%Y-%m-%d"))
        result = onboard(fields, text, name="orders", mapping_step=step)
        assert result.typed_df["sent"].to_list() == [
            datetime.date(2026, 1, 2),
            datetime.date(2026, 4, 3),
        ]

    def test_no_day_and_month_question(self, tmp_path):
        days = [datetime.date(2026, 2, 1), datetime.date(2026, 3, 4)]
        fields = make_fields(
            order_id_spec(),
            spec("sent", DateParser(formats=("%Y-%m-%d", "%m/%d/%Y"))),
        )
        step = fixed_plan_step(plan_of(order_id="ID", sent="Sent"))
        df = pl.DataFrame({"ID": ["A", "B"], "Sent": days, "Back": ["02/01/2026"] * 2})
        result = onboard(fields, df, name="orders", mapping_step=step)
        assert result.status == "success", result.plan.issues


class TestInMemory:
    def test_what_a_table_in_memory_needs(self):
        step = fixed_plan_step(PLAN)
        with pytest.raises(ValueError, match="needs a name"):
            onboard(FIELDS, frame(), mapping_step=step)
        with pytest.raises(ValueError, match="are for files, not a table in memory"):
            onboard(FIELDS, frame(), name="o", mapping_step=step, sheet="S")
        with pytest.raises(ValueError, match="without folders"):
            onboard(FIELDS, frame(), name="out/orders", mapping_step=step)
        with pytest.raises(ValueError, match="has no columns"):
            table_from_frame(pl.DataFrame(), "empty")
        with pytest.raises(ValueError, match="not dict; turn another table into"):
            onboard(FIELDS, {"ID": ["A"]}, name="o", mapping_step=step)

    def test_name_is_for_a_table_in_memory(self, tmp_path):
        path = write_file(tmp_path, json_text(ROWS), "orders.json")
        with pytest.raises(ValueError, match="name is for a table in memory"):
            onboard(FIELDS, path, name="x", mapping_step=fixed_plan_step(PLAN))

    def test_the_report_needs_a_folder(self, tmp_path):
        result = onboard(
            FIELDS, frame(), name="orders", mapping_step=fixed_plan_step(PLAN)
        )
        with pytest.raises(ValueError, match="name the output_dir"):
            make_report_paths(result)
        paths = make_report_paths(result, slug="s", output_dir=tmp_path)
        assert paths.report == tmp_path / "orders-s.report.md"
        written = write_report(result, paths)
        assert "`orders (in memory)`" in paths.report.read_text()
        assert written == [paths.report, paths.normalized]

    def test_a_name_with_a_dot_is_kept_whole(self, tmp_path):
        step = fixed_plan_step(PLAN)
        result = onboard(FIELDS, frame(), name="orders.week42", mapping_step=step)
        paths = make_report_paths(result, slug="s", output_dir=tmp_path)
        assert paths.report == tmp_path / "orders.week42-s.report.md"
        table = table_from_frame(frame(), "orders.week42")
        context = build_mapping_context(FIELDS, table)
        dossier = Dossier.create(tmp_path, FIELDS, table, context)
        assert "-orders-week42-" in dossier.root.name

    def test_a_run_folder_without_a_file(self, tmp_path):
        table = table_from_frame(frame(), "orders")
        context = build_mapping_context(FIELDS, table)
        dossier = Dossier.create(tmp_path, FIELDS, table, context, run_id="r")
        manifest = json.loads((dossier.root / "manifest.json").read_text())
        assert manifest["source_name"] == "orders"
        assert manifest["source_sha256"] == table.content_sha256

    def test_confirm_takes_the_table_again(self, tmp_path):
        half = plan_of(order_id="ID", boxes="Boxes", net="Net", sent="Sent", paid=None)
        result = onboard(
            FIELDS, frame(), name="orders", mapping_step=fixed_plan_step(half)
        )
        assert result.status == "needs_review"
        saved = save_plan(result, tmp_path / "orders.plan.json")
        with pytest.raises(ValueError, match="hand it over again as frame"):
            confirm(FIELDS, saved, {"paid": "Paid", "net": "Net", "note": "net__2"})
        other = frame().with_columns(pl.col("Boxes") + 1)
        with pytest.raises(ValueError, match="not the table this plan was made for"):
            confirm(
                FIELDS,
                saved,
                {"paid": "Paid", "net": "Net", "note": "net__2"},
                frame=other,
            )
        done = confirm(
            FIELDS,
            saved,
            {"paid": "Paid", "net": "Net", "note": "net__2"},
            frame=frame(),
        )
        assert done.in_memory and done.source_path == "orders"
        assert done.status == "success"
        assert done.typed_df["paid"].to_list() == [True, False, None]

    def test_a_plan_of_a_file_takes_no_table(self, tmp_path):
        path = write_file(tmp_path, json_text(ROWS), "orders.json")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        saved = save_plan(result, tmp_path / "orders.plan.json")
        with pytest.raises(ValueError, match="frame is for a plan made for a table"):
            confirm(FIELDS, saved, {}, ["boxes"], frame=frame())


class TestRejectedRows:
    def test_as_text_under_the_headers_of_the_file(self, tmp_path):
        # 2.5 boxes cannot be loaded.
        good = [{**ROWS[1], "ID": f"B{i}"} for i in range(8)]
        rows = [*ROWS[:2], *good, {**ROWS[2], "Boxes": 2.5}]
        path = write_file(tmp_path, json_text(rows), "orders.json")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        assert result.status == "partial"
        paths = make_report_paths(result, output_dir=tmp_path / "out")
        write_report(result, paths)
        assert paths.rejected.name.endswith(".rejected.xlsx")
        back = read_table(paths.rejected)
        assert back.columns == [
            "Row", "ID", "Boxes", "Net", "Sent", "Paid", "column_7", "net__2", "Reason"
        ]  # fmt: skip
        assert back.renamed_columns == {"net__2": "net"}
        assert back.df["Row"].to_list() == ["11"]
        assert back.df.row(0)[2:-1] == ("A3", "2.5", "0.0000001", None, None, "z", None)
        # Typed numbers go back as text: no number cells, no % note.
        assert back.number_columns == [] and not back.number_cells
        assert "% sign" not in paths.sender_note.read_text()


def test_the_command_line_takes_a_format():
    parser = build_parser()
    arguments = parser.parse_args(["onboard", "orders.dat", "--format", "jsonl"])
    assert arguments.file_format == "jsonl"
    assert parser.parse_args(["onboard", "a.parquet"]).file_format is None
    with pytest.raises(SystemExit):
        parser.parse_args(["onboard", "a.dat", "--format", "xml"])
