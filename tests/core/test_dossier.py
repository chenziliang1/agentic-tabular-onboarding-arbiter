import datetime
import json
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from onboarding_arbiter.core.candidates import RankingConfig, build_mapping_context
from onboarding_arbiter.core.dossier import (
    MAX_NOTE_CHARS,
    MAX_NOTES,
    MAX_READ_CHARS,
    ColumnAssessment,
    Dossier,
    FieldAnalysis,
    FieldEvidence,
    FieldReport,
    GroupReport,
    ReadingDesk,
    make_run_id,
    measure_evidence,
    write_text,
    written_by,
)
from onboarding_arbiter.core.mapping_plan import AgentRun
from onboarding_arbiter.core.parsers import DateParser
from tests.fixtures import (
    make_fields,
    order_date_spec,
    order_id_spec,
    write_table,
)

FIELDS = make_fields(order_id_spec(), order_date_spec())
TABLE = (
    "ID\tDate 1\tDate 2\tCity\n"
    "A1\t2026-10-01\t2026-10-02\tRome\n"
    "A2\t2026-10-05\t2026-10-04\tOslo\n"
)


def report(column="Date 1", **kwargs) -> FieldReport:
    values = dict(recommended_column=column, confidence=0.9, summary="because")
    return FieldReport(**{**values, **kwargs})


@pytest.fixture
def raw_table(tmp_path):
    return write_table(tmp_path, TABLE, name="Sales 2026.tsv")


@pytest.fixture
def dossier(tmp_path, raw_table):
    context = build_mapping_context(FIELDS, raw_table)
    return Dossier.create(tmp_path / "runs", FIELDS, raw_table, context)


def finish(writer, analysis):
    evidence = FieldEvidence(field_name=analysis.field_name)
    writer.finish([(analysis, evidence)], [{"tool": "run_sql"}], AgentRun(name="x"))


class TestCreate:
    def test_layout(self, dossier):
        manifest = json.loads((dossier.root / "manifest.json").read_text())
        assert manifest["source_name"] == "Sales 2026.tsv"
        assert manifest["fields"] == ["order_id", "order_date"]
        assert len(manifest["source_sha256"]) == 64
        assert "order_date" in (dossier.root / "context/schema.md").read_text()
        assert (dossier.root / "context/mapping_context.json").exists()

    def test_never_reuses_a_folder(self, tmp_path, raw_table):
        context = build_mapping_context(FIELDS, raw_table)
        Dossier.create(tmp_path, FIELDS, raw_table, context, run_id="one")
        with pytest.raises(FileExistsError):
            Dossier.create(tmp_path, FIELDS, raw_table, context, run_id="one")

    def test_run_id(self):
        now = datetime.datetime(2026, 12, 16, 8, 30, tzinfo=datetime.timezone.utc)
        run_id = make_run_id("/x/Sales (Oct).tsv", now)
        assert run_id.startswith("20261216T083000Z-sales-oct-")
        assert make_run_id("/x/销售.tsv", now) != make_run_id("/x/销售.tsv", now)


