"""
Dossier: the folder of files through which the field subagents hand their work
to the arbiter. Subagents write, the arbiter reads, and there is no other
channel between them. The layout and its rules are in
``docs/02-dossier-protocol.md``.

Entry point: :class:`Dossier`. A subagent writes through a :class:`FieldWriter`;
the arbiter reads through a :class:`ReadingDesk`.
"""

from __future__ import annotations

import datetime
import enum
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import typing as T
from pathlib import Path

from pydantic import BaseModel, Field, field_validator
from strands import tool
from strands.hooks import BeforeModelCallEvent

from .agent import DecisionIssueKind, Reason, none_to_list, none_to_text
from .candidates import (
    CandidateEvidence,
    ColumnComparison,
    MappingContext,
    RankingConfig,
    compare_columns,
    compute_evidence,
)
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import AgentRun
from .read_table import RawTable

#: Most notes one subagent may write.
MAX_NOTES = 10
#: Longest note, in characters.
MAX_NOTE_CHARS = 8_000
#: Most characters of one file returned by one read.
MAX_READ_CHARS = 20_000
#: Most characters returned by one ``read_files`` call, ``analysis.json`` aside.
MAX_READ_TOTAL = 80_000
#: Columns measured in ``evidence.json``.
MAX_EVIDENCE_COLUMNS = 10
#: Columns compared pairwise in ``evidence.json``.
MAX_COMPARED_COLUMNS = 4

_NOTE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,59}\.md")
#: Files the arbiter has no use for: they repeat analysis.json, or are about cost.
_NOT_INDEXED = {"analysis.md", "run.json"}

#: How well a subagent thinks a column fits its field.
Fit = T.Literal["strong", "possible", "weak", "rejected"]


class ColumnAssessment(BaseModel):
    """
    A subagent's opinion on one source column.
    """

    # fmt: off
    column: str = Field(description="Exact source column name.")
    fit: Fit = Field(description="strong: could well be the field; possible: plausible but less likely; weak: only the type fits; rejected: it means something else.")
    reason: Reason = Field(description="One or two sentences with the evidence: name, values, tool counts.")
    # fmt: on


class FieldReport(BaseModel):
    """
    A subagent's answer for its one target field.
    """

    # fmt: off
    recommended_column: str | None = Field(default=None, description="Exact name of the source column that holds the field, or null when none does.")
    confidence: float = Field(ge=0.0, le=1.0, description="How sure you are of this answer, 0 to 1.")
    summary: Reason = Field(description="Why this answer, in a few sentences, citing the evidence.")
    assessments: list[ColumnAssessment] = Field(default_factory=list, description="Every column you seriously considered, best first, including the recommended one and any fallback the arbiter could use.")
    issue_kind: DecisionIssueKind = Field(default="none", description="none when the field is decided, otherwise the kind of problem.")
    issue_candidates: list[str] = Field(default_factory=list, description="Source columns involved in the problem.")
    suggestion: str = Field(default="", description="For a problem: what the data provider should change in the file.")
    message_to_arbiter: str = Field(default="", description="Anything the arbiter should weigh across fields, such as a column another field may also want.")
    # fmt: on

    _lists = field_validator("assessments", "issue_candidates", mode="before")(
        none_to_list
    )
    _texts = field_validator("suggestion", "message_to_arbiter", mode="before")(
        none_to_text
    )

    def clipped(self) -> FieldReport:
        """
        A copy whose texts and lists are short enough for the arbiter to read
        every report whole.
        """
        assessments = [
            a.model_copy(update={"reason": a.reason[:600]})
            for a in self.assessments[:15]
        ]
        return self.model_copy(
            update={
                "summary": self.summary[:2_000],
                "assessments": assessments,
                "issue_candidates": self.issue_candidates[:15],
                "suggestion": self.suggestion[:1_000],
                "message_to_arbiter": self.message_to_arbiter[:1_500],
            }
        )


class GroupFieldReport(FieldReport):
    """
    A subagent's answer for one field of its group.
    """

    # fmt: off
    field_name: str = Field(description="The target field this report is about.")
    # fmt: on


class GroupReport(BaseModel):
    """
    The answer of a subagent that studies several related fields.
    """

    # fmt: off
    reports: list[GroupFieldReport] = Field(description="Exactly one report per target field of your group.")
    # fmt: on


class FieldAnalysis(BaseModel):
    """
    The content of ``analysis.json``.
    """

    # fmt: off
    field_name: str = Field()  #: The target field.
    group: str | None = Field(default=None)  #: The group it was studied in; None when it had a subagent of its own.
    status: T.Literal["ok", "failed"] = Field()  #: failed when the subagent ended without a usable answer.
    error: str | None = Field(default=None)  #: Why it failed.
    report: FieldReport | None = Field(default=None)  #: The answer; None when it failed.
    # fmt: on


