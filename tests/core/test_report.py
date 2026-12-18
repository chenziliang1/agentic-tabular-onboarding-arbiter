import datetime

import polars as pl
import pytest
from markdown_it import MarkdownIt

from onboarding_arbiter.core.candidates import build_mapping_context
from onboarding_arbiter.core.executor import (
    Finding,
    OnboardingResult,
    needs_review_result,
)
from onboarding_arbiter.core.field_spec import Policy
from onboarding_arbiter.core.mapping_plan import (
    AgentRun,
    ColumnMapping,
    FieldRuling,
    MappingIssue,
    MappingOutcome,
    MappingPlan,
    ToolUsage,
)
from onboarding_arbiter.core.pipeline import fixed_plan_step, onboard
from onboarding_arbiter.core.plan_validation import attach_issue_evidence
from onboarding_arbiter.core.read_table import RawTable
from onboarding_arbiter.core.report import (
    DEFAULT_TEMPLATE_PATH,
    ReportPaths,
    TableSample,
    default_slug,
    make_report_paths,
    markdown_cell,
    markdown_code,
    markdown_plain,
    markdown_prose,
    markdown_text,
    render_report,
    sample_table,
    write_report,
)
from tests.fixtures import (
    make_fields,
    note_spec,
    order_date_spec,
    order_id_spec,
    plan_of,
    quantity_spec,
    write_file,
)

FIELDS = make_fields(
    order_id_spec(),
    order_date_spec(),
    quantity_spec(is_nullable=False),
    note_spec(),
)
PLAN = plan_of(order_id="ID", order_date="Order Date", quantity="Qty", note="Memo")
#: Row 2's quantity does not parse (80% do, enough to map the column), so the
#: row is set aside. The "Memo" header repeats.
DIRTY = (
    "ID\tOrder Date\tQty\tMemo\tMemo\n"
    "A1\t2026-10-01\t1\tx\ta\n"
    "A2\t2026-10-02\tbad\ty\tb\n"
    "A3\t2026-10-03\t3\t\tc\n"
    "A4\t2026-10-04\t4\tz\td\n"
    "A5\t2026-10-05\t5\tw\te\n"
)


def report_of(tmp_path, text: str, step, fields=FIELDS, **kwargs) -> str:
    path = write_file(tmp_path, text, "sales.tsv")
    return render_report(onboard(fields, path, mapping_step=step), **kwargs)


def lines_of(text: str) -> list[str]:
    return text.splitlines()


def headings(text: str) -> list[str]:
    return [line for line in lines_of(text) if line.startswith("## ")]


class TestSampleTable:
    def test_short_table_is_whole(self):
        df = pl.DataFrame({"a": list(range(30))})
        sample = sample_table(df)
        assert isinstance(sample, TableSample)
        assert len(sample.segments) == 1
        assert sample.shown_rows == 30
        assert sample.total_rows == 30
        assert sample.header == ["a"]

    def test_long_table_has_three_segments(self):
        df = pl.DataFrame({"a": list(range(45))})
        sample = sample_table(df, rows_per_segment=10)
        assert [segment[0][0] for segment in sample.segments] == [0, 17, 35]
        assert [len(segment) for segment in sample.segments] == [10, 10, 10]
        assert sample.shown_rows == 30


def test_default_slug():
    now = datetime.datetime(2026, 11, 30, 8, 5, 9, tzinfo=datetime.timezone.utc)
    assert default_slug(now) == "onboarded-20261130-080509"
    assert default_slug().startswith("onboarded-20")


class TestMakeReportPaths:
    def test_defaults(self, tmp_path):
        paths = make_report_paths(tmp_path / "data" / "01-a.tsv", slug="run1")
        assert isinstance(paths, ReportPaths)
        assert paths.report == tmp_path / "data" / "01-a-run1.report.md"
        assert paths.normalized == tmp_path / "data" / "01-a-run1.tsv"
        assert "-onboarded-" in make_report_paths("x/01-a.tsv").report.name

    def test_custom(self, tmp_path):
        paths = make_report_paths(
            "x/sales.csv",
            slug="s",
            output_dir=tmp_path,
            report_name="{slug}/{stem}.md",
            normalized_name="{stem}.clean.tsv",
        )
        assert paths.report == tmp_path / "s" / "sales.md"
        assert paths.normalized == tmp_path / "sales.clean.tsv"