class TestFieldWriter:
    def test_write_and_replace_note(self, dossier):
        writer = dossier.open_field("order_id")
        assert writer.write_note(filename="a.md", content="one")["written"] == (
            "notes/a.md"
        )
        writer.write_note(filename="a.md", content="two")
        note = dossier.root / "fields/order_id/notes/a.md"
        assert note.read_text() == "two"

    @pytest.mark.parametrize(
        "filename",
        ["../x.md", "a/b.md", "/tmp/a.md", "A.md", ".a.md", "a.txt", "a.md\n", ""],
    )
    def test_bad_names(self, dossier, filename):
        before = sorted(dossier.root.rglob("*"))
        writer = dossier.open_field("order_id")
        assert "error" in writer.write_note(filename=filename, content="x")
        after = set(dossier.root.rglob("*")) - set(before)
        assert after == {dossier.field_folder("order_id")} | (
            {dossier.root / "fields"} - set(before)
        )

    def test_limits(self, dossier):
        writer = dossier.open_field("order_id")
        long = "x" * (MAX_NOTE_CHARS + 1)
        assert "limit" in writer.write_note(filename="a.md", content=long)["error"]

        # Strands runs the tool calls of one turn in parallel.
        with ThreadPoolExecutor(16) as pool:
            results = list(
                pool.map(
                    lambda n: writer.write_note(filename=f"n{n}.md", content="x"),
                    range(40),
                )
            )
        assert sum("written" in r for r in results) == MAX_NOTES
        assert "written" in writer.write_note(
            filename=next(writer.folder.glob("notes/*.md")).name, content="y"
        )

    def test_same_note_from_many_threads(self, dossier):
        writer = dossier.open_field("order_id")
        with ThreadPoolExecutor(16) as pool:
            results = list(
                pool.map(
                    lambda n: writer.write_note(filename="a.md", content=str(n)),
                    range(50),
                )
            )
        assert all("written" in r for r in results)
        assert [p.name for p in (writer.folder / "notes").iterdir()] == ["a.md"]

    def test_finish(self, dossier):
        writer = dossier.open_field("order_date")
        writer.write_note(filename="a.md", content="one")
        analysis = FieldAnalysis(
            field_name="order_date",
            status="ok",
            report=report(
                issue_kind="ambiguous",
                suggestion="rename",
                assessments=[
                    ColumnAssessment(column="Date 2", fit="possible", reason="why not")
                ],
                message_to_arbiter="look at both",
            ),
        )
        finish(writer, analysis)
        names = sorted(p.name for p in writer.folder.iterdir())
        assert names == [
            "analysis.json",
            "analysis.md",
            "evidence.json",
            "notes",
            "run.json",
            "tool_calls.jsonl",
        ]
        assert dossier.read_analysis("order_date") == analysis
        text = (writer.folder / "analysis.md").read_text()
        for part in ("`Date 1`", "ambiguous", "why not", "look at both"):
            assert part in text
        assert "finished" in writer.write_note(filename="b.md", content="x")["error"]

    def test_abandoned_attempt_leaves_nothing(self, dossier):
        first = dossier.open_field("order_id")
        first.write_note(filename="stale.md", content="x")
        first.abandon()
        second = dossier.open_field("order_id")
        assert "error" in first.write_note(filename="late.md", content="x")
        assert list(second.folder.rglob("*")) == []

    def test_reopening_clears_the_folder(self, dossier):
        dossier.open_field("order_id").write_note(filename="stale.md", content="x")
        assert list(dossier.open_field("order_id").folder.rglob("*")) == []


class TestGroup:
    """Notes and tool calls in the group's folder, findings in each field's."""

    def test_layout(self, dossier):
        writer = dossier.open_group("both", ["order_id", "order_date"])
        writer.write_note(filename="a.md", content="one")
        findings = [
            (
                FieldAnalysis(
                    field_name=name, group="both", status="ok", report=report()
                ),
                FieldEvidence(field_name=name),
            )
            for name in ("order_id", "order_date")
        ]
        writer.finish(findings, [], AgentRun(name="x"))
        files = {path: written_by(path) for path in dossier.index()}
        code = ["context/mapping_context.json", "context/schema.md"]
        code += ["groups/both/tool_calls.jsonl"]
        code += [f"fields/{n}/evidence.json" for n in ("order_id", "order_date")]
        agent = [f"fields/{n}/analysis.json" for n in ("order_id", "order_date")]
        agent += ["groups/both/notes/a.md"]
        assert files == dict.fromkeys(code, "code") | dict.fromkeys(agent, "agent")
        assert dossier.read_analysis("order_date").group == "both"
        text = (dossier.field_folder("order_id") / "analysis.md").read_text()
        assert "group `both`" in text

    def test_abandoned_attempt_leaves_nothing(self, dossier):
        names = ["order_id", "order_date"]
        first = dossier.open_group("both", names)
        first.write_note(filename="stale.md", content="x")
        write_text(dossier.field_folder("order_id") / "analysis.json", "{}")
        first.abandon()
        assert "error" in first.write_note(filename="late.md", content="x")
        assert not (dossier.root / "groups/both").exists()
        assert not dossier.field_folder("order_id").exists()