class FieldEvidence(BaseModel):
    """
    The content of ``evidence.json``: what code measured, for checking what the
    subagent says.
    """

    # fmt: off
    field_name: str = Field()  #: The target field.
    columns: list[CandidateEvidence] = Field(default_factory=list)  #: Measurements of the columns the subagent named and of code's own shortlist.
    comparisons: list[ColumnComparison] = Field(default_factory=list)  #: Row-by-row comparisons of the leading columns.
    unknown_columns: list[str] = Field(default_factory=list)  #: Columns the subagent named that the file does not have.
    # fmt: on


def named_columns(report: FieldReport | None) -> list[str]:
    """
    Every column a report names, most relevant first, without repeats.
    """
    if report is None:
        return []
    columns = [report.recommended_column, *report.issue_candidates]
    columns += [a.column for a in report.assessments]
    return list(dict.fromkeys(column for column in columns if column))


def measure_evidence(
    spec: FieldSpec,
    raw_table: RawTable,
    context: MappingContext,
    report: FieldReport | None,
    ranking_config: RankingConfig,
) -> FieldEvidence:
    """
    Measure the columns a report names, then those on code's own shortlist.
    """
    named = named_columns(report)
    known = [column for column in named if column in raw_table.columns]
    for field in context.fields:
        if field.field_name == spec.field_name:
            known += [c.column for c in field.candidates if c.column not in known]
    known = known[:MAX_EVIDENCE_COLUMNS]
    threshold = ranking_config.fuzzy_threshold_for(spec)
    compared = known[:MAX_COMPARED_COLUMNS]
    return FieldEvidence(
        field_name=spec.field_name,
        columns=[compute_evidence(spec, raw_table, c, threshold) for c in known],
        comparisons=[
            compare_columns(spec, raw_table, a, b)
            for index, a in enumerate(compared)
            for b in compared[index + 1 :]
        ],
        unknown_columns=[c for c in named if c not in raw_table.columns],
    )


def write_text(path: Path, text: str) -> None:
    """
    Write a file in one step: readers see the old content or the new, never half.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def file_sha256(path: Path) -> str:
    """
    What identifies the content of a file.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: T.Any) -> None:
    """
    Write a pydantic model, or plain data, as indented JSON.
    """
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, default=str))


def write_jsonl(path: Path, rows: list[dict[str, T.Any]]) -> None:
    """
    Write one JSON object per line.
    """
    lines = [json.dumps(row, ensure_ascii=False, default=str) for row in rows]
    write_text(path, "".join(f"{line}\n" for line in lines))


def analysis_markdown(analysis: FieldAnalysis) -> str:
    """
    ``analysis.md``: an analysis for people.
    """
    lines = [f"# `{analysis.field_name}`", ""]
    if analysis.group is not None:
        lines += [f"Studied in the group `{analysis.group}`.", ""]
    report = analysis.report
    if report is None:
        return "\n".join([*lines, f"The subagent failed: {analysis.error}", ""])
    column = "no column"
    if report.recommended_column is not None:
        column = f"`{report.recommended_column}`"
    lines += [f"**{column}**, confidence {report.confidence:.2f}", "", report.summary]
    if report.issue_kind != "none":
        lines += ["", f"**Problem: {report.issue_kind}**", "", report.suggestion]
    if report.assessments:
        lines += ["", "## Columns considered", ""]
        lines += [f"- `{a.column}` ({a.fit}): {a.reason}" for a in report.assessments]
    if report.message_to_arbiter:
        lines += ["", "## To the arbiter", "", report.message_to_arbiter]
    return "\n".join([*lines, ""])


