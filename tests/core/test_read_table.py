import csv
import datetime
import re
from pathlib import Path

import polars as pl
import pytest
import xlsxwriter

from onboarding_arbiter.core.read_table import (
    ROW_NO_COLUMN,
    RawTable,
    clip_value,
    detect_file_format,
    read_table,
)
from onboarding_arbiter.core.workspace import Workspace


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "name, file_format",
    [
        ("a.csv", "csv"),
        ("a.TSV", "tsv"),
        ("a.tab", "tsv"),
        ("a.xlsx", "excel"),
        ("a.xls", "excel"),
        ("a.ods", "excel"),
        ("a.parquet", "parquet"),
        ("a.json", "json"),
        ("a.JSONL", "jsonl"),
        ("a.ndjson", "jsonl"),
    ],
)
def test_detect_file_format(name, file_format):
    assert detect_file_format(Path(name)) == file_format


def test_detect_file_format_unknown():
    with pytest.raises(ValueError):
        detect_file_format(Path("a.xml"))


class TestReadTable:
    def test_tsv_keeps_values_as_is(self, tmp_path):
        path = write(
            tmp_path / "a.tsv",
            ' Order ID \tQty\tNote\nSO-1\t1,200\t"quoted"\nSO-2\t\tN/A\n',
        )
        table = read_table(path)
        assert isinstance(table, RawTable)
        assert table.columns == ["Order ID", "Qty", "Note"]
        assert table.n_rows == 2
        assert table.renamed_columns == {}
        assert table.df.columns == [ROW_NO_COLUMN, "Order ID", "Qty", "Note"]
        assert table.df[ROW_NO_COLUMN].to_list() == [1, 2]
        assert table.df[ROW_NO_COLUMN].dtype == pl.Int64
        assert table.df["Qty"].to_list() == ["1,200", ""]
        assert table.df["Note"].to_list() == ['"quoted"', "N/A"]
        assert all(dtype == pl.String for dtype in table.df.drop(ROW_NO_COLUMN).dtypes)

    def test_csv_with_quotes(self, tmp_path):
        path = write(tmp_path / "a.csv", 'id,amount\n1,"$1,234.50"\n')
        table = read_table(path)
        assert table.df["amount"].to_list() == ["$1,234.50"]

    @pytest.mark.parametrize(
        "rows, quoting, found",
        [
            # As pandas' to_csv(sep="\t") writes them: quotes only where needed.
            (
                [["ID", "Note"], ["A1", 'said "rush"'], ["A2", "ok"]],
                csv.QUOTE_MINIMAL,
                r'row 1 has doubled quotes inside quotes: "said ""rush"""',
            ),
            (
                [["ID", "Note"], ["A1", "ok"], ["A2", "line one\nline two"]],
                csv.QUOTE_MINIMAL,
                r"row 2 has a value in quotes that holds a line break",
            ),
            (
                [["ID", "Note"], ["A1", "a\tb"]],
                csv.QUOTE_MINIMAL,
                r"row 1 has a value in quotes that holds the separator",
            ),
            (
                [["ID", "Note"], ["A1", "ok"]],
                csv.QUOTE_ALL,
                r'every name of the header is in quotes, such as "ID"',
            ),
        ],
    )
    def test_tsv_written_with_csv_quotes(self, tmp_path, rows, quoting, found):
        # Read without quotes, such a file would load with quotes in its values,
        # or with a row split in two: it is refused, with the way to read it.
        path = tmp_path / "a.tsv"
        with path.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file, delimiter="\t", quoting=quoting).writerows(rows)
        with pytest.raises(ValueError, match=re.escape(found)) as error:
            read_table(path)
        assert "--format csv --separator tab" in str(error.value)
        assert "--format tsv --separator tab" in str(error.value)
        table = read_table(path, file_format="csv", separator="\t")
        assert [list(row) for row in table.df.drop(ROW_NO_COLUMN).rows()] == rows[1:]

    @pytest.mark.parametrize(
        "note",
        [
            '"quoted"',  # only wrapped in quotes: kept as it is
            'Pipe 5"',
            '"Big" box',
            'say "hi"',
            '"never closed',
            '""',
        ],
    )
    def test_tsv_with_stray_quotes_keeps_them(self, tmp_path, note):
        path = write(tmp_path / "a.tsv", f'ID\tNote\nA1\t{note}\nA2\t"x"\n')
        assert read_table(path).df["Note"].to_list() == [note, '"x"']

    @pytest.mark.parametrize(
        "text",
        [
            # Ditto marks: read as CSV, the two would swallow a tab and a line.
            'item\tcolor\tqty\nBolt\tred\t3\nNut\t"\t4\nWasher\t"\t5\nScrew\tblue\t6\n',
            # A unit column of inch and foot marks.
            "sku\tsize\tunit\nP1\t3\t\"\nP2\t2\t'\nP3\t5\t\"\nP4\t1\t'\n",
            'sku\tdesc\tqty\nP1\t"Heavy duty pipe\t3\nP2\tPipe 1"\t4\nP3\tok\t5\n',
            # The same with a short line, which reads the same either way.
            'item\tcolor\tqty\nBolt\tred\t3\nNut\t"\t4\nWasher\t"\t5\nScrew\tblue\n',
            # A short line between the two, which CSV would take into a value
            # that begins with a line break or a tab, or ends with a tab.
            'sku\tsize\tunit\nP1\t3\t"\nP2\t2\nP3\t5\t"\nP4\t1\t\'\n',
            'item\tcolor\tnote\nBolt\tred\tok\nNut\t"\nWasher\tblue\nScrew\t"\nPin\tgreen\tx\n',
            'item\tqty\tcolor\nBolt\t3\tred\nNut\t4\t"\nWasher\t5\nX\t6\t"\nScrew\t6\tblue\n',
            'name\tcity\tnote\nAnn\tParis\tx\n"\tLyon\n"\tNice\tz\nBob\tRome\ty\n',
            'sku\tsize\tunit\r\nP1\t3\t"\r\nP2\t2\r\nP3\t5\t"\r\n',
        ],
    )
    def test_tsv_with_stray_quotes_that_pair_up_keeps_them(self, tmp_path, text):
        # Every line but a short one has as many cells as the header when read
        # as it is, or a quote stands alone in its cell, so the pairs are not
        # values in quotes, though CSV would read them so.
        path = write(tmp_path / "a.tsv", text)
        rows = [line.split("\t") for line in text.splitlines()[1:]]
        cells = [[cell for cell in row if cell] for row in read_table(path).df.rows()]
        assert cells == [[number, *row] for number, row in enumerate(rows, 1)]

    @pytest.mark.parametrize(
        "body, found",
        [
            (
                'A1\t"line one\nline two"\t1\nA2\tok\n',
                r"row 1 has a value in quotes that holds a line break",
            ),
            (
                'A1\t"said ""rush"""\t1\nA2\tok\n',
                r'row 1 has doubled quotes inside quotes: "said ""rush"""',
            ),
        ],
    )
    def test_tsv_written_with_csv_quotes_and_a_short_line(self, tmp_path, body, found):
        # The line "A2 ok" is short either way: it does not hide how the rest
        # was written.
        path = write(tmp_path / "a.tsv", f"ID\tNote\tQty\n{body}")
        with pytest.raises(ValueError, match=re.escape(found)):
            read_table(path)

    @pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
    def test_tsv_with_a_value_that_ends_with_a_line_break(self, tmp_path, ending):
        # A quote alone at the start of a line closes a value in quotes, as a
        # ditto mark would; but CSV writes it so for a note that ends a line.
        path = tmp_path / "a.tsv"
        rows = [["ID", "Note"], ["A1", f"line one{ending}"], ["A2", "ok"]]
        with path.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file, delimiter="\t", lineterminator=ending).writerows(rows)
        with pytest.raises(ValueError, match="holds a line break"):
            read_table(path)

    def test_tsv_with_csv_quotes_and_a_ditto_mark(self, tmp_path):
        # Read as CSV, the ditto marks would join three lines into one value:
        # the error shows that value beside the reading as it is.
        text = 'ID\tNote\tQty\nA1\t"said ""rush"""\t1\nA2\tx\t"\nA3\ty\nA4\tz\t"\n'
        path = write(tmp_path / "a.tsv", text)
        with pytest.raises(ValueError, match="doubled quotes inside quotes") as error:
            read_table(path)
        assert "a quote alone in its cell" in str(error.value)
        assert repr("\nA3\ty\nA4\tz\t") in str(error.value)
        assert "--format csv --separator tab" in str(error.value)
        assert "--format tsv --separator tab" in str(error.value)
        table = read_table(path, file_format="tsv")
        assert table.df["Qty"].to_list() == ["1", '"', "", '"']

    @pytest.mark.parametrize("odd", ["\nstarts", "ends\t"])
    def test_tsv_with_csv_quotes_and_a_value_like_a_ditto_mark(self, tmp_path, odd):
        # As pandas writes them, a value that begins with a line break or ends
        # with a tab has a quote alone in its cell when read as it is, as a
        # ditto mark does: the error offers both readings, and CSV is right.
        path = tmp_path / "a.tsv"
        rows = [["ID", "Note"], ["A1", "line one\nline two"], ["A2", odd], ["A3", "x"]]
        with path.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file, delimiter="\t", lineterminator="\n").writerows(rows)
        with pytest.raises(ValueError, match="a quote alone in its cell") as error:
            read_table(path)
        assert repr(odd) in str(error.value)
        assert "--format csv --separator tab" in str(error.value)
        assert "--format tsv --separator tab" in str(error.value)
        table = read_table(path, file_format="csv", separator="\t")
        assert [list(row) for row in table.df.drop(ROW_NO_COLUMN).rows()] == rows[1:]

    def test_tsv_with_a_line_break_in_quotes_that_keeps_lines_in_step(self, tmp_path):
        # Both parts of the value have as many cells as the header, as an open
        # quote that an inch mark closes would: it is read as it is, in two rows.
        path = write(tmp_path / "a.tsv", 'ID\tNote\nA1\t"a\n\tb"\nA2\ty\n')
        assert read_table(path).df["Note"].to_list() == ['"a', 'b"', "y"]

    def test_explicit_format(self, tmp_path):
        path = write(tmp_path / "a.txt", "a\tb\n1\t2\n")
        assert read_table(path, file_format="tsv").columns == ["a", "b"]

    def test_duplicate_and_blank_headers(self, tmp_path):
        path = write(tmp_path / "a.tsv", "Date\tdate\tDate\t\t_row_no\n1\t2\t3\t4\t5\n")
        table = read_table(path)
        # SQLite cannot hold two columns that differ only in letter case.
        assert table.columns == [
            "Date",
            "date__2",
            "Date__3",
            "column_4",
            "_row_no__2",
        ]
        assert table.renamed_columns == {
            "date__2": "date",
            "Date__3": "Date",
            "_row_no__2": "_row_no",
        }
        assert table.df["_row_no__2"].to_list() == ["5"]

    def test_every_header_fits_the_workspace(self, tmp_path):
        text = "ID,id,_ROW_NO,a\x00b,É,é\n1,2,3,4,5,6\n"
        table = read_table(write(tmp_path / "a.csv", text))
        assert table.columns[3] == "ab"
        with Workspace(table) as workspace:
            assert len(workspace.query("SELECT * FROM raw").columns) == 7

    def test_too_many_columns(self, tmp_path):
        path = write(tmp_path / "a.tsv", "\t".join(f"c{n}" for n in range(2000)))
        with pytest.raises(ValueError, match="2000 columns"):
            read_table(path)

    def test_header_only(self, tmp_path):
        table = read_table(write(tmp_path / "a.tsv", "a\tb\n"))
        assert table.n_rows == 0
        assert table.columns == ["a", "b"]

    def test_empty_file(self, tmp_path):
        with pytest.raises(ValueError):
            read_table(write(tmp_path / "a.tsv", ""))

    def test_excel(self, tmp_path):
        path = tmp_path / "a.xlsx"
        pl.DataFrame(
            {
                "Order ID": ["A1", "A2"],
                "Qty": [3, 4],
                "When": [datetime.date(2026, 10, 5), None],
            }
        ).write_excel(path)
        table = read_table(path)
        assert table.columns == ["Order ID", "Qty", "When"]
        assert table.df["Qty"].to_list() == ["3", "4"]
        assert table.df["When"].to_list() == ["2026-10-05 00:00:00", None]