def test_unusable_analysis_reads_as_failed(dossier):
    assert dossier.read_analysis("order_id").status == "failed"
    writer = dossier.open_field("order_id")
    write_text(writer.folder / "analysis.json", "{")
    assert dossier.read_analysis("order_id").status == "failed"


def test_failed_analysis_markdown(dossier):
    writer = dossier.open_field("order_id")
    finish(
        writer,
        FieldAnalysis(field_name="order_id", status="failed", error="boom \ud800"),
    )
    assert "boom" in (writer.folder / "analysis.md").read_text()


def test_write_text_leaves_no_temporary_file(tmp_path):
    with pytest.raises(TypeError):
        write_text(tmp_path / "a.md", 5)
    assert list(tmp_path.iterdir()) == []


def test_measure_evidence(raw_table):
    context = build_mapping_context(FIELDS, raw_table)
    spec = FIELDS.order_date.value
    named = report(
        "Date 2",
        issue_candidates=["Date 1", "Ghost"],
        assessments=[ColumnAssessment(column="City", fit="rejected", reason="r")],
    )
    evidence = measure_evidence(spec, raw_table, context, named, RankingConfig())
    assert [c.column for c in evidence.columns] == ["Date 2", "Date 1", "City"]
    assert evidence.unknown_columns == ["Ghost"]
    assert evidence.comparisons[0].counts["a_less_than_b"] == 1
    # Without a report, code's own shortlist is measured.
    evidence = measure_evidence(spec, raw_table, context, None, RankingConfig())
    assert [c.column for c in evidence.columns] == ["Date 1", "Date 2"]


def test_files_say_how_values_were_read(tmp_path):
    """Converted values are named in the files; values used as written are not."""
    table = write_table(
        tmp_path, "ID\tDate 1\tDate 2\nA1\t2026-10-01\t10/01/2026\n", name="a.tsv"
    )
    fields = make_fields(
        order_id_spec(),
        order_date_spec(parser=DateParser(formats=("%Y-%m-%d", "%m/%d/%Y"))),
    )
    context = build_mapping_context(fields, table)
    dossier = Dossier.create(tmp_path / "runs", fields, table, context)
    saved = json.loads((dossier.root / "context/mapping_context.json").read_text())
    dates = {f["field_name"]: f for f in saved["fields"]}["order_date"]
    converted = {c["column"]: c.get("converted") for c in dates["candidates"]}
    assert converted == {"Date 1": None, "Date 2": "all: written as MM/DD/YYYY (1)"}
    writer = dossier.open_field("order_date")
    spec = fields.order_date.value
    evidence = measure_evidence(spec, table, context, None, RankingConfig())
    finish_with = FieldAnalysis(field_name="order_date", status="ok", report=report())
    writer.finish([(finish_with, evidence)], [], AgentRun(name="x"))
    written = json.loads((writer.folder / "evidence.json").read_text())
    assert [c.get("converted") for c in written["columns"]] == [
        None,
        "all: written as MM/DD/YYYY (1)",
    ]


@pytest.mark.parametrize("blank", ["", "  ", "\n"])
def test_every_report_carries_a_reason(blank):
    with pytest.raises(ValidationError, match="summary"):
        report(summary=blank)
    with pytest.raises(ValidationError, match="reason"):
        ColumnAssessment(column="City", fit="rejected", reason=blank)
    with pytest.raises(ValidationError, match="summary"):
        GroupReport.model_validate(
            {"reports": [{"field_name": "f", "confidence": 0.5, "summary": blank}]}
        )


def test_clipped_report_always_fits_one_read():
    long = "字" * 50_000
    big = report(
        summary=long,
        suggestion=long,
        message_to_arbiter=long,
        issue_candidates=["c"] * 100,
        assessments=[ColumnAssessment(column="c", fit="weak", reason=long)] * 100,
    ).clipped()
    assert len(big.model_dump_json()) < MAX_READ_CHARS