class FieldWriter:
    """
    Writes the files of one subagent during one attempt. Once closed it refuses
    to write, so an abandoned attempt cannot add files later.

    :param folder: the subagent's own folder, for its notes and tool calls.
    :param field_folders: the folder of each field it studies. For a subagent
        with a single field, that is its own folder.
    """

    def __init__(self, folder: Path, field_folders: dict[str, Path]):
        self.folder = folder
        self.field_folders = field_folders
        self._lock = threading.Lock()
        self._closed = False

    @tool
    def write_note(self, filename: str, content: str) -> dict[str, T.Any]:
        """
        Save a Markdown note in your folder, for the arbiter and for people.
        Writing to the same file name again replaces the note.

        :param filename: lowercase letters, digits, "-" and "_", ending in .md,
            such as "date-columns.md".
        :param content: the note, at most 8000 characters.
        """
        if _NOTE_NAME.fullmatch(filename) is None:
            return {
                "error": 'use a plain file name such as "findings.md": lowercase letters, digits, "-" and "_"'
            }
        if len(content) > MAX_NOTE_CHARS:
            return {
                "error": f"{len(content)} characters; the limit is {MAX_NOTE_CHARS}"
            }
        path = self.folder / "notes" / filename
        # Tool calls of one turn run in parallel, so count and write under a lock.
        with self._lock:
            if self._closed:
                return {"error": "this analysis is finished"}
            existing = list(path.parent.glob("*.md"))
            if path not in existing and len(existing) >= MAX_NOTES:
                return {"error": f"at most {MAX_NOTES} notes; replace one instead"}
            write_text(path, content)
        return {"written": f"notes/{filename}", "characters": len(content)}

    def read_notes(self) -> dict[str, str]:
        """
        The notes written so far, by file name.
        """
        with self._lock:
            return {
                path.name: path.read_text(encoding="utf-8")
                for path in sorted((self.folder / "notes").glob("*.md"))
            }

    def finish(
        self,
        findings: list[tuple[FieldAnalysis, FieldEvidence]],
        tool_calls: list[dict[str, T.Any]],
        run: AgentRun,
    ) -> None:
        """
        Write the files that close an attempt, then refuse further notes.

        :param findings: the analysis and the evidence of every field studied.
        """
        with self._lock:
            self._closed = True
            write_jsonl(self.folder / "tool_calls.jsonl", tool_calls)
            write_json(self.folder / "run.json", run)
            for analysis, evidence in findings:
                folder = self.field_folders[analysis.field_name]
                write_json(folder / "evidence.json", evidence)
                write_text(folder / "analysis.md", analysis_markdown(analysis))
                write_json(folder / "analysis.json", analysis)

    def abandon(self) -> None:
        """
        Give up this attempt: refuse further notes and delete its files.
        """
        with self._lock:
            self._closed = True
            for folder in {self.folder, *self.field_folders.values()}:
                shutil.rmtree(folder, ignore_errors=True)


def make_run_id(
    source_path: str | Path,
    now: datetime.datetime | None = None,
    *,
    in_memory: bool = False,
) -> str:
    """
    ``<UTC time>-<source file name>-<random suffix>``. The name of a table in
    memory is used whole, as it has no suffix: ``orders.week42`` keeps its week.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    name = Path(source_path).name if in_memory else Path(source_path).stem
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    parts = [now.strftime("%Y%m%dT%H%M%SZ"), slug, secrets.token_hex(3)]
    return "-".join(part for part in parts if part)


class Dossier:
    """
    The folder of one run.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)

    @classmethod
    def create(
        cls,
        runs_dir: str | Path,
        field_def_enum: type[enum.Enum],
        raw_table: RawTable,
        context: MappingContext,
        run_id: str | None = None,
    ) -> Dossier:
        """
        Make a new run folder and write what every agent starts from.

        :raises FileExistsError: if the run folder already exists; files of an
            earlier run must never pass for this one's.
        """
        root = Path(runs_dir) / (
            run_id or make_run_id(raw_table.source_path, in_memory=raw_table.in_memory)
        )
        root.mkdir(parents=True, exist_ok=False)
        specs = list(iter_field_specs(field_def_enum))
        source = Path(raw_table.source_path)
        manifest = {
            "run_id": root.name,
            "source_name": source.name,
            "source_sha256": raw_table.content_sha256 or file_sha256(source),
            "n_rows": raw_table.n_rows,
            "columns": raw_table.columns,
            "fields": [spec.field_name for spec in specs],
        }
        write_json(root / "manifest.json", manifest)
        schema = "\n\n".join(spec.render_for_agent() for spec in specs)
        write_text(root / "context" / "schema.md", f"# Target fields\n\n{schema}\n")
        write_json(root / "context" / "mapping_context.json", context)
        return cls(root)

    @property
    def arbitration(self) -> Path:
        """
        Folder of the arbiter's files.
        """
        return self.root / "arbitration"

    def field_folder(self, field_name: str) -> Path:
        """
        Folder of one target field.
        """
        return self.root / "fields" / field_name

    def open_field(self, field_name: str) -> FieldWriter:
        """
        Start one attempt at a field, with an empty folder.
        """
        return self._open(self.field_folder(field_name), [field_name])

    def open_group(self, group: str, field_names: list[str]) -> FieldWriter:
        """
        Start one attempt at a group of fields. Its notes and tool calls go to a
        folder of the group, what it says about each field to the field's own.
        """
        return self._open(self.root / "groups" / group, field_names)

    def _open(self, folder: Path, field_names: list[str]) -> FieldWriter:
        field_folders = {name: self.field_folder(name) for name in field_names}
        for each in {folder, *field_folders.values()}:
            if each.exists():
                shutil.rmtree(each)
            each.mkdir(parents=True)
        return FieldWriter(folder, field_folders)

    def read_analysis(self, field_name: str) -> FieldAnalysis:
        """
        One subagent's analysis, from disk. A missing or damaged file reads as
        a failed analysis.
        """
        path = self.field_folder(field_name) / "analysis.json"
        try:
            analysis = FieldAnalysis.model_validate_json(path.read_bytes())
        except (OSError, ValueError) as e:
            return FieldAnalysis(
                field_name=field_name,
                status="failed",
                error=f"no readable analysis.json: {type(e).__name__}",
            )
        return analysis

    def index(self) -> dict[str, str]:
        """
        Path and content of every file the arbiter may read: regular files
        under ``context/``, ``fields/`` and ``groups/``, by their path in the run
        folder.
        """
        files = {}
        for top in ("context", "fields", "groups"):
            for path in sorted((self.root / top).rglob("*")):
                hidden = path.name.startswith(".") or path.name in _NOT_INDEXED
                if path.is_symlink() or not path.is_file() or hidden:
                    continue
                name = path.relative_to(self.root).as_posix()
                files[name] = path.read_text(encoding="utf-8")
        return files