def test_clipping_twice_keeps_the_full_length():
    once = clip_value("x" * 5001, 1500)
    assert once.endswith("[5001 characters in all]")
    assert clip_value(once, 300) == "x" * 300 + "… [5001 characters in all]"
    assert clip_value(once, 1500) == once
    assert clip_value(once, 1510) == once


class TestWhatTheFileDoesNotSay:
    """Settled when only one reading is possible, and an error when not."""

    def workbook(self, tmp_path, **sheets):
        path = tmp_path / "a.xlsx"
        with xlsxwriter.Workbook(path) as workbook:
            for name, rows in sheets.items():
                sheet = workbook.add_worksheet(name)
                for number, row in enumerate(rows):
                    sheet.write_row(number, 0, row)
                if name.startswith("Hidden"):
                    sheet.hide()
        return path

    ROWS = (("ID", "Qty"), ("A1", 3))

    def test_the_only_filled_sheet(self, tmp_path):
        path = self.workbook(
            tmp_path, Empty=[], Data=self.ROWS, HiddenLists=[("x",), ("y",)]
        )
        assert read_table(path).columns == ["ID", "Qty"]
        assert read_table(path, sheet="HiddenLists").columns == ["x"]

    def test_two_filled_sheets(self, tmp_path):
        path = self.workbook(tmp_path, Cover=[("Read me",)], Data=self.ROWS)
        with pytest.raises(
            ValueError, match=r"2 sheets with data: \['Cover', 'Data'\]"
        ):
            read_table(path)
        assert read_table(path, sheet="Data").columns == ["ID", "Qty"]
        with pytest.raises(ValueError, match="no sheet 'data'"):
            read_table(path, sheet="data")

    def test_empty_workbook(self, tmp_path):
        with pytest.raises(ValueError, match="is empty"):
            read_table(self.workbook(tmp_path, Data=[]))

    @pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
    def test_encoding_declared_in_the_file(self, tmp_path, encoding):
        path = tmp_path / "a.csv"
        path.write_bytes("编号,Café\n1,é\n".encode(encoding))
        table = read_table(path)
        assert table.columns == ["编号", "Café"]
        assert table.df["Café"].to_list() == ["é"]

    def test_other_encoding(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes("编号,数量\n1,2\n".encode("gb18030"))
        with pytest.raises(ValueError, match="gb18030 reads the header as '编号,数量'"):
            read_table(path)
        assert read_table(path, encoding="gb18030").columns == ["编号", "数量"]
        with pytest.raises(ValueError, match="unknown encoding 'nope'"):
            read_table(path, encoding="nope")

    @pytest.mark.parametrize("separator", [",", ";", "\t", "|"])
    def test_separator(self, tmp_path, separator):
        rows = [["ID", "Amount", "Note"], ["1", "x", "a"], ["2", "y", "b"]]
        path = write(
            tmp_path / "a.csv", "".join(separator.join(r) + "\n" for r in rows)
        )
        assert read_table(path).columns == rows[0]

    def test_separator_among_other_marks(self, tmp_path):
        text = 'Name;Amount;Note\nA;1,5;"x;y"\nB;2,5;one, two\n'
        table = read_table(write(tmp_path / "a.csv", text))
        assert table.df["Note"].to_list() == ["x;y", "one, two"]
        # One column and nothing to split: the commas are part of the text.
        table = read_table(write(tmp_path / "b.csv", "Note\na; b\nc\n"))
        assert table.columns == ["Note"]

    def test_given_separator_wins(self, tmp_path):
        path = write(tmp_path / "a.csv", "a;b,c\n1;2,3\n")
        assert read_table(path, separator=",").columns == ["a;b", "c"]
        with pytest.raises(ValueError, match="one character"):
            read_table(path, separator=", ")

    def test_options_must_fit_the_file(self, tmp_path):
        excel = self.workbook(tmp_path, Data=self.ROWS)
        with pytest.raises(ValueError, match="not Excel"):
            read_table(excel, encoding="utf-8")
        with pytest.raises(ValueError, match="no sheets"):
            read_table(write(tmp_path / "a.csv", "a,b\n"), sheet="Data")

    def test_only_hidden_sheets_have_data(self, tmp_path):
        path = self.workbook(tmp_path, Data=[], HiddenOld=self.ROWS)
        with pytest.raises(ValueError, match=r"only in hidden sheets: \['HiddenOld'\]"):
            read_table(path)
        assert read_table(path, sheet="HiddenOld").columns == ["ID", "Qty"]

    def test_a_column_of_hours_worked(self, tmp_path):
        path = tmp_path / "a.xlsx"
        with xlsxwriter.Workbook(path) as workbook:
            sheet = workbook.add_worksheet()
            sheet.write_row(0, 0, ("id", "worked"))
            sheet.write(1, 0, "a")
            sheet.write(1, 1, 1.5, workbook.add_format({"num_format": "[h]:mm"}))
        assert read_table(path).columns == ["id", "worked"]

    @pytest.mark.parametrize(
        "text, named",
        [
            # Both split every line into two.
            ("Name;Price, EUR\nA;1,50\nB;2,75\n", "',', ';' might"),
            # Two decimal commas a line: the comma gives even more cells.
            ("A, b;C, d\n1,5;2,5\n", "',', ';' might"),
            # The same with a short line.
            ("Name;Price, EUR;Note\nA;1,50;x\nB;2,75\nC;3,25;y\n", "',', ';' might"),
            # A title above the header, and a header unlike the lines.
            ("Report\nid;qty\n1;2\n3;4\n", "';' might"),
            ("id;qty;note\n1;2\n3;4\n", "';' might"),
        ],
    )
    def test_doubtful_separator(self, tmp_path, text, named):
        path = write(tmp_path / "a.csv", text)
        with pytest.raises(ValueError, match=named):
            read_table(path)

    @pytest.mark.parametrize(
        "text, header",
        [
            ("id;qty;note\n1;5;x\n2;6\n3;7;y\n", ["id", "qty", "note"]),
            ("id;price\n1;5,5\n2\n3;7,5\n", ["id", "price"]),
            ("id,tags,note\n1,a;b,x\n2,c;d\n3,e;f,z\n", ["id", "tags", "note"]),
            ("id,a (new|old)\n1,2\n2,3\nTotal\n", ["id", "a (new|old)"]),
            ('id,note\n1,"a;\nb;"\n2,"c; d, e"\n', ["id", "note"]),
            ("id;qty;\n1;2;\n\n3;4;\n", ["id", "qty", "column_3"]),
            ("a;b\n", ["a", "b"]),
        ],
    )
    def test_short_lines_and_other_marks_in_the_text(self, tmp_path, text, header):
        assert read_table(write(tmp_path / "a.csv", text)).columns == header

    def test_lines_with_too_many_cells(self, tmp_path):
        path = write(tmp_path / "a.csv", "a;b\n1;2;3\n")
        with pytest.raises(ValueError, match="more cells than the first one"):
            read_table(path, separator=";")

    def test_a_short_line_among_commas(self, tmp_path):
        path = write(tmp_path / "a.csv", "a,b\n1,2\n3\n")
        assert read_table(path).df["b"].to_list()[0] == "2"

    @pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
    def test_utf_16_that_does_not_say_so(self, tmp_path, encoding):
        path = tmp_path / "a.csv"
        path.write_bytes("id,name\n1,Bob\n".encode(encoding))
        with pytest.raises(ValueError, match="looks like UTF-16"):
            read_table(path)
        assert read_table(path, encoding=encoding).df["name"].to_list() == ["Bob"]

    def test_utf_32(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes("id,name\n1,Bob\n".encode("utf-32"))
        assert read_table(path).df["name"].to_list() == ["Bob"]