def test_written_by_goes_by_position():
    """A target field may itself be called "notes"."""
    agent = ["analysis.json", "notes/x.md", "notes/analysis.json"]
    code = ["evidence.json", "tool_calls.jsonl"]
    for field in ("notes", "note"):
        assert {written_by(f"fields/{field}/{name}") for name in agent} == {"agent"}
        assert {written_by(f"fields/{field}/{name}") for name in code} == {"code"}
    assert written_by("context/schema.md") == "code"
    assert written_by("groups/notes/notes/x.md") == "agent"
    assert written_by("groups/notes/tool_calls.jsonl") == "code"
    assert written_by("groups/notes/analysis.json") == "code"  # no such file


class TestReadingDesk:
    @pytest.fixture
    def desk(self, dossier):
        writer = dossier.open_field("order_id")
        writer.write_note(filename="a.md", content="note")
        analysis = FieldAnalysis(field_name="order_id", status="ok", report=report())
        finish(writer, analysis)
        (dossier.root / "fields" / "link.md").symlink_to(dossier.root / "manifest.json")
        files = dossier.index()
        files["fields/order_id/long.txt"] = "x" * (MAX_READ_CHARS + 5)
        return ReadingDesk(files, ["fields/order_id/analysis.json"])

    def test_list(self, desk):
        files = {f["path"]: f["written_by"] for f in desk.list_files()["files"]}
        assert files == {
            "context/mapping_context.json": "code",
            "context/schema.md": "code",
            "fields/order_id/analysis.json": "agent",
            "fields/order_id/evidence.json": "code",
            "fields/order_id/notes/a.md": "agent",
            "fields/order_id/tool_calls.jsonl": "code",
            "fields/order_id/long.txt": "code",
        }

    @pytest.mark.parametrize(
        "path",
        [
            "manifest.json",
            "../secret",
            "fields/ORDER_ID/analysis.json",
            "fields/../manifest.json",
            "fields/link.md",
            "fields/order_id/run.json",
        ],
    )
    def test_only_indexed_paths(self, desk, path):
        assert "error" in desk.read_files(paths=[path])["files"][0]

    def test_long_file_in_parts(self, desk):
        path = "fields/order_id/long.txt"
        first = desk.read_files(paths=[path])["files"][0]
        assert (first["complete"], len(first["content"])) == (False, MAX_READ_CHARS)
        rest = desk.read_files(paths=[path], offset=first["next_offset"])["files"][0]
        assert rest["content"] == "xxxxx"
        assert rest["complete"] is False
        assert "next_offset" not in rest

    def test_total_is_bounded_but_required_files_come_whole(self, desk):
        for n in range(6):
            desk.files[f"fields/{n}.txt"] = "x" * MAX_READ_CHARS
        paths = [f"fields/{n}.txt" for n in range(6)] + desk.required
        results = desk.read_files(paths=paths)["files"]
        assert [r["complete"] for r in results] == [True] * 4 + [False] * 2 + [True]
        assert results[4]["next_offset"] == 0

    def test_read_counts_only_once_it_is_in_view(self, desk):
        def look(*items):
            content = [{"toolResult": {"content": [item]}} for item in items]
            agent = types.SimpleNamespace(
                messages=[{"role": "user", "content": [{"text": "go"}, *content]}]
            )
            desk.look(types.SimpleNamespace(agent=agent))

        required = desk.required[0]
        result = desk.read_files(paths=[required])
        assert desk.unread() == [required]  # read, but not seen by the model yet
        look({"text": json.dumps(result)})
        assert desk.unread() == []
        look({"json": result})
        assert desk.unread() == []
        # A trimmed or forged result does not count, nor does anything unrelated.
        result["files"][0]["content"] = result["files"][0]["content"][:200]
        look({"text": json.dumps(result)}, {"text": "plain"}, {"text": "[1]"})
        assert desk.unread() == [required]
        look({"text": json.dumps({"files": ["x", {"path": "ghost"}]})})
        assert desk.unread() == [required]
