"""
Workspace: the Raw Table loaded into an in-memory SQLite database, so the agent
can explore it with read-only SQL.

Entry point: :class:`Workspace` and its :meth:`Workspace.query`, which returns
a :class:`SqlResult`.
"""

from __future__ import annotations

import sqlite3
import threading
import time
import typing as T

from pydantic import BaseModel, Field

from .read_table import ROW_NO_COLUMN, RawTable

#: Name of the table holding the Raw Table.
TABLE_NAME = "raw"
#: Rows returned by :meth:`Workspace.query` when no limit is given.
DEFAULT_LIMIT = 50
#: The largest limit :meth:`Workspace.query` accepts; larger ones are lowered to it.
MAX_LIMIT = 200
#: Seconds one query may run before it is interrupted.
QUERY_TIMEOUT = 10.0
#: SQLite instructions between two checks of the deadline.
_PROGRESS_STEPS = 10_000

# Authorizer actions a read-only query needs: SELECT itself, reading columns,
# calling functions, and recursive common table expressions.
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


def quote_identifier(name: str) -> str:
    """
    Quote a column or table name for SQLite.
    """
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _read_only_authorizer(action: int, *args: T.Any) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _as_value(value: T.Any) -> T.Any:
    """
    A result value the agent can read. Every source column is TEXT, but a query
    can still make a BLOB (``randomblob()``, ``X'FF'``, ``CAST(... AS BLOB)``):
    one holding UTF-8 comes back as that text, any other as a SQLite hex
    literal, so it cannot make the whole result fail.
    """
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return f"X'{value.hex().upper()}'"


def _is_none(value: T.Any) -> bool:
    return value is None


class SqlResult(BaseModel):
    """
    The result of one query, truncated to the requested limit. The agent reads
    it as the output of its ``run_sql`` tool, which may also leave rows out to
    keep it short.
    """

    # fmt: off
    columns: list[str] = Field(default_factory=list, description="Result column names.")
    rows: list[list[str | int | float | None]] = Field(default_factory=list, description="Result rows, at most the limit.")
    truncated: bool = Field(default=False, description="True when more rows were available than returned.")
    error: str | None = Field(default=None, description="The SQLite error message when the query failed, or why its result cannot be returned; fix the query and try again.")
    note: str | None = Field(default=None, exclude_if=_is_none, description="Why fewer rows came back than asked for, and how to get the rest. Left out when nothing needs saying.")
    # fmt: on


class Workspace:
    """
    An in-memory SQLite copy of a Raw Table in table :data:`TABLE_NAME`.

    After loading, the connection only allows reads: ``PRAGMA query_only`` is on
    and an authorizer denies every action other than reading, so even a
    ``PRAGMA`` that tries to turn query_only off fails.

    Safe to share between agents running in parallel: agent frameworks call
    tools from worker threads, so the connection is not tied to one thread and
    a lock lets one query run at a time. A query that runs longer than
    ``query_timeout`` seconds is interrupted, so an endless recursive query
    cannot block the other agents.
    """

    def __init__(self, raw_table: RawTable, query_timeout: float = QUERY_TIMEOUT):
        self.raw_table = raw_table
        self.query_timeout = query_timeout
        self._lock = threading.Lock()
        self._deadline = 0.0
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self._load()
        self.connection.execute("PRAGMA query_only = ON")
        self.connection.set_authorizer(_read_only_authorizer)
        self.connection.set_progress_handler(self._past_deadline, _PROGRESS_STEPS)

    def _past_deadline(self) -> bool:
        return time.monotonic() > self._deadline

    def _load(self) -> None:
        column_defs = [f"{quote_identifier(ROW_NO_COLUMN)} INTEGER"]
        for column in self.raw_table.columns:
            column_defs.append(f"{quote_identifier(column)} TEXT")
        create_sql = f"CREATE TABLE {TABLE_NAME} ({', '.join(column_defs)})"
        self.connection.execute(create_sql)
        placeholders = ", ".join("?" for _ in column_defs)
        insert_sql = f"INSERT INTO {TABLE_NAME} VALUES ({placeholders})"
        self.connection.executemany(insert_sql, self.raw_table.df.iter_rows())
        self.connection.commit()

    def query(self, sql: str, limit: int = DEFAULT_LIMIT) -> SqlResult:
        """
        Run one read-only SQL statement. Never raises on a bad query; the
        error is returned in the ``error`` field of :class:`SqlResult`, so the agent
        can fix it.

        :param limit: rows to return, clamped to between 1 and :data:`MAX_LIMIT`.
        """
        limit = max(1, min(limit, MAX_LIMIT))
        with self._lock:
            self._deadline = time.monotonic() + self.query_timeout
            try:
                cursor = self.connection.execute(sql)
                fetched = cursor.fetchmany(limit + 1)
                description = cursor.description
                cursor.close()
            except (sqlite3.Error, sqlite3.Warning) as e:
                if self._past_deadline():
                    return SqlResult(
                        error=f"the query ran longer than {self.query_timeout:g} seconds"
                    )
                return SqlResult(error=str(e))
        if description is None:
            return SqlResult()
        columns = [item[0] for item in description]
        rows = [[_as_value(value) for value in row] for row in fetched[:limit]]
        return SqlResult(columns=columns, rows=rows, truncated=len(fetched) > limit)

    def close(self) -> None:
        """
        Close the SQLite connection.
        """
        self.connection.close()

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc_info: T.Any) -> None:
        self.close()