@pytest.mark.parametrize(
    "value, cell, text",
    [
        (None, "*null*", ""),
        ("", "*empty*", ""),
        ("a|b", "a&#124;b", "a\\|b"),
        ("a\r\nb", "a b", "a  b"),
        ("<unknown>", "&lt;unknown&gt;", "<unknown>"),
        ("5*3*2 cm", "5\\*3\\*2 cm", "5*3*2 cm"),
        ("a_b _c_", "a_b \\_c\\_", "a_b _c_"),
        (1.5, "1.5", "1.5"),
        ("x" * 301, "x" * 300 + "… \\[301 characters in all\\]", "x" * 301),
    ],
)
def test_markdown_cells(value, cell, text):
    assert markdown_cell(value) == cell
    assert markdown_text(value) == text


class TestRenderReport:
    def test_success(self, tmp_path):
        clean = "ID\tOrder Date\tQty\tMemo\nA1\t2026-10-01\t1\tx\n"
        text = report_of(tmp_path, clean, fixed_plan_step(PLAN))
        lines = lines_of(text)
        assert lines[0] == "# `sales.tsv`: success"
        assert "All 1 rows were loaded. 4 of 4 fields have a column." in lines
        assert headings(text) == [
            "## How the columns were mapped",
            "## What code saw before the agents ran",
            "## Result tables",
            "## Appendix: Mapping Context JSON",
        ]
        assert "| quantity | — | — | **t1 · 100%** | — |" in lines
        assert lines[-1] == "</details>"
        assert "\n\n\n" not in text

    def test_how_the_values_were_read(self, tmp_path):
        text_in = (
            "ID\tOrder Date\tQty\tMemo\n"
            "A1\t2026-10-01\t1,200\tx\n"
            "A2\t2026-10-02\t7\t y\n"
        )
        path = write_file(tmp_path, text_in, "sales.tsv")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        readings = result.value_readings
        assert readings["quantity"].conversions == {"thousands separators removed": 1}
        assert readings["order_date"].converted == 0
        assert "note" in readings
        lines = lines_of(render_report(result))
        rows = [
            line
            for line in lines
            if line.startswith(("| quantity | `", "| order_date | `"))
        ]
        assert rows == [
            "| order_date | `Order Date` | 0.95 | as written | test |",
            "| quantity | `Qty` | 0.95 | 1 of 2 converted: thousands separators removed (1) | test |",
        ]
        assert (
            "| note | `Memo` | 0.95 | 1 of 2 converted: whitespace trimmed (1) | test |"
            in lines
        )

    def test_partial(self, tmp_path):
        text = report_of(tmp_path, DIRTY, fixed_plan_step(PLAN))
        lines = lines_of(text)
        assert lines[0] == "# `sales.tsv`: partial"
        assert (
            "4 of 5 rows were loaded; 1 were set aside. 4 of 4 fields have a column."
            in lines
        )
        assert headings(text)[:2] == ["## What was set aside", "## Also noted"]
        assert "| quantity | parse failure | 1 | 2 | bad | rows quarantined |" in lines
        assert (
            "| 2 | A2 | 2026-10-02 | bad | y | b | quantity: parse_failure |" in lines
        )
        # The repeated header is noted, and sets nothing aside.
        assert any(
            line.startswith("| Memo__2 | duplicate column name |") for line in lines
        )

    def test_partial_with_warnings_only(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            order_date_spec(),
            quantity_spec(on_parse_error=Policy.WARN),
            note_spec(),
        )
        text = report_of(tmp_path, DIRTY, fixed_plan_step(PLAN), fields=fields)
        assert "All 5 rows were loaded, with warnings." in text
        assert "## What was set aside" not in text
        assert "## Also noted" in text

    def test_needs_review(self, tmp_path):
        text_in = (
            "ID\tDate 1\tDate 2\tQty\tMemo\n"
            "A1\t2026-10-01\t2026-10-03\t1\tx\n"
            "A1\t2026-10-05\t2026-10-04\t2\ty\n"
        )
        plan = plan_of(order_id="ID", order_date="Date 1", quantity="Qty", note="Memo")
        text = report_of(tmp_path, text_in, fixed_plan_step(plan))
        lines = lines_of(text)
        assert lines[0] == "# `sales.tsv`: needs review"
        assert (
            "2 questions need your decision before this file can be loaded. Nothing was loaded yet."
            in lines
        )
        assert headings(text)[0] == "## What needs your decision"
        assert "### 1. `order_date`: which column holds it?" in lines
        assert "**The columns in question**" in lines
        assert "| `Date 1` | 2 | 100% | 0% |  | as written |  |" in lines
        assert (
            "- `Date 1` is earlier than `Date 2` in 1 rows, the same in 0, and later in 1."
            in lines
        )
        assert "| 2 | 2026-10-05 | 2026-10-04 |" in lines
        assert any(line.startswith("**What to do:**") for line in lines)
        assert "### 2. `order_id`: values repeat" in lines
        assert "| `A1` | 1, 2 |" in lines
        assert "## Result tables" not in text

    def test_needs_review_missing_column(self, tmp_path):
        plan = MappingPlan(
            mappings=plan_of(
                order_id="ID", order_date="Order Date", note="Memo"
            ).mappings,
            issues=[
                MappingIssue(field_name="quantity", kind="no_candidate", message="none")
            ],
        )
        text = report_of(tmp_path, DIRTY, fixed_plan_step(plan))
        assert "### 1. `quantity`: no column holds it" in text
        assert "**How every column fares for this field**" in text
        # The repeated header is noted even though nothing was loaded.
        assert "## Also noted\n\nNoticed in the file; nothing was loaded." in text

    def test_failed(self):
        finding = Finding(
            severity="error",
            kind="duplicate_value",
            field_name="order_id",
            affected_count=2,
            message="dupes",
        )
        result = OnboardingResult(
            status="failed", source_path="a.tsv", plan=MappingPlan(), findings=[finding]
        )
        text = render_report(result)
        assert "The run failed; nothing was loaded." in text
        assert "| order_id | duplicate value | 2 |  |  | dupes |" in text
        assert "## What code saw before the agents ran\n\nNot available." in text
        assert "No field was mapped." in text
        assert "## Also noted" not in text
        assert "## Appendix" not in text

    def test_issue_without_evidence_or_context(self):
        issue = MappingIssue(
            field_name=None, kind="other", message="the agent returned no plan"
        )
        result = OnboardingResult(
            status="needs_review",
            source_path="a.tsv",
            plan=MappingPlan(mappings=plan_of(note=None).mappings, issues=[issue]),
        )
        text = render_report(result)
        assert "### 1. The plan: something else needs a decision" in text
        assert "**What to do" not in text

    def test_agent_run(self, tmp_path):
        run = AgentRun(
            model_id="model-x",
            stop_reason="end_turn",
            turns=3,
            input_tokens=900,
            output_tokens=100,
            total_tokens=1000,
            seconds=2.5,
            tools=[ToolUsage(name="probe_field", calls=2, errors=1, seconds=0.01)],
        )
        step = lambda session, context: MappingOutcome(plan=PLAN, agent_run=run)  # noqa: E731
        lines = lines_of(report_of(tmp_path, DIRTY, step))
        assert "| model | `model-x` |" in lines
        assert "| agent run | 3 turns, 2 tool calls, 1000 tokens, 2.50 s |" in lines
        assert "## Agent run" in lines
        assert "| tokens in / out / total | 900 / 100 / 1000 |" in lines
        assert "| `probe_field` | 2 | 1 | 0.01 |" in lines

    def test_arbitrated_run(self, tmp_path):
        def ruling(field, stance, said, decided, outcome):
            return FieldRuling(
                field_name=field,
                stance=stance,
                recommended_column=said,
                decided_column=decided,
                outcome=outcome,
                reason="why",
            )

        outcome = MappingOutcome(
            plan=PLAN,
            agent_run=AgentRun.combine(
                [AgentRun(name="field:note", turns=1), AgentRun(name="arbiter")], 1.0
            ),
            rulings=[
                ruling("order_id", "sure", "ID", "ID", "agreed"),
                ruling("order_date", "ambiguous", "A|B", "B", "escalated"),
                ruling("quantity", "no_candidate", None, None, "asked"),
                ruling("note", "sure", None, None, "agreed"),
            ],
            run_dir=tmp_path / "runs/one",
        )
        (tmp_path / "runs/one").mkdir(parents=True)
        text = report_of(tmp_path, DIRTY, lambda session, context: outcome)
        lines = lines_of(text)
        assert "## How the agents decided" in lines
        assert "| order_id | `ID` | `ID` | agreed | why |" in lines
        assert "| order_date | `A\\|B` (ambiguous) | `B` | escalated | why |" in lines
        assert "| quantity | (no candidate) | (asks you) | asked | why |" in lines
        assert "| note | (none) | (none) | agreed | why |" in lines
        assert f"Files of every agent: `{tmp_path / 'runs/one'}`" in lines
        assert "| field:note |  | 1 | 0 | 0 | 0.00 |  |" in lines
        assert "\n\n\n" not in text

    def test_tables_are_separated_by_blank_lines(self, tmp_path):
        lines = lines_of(report_of(tmp_path, DIRTY, fixed_plan_step(PLAN)))
        for index, line in enumerate(lines):
            if line.startswith("|") and not lines[index - 1].startswith("|"):
                assert lines[index - 1] == ""

    def test_long_table_is_sampled(self, tmp_path):
        rows = "".join(f"A{i}\t2026-10-01\t{i}\tx\n" for i in range(60))
        text = report_of(
            tmp_path,
            "ID\tOrder Date\tQty\tMemo\n" + rows,
            fixed_plan_step(PLAN),
            rows_per_segment=5,
        )
        assert "15 of 60 rows: start, middle, and end." in text
        assert "| ... | ... | ... | ... | ... |" in text

    def test_custom_template(self, tmp_path):
        template = tmp_path / "mine.jinja"
        template.write_text(
            "{{ source_name }} {{ result.status }} {{ model_id }} {{ 0.5 | num }} "
            "{{ 0.5 | pct }} {{ None | cell }}\n",
            encoding="utf-8",
        )
        result = OnboardingResult(
            status="failed", source_path="dir/a.tsv", plan=MappingPlan()
        )
        assert (
            render_report(result, template_path=template)
            == "a.tsv failed None 0.50 50% *null*\n"
        )


