from concurrent.futures import ThreadPoolExecutor

import pytest

from onboarding_arbiter.core.read_table import read_table
from onboarding_arbiter.core.workspace import (
    MAX_LIMIT,
    TABLE_NAME,
    SqlResult,
    Workspace,
    quote_identifier,
)


@pytest.fixture
def workspace(tmp_path):
    lines = ['Order "ID"\tQty']
    for index in range(1, 301):
        lines.append(f"SO-{index}\t{index}")
    path = tmp_path / "a.tsv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with Workspace(read_table(path)) as ws:
        yield ws


def test_quote_identifier():
    assert quote_identifier('Order "ID"') == '"Order ""ID"""'


class TestWorkspace:
    def test_query(self, workspace):
        result = workspace.query(
            f'SELECT _row_no, "Order ""ID""", Qty FROM {TABLE_NAME} ORDER BY _row_no',
            limit=2,
        )
        assert isinstance(result, SqlResult)
        assert result.columns == ["_row_no", 'Order "ID"', "Qty"]
        assert result.rows == [[1, "SO-1", "1"], [2, "SO-2", "2"]]
        assert result.truncated is True
        assert result.error is None

    def test_not_truncated(self, workspace):
        result = workspace.query(f"SELECT COUNT(*) AS n FROM {TABLE_NAME}")
        assert result.rows == [[300]]
        assert result.truncated is False

    def test_limit_clamped(self, workspace):
        assert (
            len(workspace.query(f"SELECT * FROM {TABLE_NAME}", limit=1000).rows)
            == MAX_LIMIT
        )
        assert len(workspace.query(f"SELECT * FROM {TABLE_NAME}", limit=0).rows) == 1

    def test_cte_and_functions(self, workspace):
        sql = f"WITH t AS (SELECT CAST(Qty AS INTEGER) AS q FROM {TABLE_NAME}) SELECT MAX(q), LENGTH('abc') FROM t"
        assert workspace.query(sql).rows == [[300, 3]]

    def test_syntax_error(self, workspace):
        result = workspace.query("SELEC nothing")
        assert result.error
        assert result.rows == []

    @pytest.mark.parametrize(
        "sql",
        [
            f"DELETE FROM {TABLE_NAME}",
            f"UPDATE {TABLE_NAME} SET Qty = '0'",
            f"DROP TABLE {TABLE_NAME}",
            "CREATE TABLE x (a TEXT)",
            "PRAGMA query_only = OFF",
            "ATTACH DATABASE ':memory:' AS other",
            f"SELECT 1; DELETE FROM {TABLE_NAME}",
        ],
    )
    def test_writes_denied(self, workspace, sql):
        result = workspace.query(sql)
        assert result.error
        assert workspace.query(f"SELECT COUNT(*) FROM {TABLE_NAME}").rows == [[300]]

    def test_blob_values(self, workspace):
        """A BLOB comes back as its UTF-8 text, or else as a hex literal."""
        result = workspace.query("SELECT CAST('Qty' AS BLOB), X'FF00', zeroblob(0)")
        assert result.error is None
        assert result.rows == [["Qty", "X'FF00'", ""]]

    def test_statement_without_rows(self, workspace):
        assert workspace.query("") == SqlResult()


def test_query_from_many_threads(workspace):
    """Agent frameworks call tools from worker threads, several at a time."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda n: workspace.query(f"SELECT count(*) FROM raw WHERE Qty <= {n}"),
                range(1, 101),
            )
        )
    assert [r.error for r in results] == [None] * 100


def test_endless_query_is_interrupted(tmp_path):
    path = tmp_path / "a.tsv"
    path.write_text("a\n1\n", encoding="utf-8")
    endless = (
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
        "SELECT count(*) FROM n"
    )
    with Workspace(read_table(path), query_timeout=0.2) as ws:
        assert "longer than 0.2 seconds" in ws.query(endless).error
        assert ws.query("SELECT a FROM raw").rows == [["1"]]