def written_by(path: str) -> str:
    """
    Who wrote a dossier file: "agent" for claims, "code" for measured facts.
    """
    # By position: a target field may itself be called "notes".
    parts = path.split("/")
    if parts[0] in ("fields", "groups") and len(parts) > 2:
        if parts[2] == "notes" and parts[3:]:
            return "agent"
        if parts[0] == "fields" and parts[2:] == ["analysis.json"]:
            return "agent"
    return "code"


class ReadingDesk:
    """
    The arbiter's access to a dossier: a fixed index of files, and a record of
    which ones were in front of it when it decided.

    :param files: path to content, from :meth:`Dossier.index`.
    :param required: paths the arbiter must have read before it answers.
    """

    def __init__(self, files: dict[str, str], required: list[str]):
        self.files = files
        self.required = required
        self.in_view: set[str] = set()

    @tool
    def list_files(self) -> dict[str, T.Any]:
        """
        List every file the subagents and the deterministic code left for you,
        with who wrote it and its length in characters.
        """
        return {
            "files": [
                {"path": path, "written_by": written_by(path), "characters": len(text)}
                for path, text in self.files.items()
            ]
        }

    @tool
    def read_files(self, paths: list[str], offset: int = 0) -> dict[str, T.Any]:
        """
        Read one or more files. Read several at once. "written_by" tells
        claims (agent) from measured facts (code). When "complete" is false,
        call again with the offset given in "next_offset".

        :param paths: paths exactly as list_files gives them.
        :param offset: character to start from, for the rest of a long file.
        """
        results = []
        budget = MAX_READ_TOTAL
        for path in dict.fromkeys(paths):
            if path not in self.files:
                results.append({"path": path, "error": "no such file; see list_files"})
                continue
            text = self.files[path]
            start = max(0, offset)
            # Required files are short by construction and always come whole.
            room = len(text)
            if path not in self.required:
                room = min(MAX_READ_CHARS, budget)
                budget -= min(room, max(0, len(text) - start))
            content = text[start : start + room]
            entry = {
                "path": path,
                "written_by": written_by(path),
                "complete": start == 0 and len(content) == len(text),
                "content": content,
            }
            if start + room < len(text):
                entry["next_offset"] = start + room
            results.append(entry)
        return {"files": results}

    def tools(self) -> list[T.Any]:
        """
        The tools to pass to the arbiter.
        """
        return [self.list_files, self.read_files]

    def look(self, event: BeforeModelCallEvent) -> None:
        """
        Strands hook: note which files the model is about to see in full.

        A read counts only here. Counting the tool call itself would accept a
        model that reads and answers in the same turn, before it has seen
        anything.
        """
        seen = set()
        for message in event.agent.messages:
            for block in message["content"]:
                for item in block.get("toolResult", {}).get("content", []):
                    seen |= self._complete_files(item)
        self.in_view = seen

    def _complete_files(self, item: dict[str, T.Any]) -> set[str]:
        data = item.get("json")
        if data is None:
            try:
                data = json.loads(item.get("text", ""))
            except ValueError:
                return set()
        entries = data.get("files") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return set()
        return {
            entry["path"]
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("path") in self.files
            and entry.get("content") == self.files[entry["path"]]
        }

    def unread(self) -> list[str]:
        """
        Required files that were not in view at the last model call.
        """
        return [path for path in self.required if path not in self.in_view]