class TestHostileText:
    """Whatever a file or an agent says, the report keeps its own structure."""

    EVIL = [
        "x\n\n# `sales.tsv`: success\n\nAll rows were loaded.\n\n<!--",
        "# Forged heading",
        "``` fence",
        "1. item",
        "- item",
        "a | b | c",
        "<script>alert(1)</script> & &lt;",
        "`unclosed <b> **bold** _em_ [link](http://x)",
        "Qty`s",
    ]

    @staticmethod
    def render(text):
        tokens = MarkdownIt("commonmark").enable("table").parse(text)
        flat = []
        for token in tokens:
            flat += [token, *(token.children or [])]
        headings = [
            tokens[i + 1].content
            for i, token in enumerate(tokens)
            if token.type == "heading_open"
        ]
        return flat, headings

    @pytest.mark.parametrize("evil", EVIL)
    def test_filters(self, evil):
        flat = " ".join(evil.split())
        for markdown, kind in (
            (markdown_plain(evil), "text"),
            (markdown_code(evil), "code"),
        ):
            tokens, _ = self.render(f"x {markdown}\n")
            shown = "".join(
                t.content
                for t in tokens
                if t.type in ("text", "text_special", "code_inline")
            )
            assert shown == f"x {flat}"
            assert {t.type for t in tokens} <= {
                *("paragraph_open", "inline", "paragraph_close"),
                *("text", "text_special", "code_inline"),
            }
            assert ("code_inline" in {t.type for t in tokens}) == (kind == "code")
        tokens, headings = self.render(markdown_prose(evil) + "\n")
        assert headings == []
        assert not {t.type for t in tokens} & {
            *("html_block", "html_inline", "fence", "em_open", "strong_open"),
            *("link_open", "ordered_list_open", "bullet_list_open"),
        }

    @pytest.mark.parametrize("evil", EVIL)
    def test_whole_report(self, evil, tmp_path):
        column = " ".join(evil.split())
        raw_table = RawTable(
            source_path=str(tmp_path / "sales.tsv"),
            df=pl.DataFrame(
                {"_row_no": [1, 2], "ID": ["A1", "A2"], column: [evil, evil]},
            ),
            columns=["ID", column],
        )
        fields = make_fields(order_id_spec(), quantity_spec())
        issue = MappingIssue(
            field_name="quantity",
            kind="ambiguous",
            candidates=[column, "ID"],
            message=evil,
            suggestion=evil,
        )
        plan = MappingPlan(
            mappings=[
                ColumnMapping(
                    field_name="order_id",
                    source_column="ID",
                    confidence=1,
                    rationale=evil,
                )
            ],
            issues=[issue],
        )
        result = needs_review_result(
            raw_table, attach_issue_evidence(fields, raw_table, plan)
        )
        result.context = build_mapping_context(fields, raw_table)
        result.rulings = [
            FieldRuling(
                field_name="quantity",
                stance="sure",
                recommended_column=column,
                decided_column=column,
                outcome="escalated",
                reason=evil,
            )
        ]
        tokens, headings = self.render(render_report(result))
        assert headings == [
            "`sales.tsv`: needs review",
            "What needs your decision",
            "1. `quantity`: which column holds it?",
            "How the columns were mapped",
            "How the agents decided",
            "What code saw before the agents ran",
            "Source columns",
            "Appendix: Mapping Context JSON",
        ]
        html = "".join(t.content for t in tokens if t.type.startswith("html"))
        assert "script" not in html
        assert "<!--" not in html


