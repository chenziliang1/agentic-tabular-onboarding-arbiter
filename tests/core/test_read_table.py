import datetime
from pathlib import Path

import polars as pl
import pytest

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
    ],
)
def test_detect_file_format(name, file_format):
    assert detect_file_format(Path(name)) == file_format


def test_detect_file_format_unknown():
    with pytest.raises(ValueError):
        detect_file_format(Path("a.json"))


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
