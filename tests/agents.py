"""
Building blocks for scripts that play the field subagents and the arbiter.
"""

from __future__ import annotations

import re

from tests.scripted_model import Turn, call


def fields_of(turn: Turn) -> list[str]:
    """The fields a subagent works on; none when the turn is the arbiter's."""
    found = re.search(
        r"target fields? of a fixed schema: (`\w+`(?:, `\w+`)*)\.", turn.system_prompt
    )
    return [] if found is None else re.findall(r"`(\w+)`", found[1])


def field_of(turn: Turn) -> str | None:
    """The one field a subagent works on; None when the turn is the arbiter's."""
    names = fields_of(turn)
    assert len(names) < 2, f"a group works on {names}"
    return names[0] if names else None


def report(column, **kwargs):
    """A subagent's final answer."""
    values = dict(recommended_column=column, confidence=0.95, summary="s")
    return [call("FieldReport", **{**values, **kwargs})]


def group_report(**columns):
    """The final answer of a group's subagent: field name to column, or to a dict."""
    reports = []
    for name, column in columns.items():
        values = column if isinstance(column, dict) else {"column": column}
        reports.append({"field_name": name, **report(**values)[0].input})
    return [call("GroupReport", reports=reports)]


def decide(**columns):
    """The arbiter's final answer: field name to column, or to a dict."""
    decisions = []
    for name, column in columns.items():
        values = dict(field_name=name, confidence=0.95, rationale="r")
        values.update(column if isinstance(column, dict) else {"source_column": column})
        decisions.append(values)
    return [call("AgentAnswer", decisions=decisions)]


def read_all(turn: Turn):
    """Read every analysis.json the prompt lists."""
    paths = re.findall(r"`(fields/\w+/analysis\.json)`", turn.user_text)
    return [call("read_files", paths=list(dict.fromkeys(paths)))]