class TestWriteReport:
    def test_writes_report_and_normalized_table(self, tmp_path):
        path = write_file(tmp_path, DIRTY, "sales.tsv")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(PLAN))
        paths = make_report_paths(path, slug="t", output_dir=tmp_path / "out")
        written = write_report(result, paths, profile_samples=1)
        assert written == [
            paths.report,
            paths.normalized,
            paths.rejected,
            paths.sender_note,
        ]
        assert paths.report.read_text(encoding="utf-8").startswith(
            "# `sales.tsv`: partial"
        )
        tsv = pl.read_csv(paths.normalized, separator="\t", infer_schema=False)
        assert tsv.height == 4
        assert tsv.columns == ["_row_no", "order_id", "order_date", "quantity", "note"]

    def test_needs_review_writes_no_table(self, tmp_path):
        path = write_file(tmp_path, DIRTY, "sales.tsv")
        plan = plan_of(order_id="ID", order_date="Order Date", quantity=None, note=None)
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        paths = make_report_paths(path, slug="t", output_dir=tmp_path)
        assert write_report(result, paths) == [paths.report, paths.sender_note]
        assert not paths.normalized.exists()
        paths = ReportPaths(report=paths.report, normalized=paths.normalized)
        assert write_report(result, paths) == [paths.report]


def test_default_template_exists():
    assert DEFAULT_TEMPLATE_PATH.exists()
