"""
Each test is one way an arbiter could get a wrong mapping past plan validation,
or one way a nervous subagent could block a good file.
"""

import itertools
import random

import pytest

from onboarding_arbiter.core.dossier import (
    ColumnAssessment,
    FieldAnalysis,
    FieldReport,
)
from onboarding_arbiter.core.gate import apply_gate
from onboarding_arbiter.core.mapping_plan import MappingIssue, MappingPlan
from onboarding_arbiter.core.parsers import BoolParser
from onboarding_arbiter.core.plan_validation import ValidationConfig
from tests.fixtures import (
    make_fields,
    mapping,
    note_spec,
    order_date_spec,
    order_id_spec,
    quantity_spec,
    ship_date_spec,
    write_table,
)

FIELDS = make_fields(order_id_spec(), order_date_spec(), quantity_spec(), note_spec())
#: Order Date is an exact name. Placed and Sent are dates with no name match.
TABLE = (
    "ID\tOrder Date\tPlaced\tSent\tQty\tPacks\tRemark\tBroken\n"
    "A1\t2026-10-01\t2026-10-01\t2026-10-02\t1\t5\tx\tbad\n"
    "A2\t2026-10-05\t2026-10-04\t2026-10-06\t2\t6\ty\tbad\n"
)


@pytest.fixture
def table(tmp_path):
    return write_table(tmp_path, TABLE)


def said(column, kind="none", confidence=0.95, rivals=(), fits=None, **kwargs):
    """A subagent's report; ``fits`` maps other columns it assessed to a fit."""
    assessments = [
        ColumnAssessment(column=c, fit=f, reason="r") for c, f in (fits or {}).items()
    ]
    return FieldReport(
        recommended_column=column,
        confidence=confidence,
        summary="subagent says",
        issue_kind=kind,
        issue_candidates=list(rivals),
        assessments=assessments,
        **kwargs,
    )


BASE_SAID = {
    "order_id": said("ID"),
    "order_date": said("Order Date"),
    "quantity": said("Qty"),
    "note": said(None),
}
BASE_PLAN = {
    "order_id": "ID",
    "order_date": "Order Date",
    "quantity": "Qty",
    "note": None,
}


def gate(table, reports=None, plan=None, issues=(), unread=(), fields=FIELDS):
    reports = {**BASE_SAID, **(reports or {})}
    sources = {**BASE_PLAN, **(plan or {})}
    for issue in issues:
        sources.pop(issue.field_name)
    analyses = {
        name: FieldAnalysis(
            field_name=name,
            status="failed" if report is None else "ok",
            error="crashed" if report is None else None,
            report=report,
        )
        for name, report in reports.items()
    }
    checked, rulings = apply_gate(
        fields,
        table,
        MappingPlan(
            mappings=[mapping(name, column) for name, column in sources.items()],
            issues=list(issues),
        ),
        analyses,
        set(unread),
    )
    # The gate never edits or drops what the arbiter mapped.
    assert [m.field_name for m in checked.mappings][: len(sources)] == list(sources)
    return checked, {r.field_name: r for r in rulings}


def outcome(field, *args, **kwargs):
    checked, rulings = gate(*args, **kwargs)
    issues = [i for i in checked.issues if i.field_name == field]
    assert bool(issues) == (rulings[field].outcome in ("escalated", "asked"))
    return rulings[field].outcome


def test_agreement_passes(table):
    checked, rulings = gate(table)
    assert checked.is_resolved
    assert {r.outcome for r in rulings.values()} == {"agreed"}
    assert list(rulings) == list(BASE_PLAN)


def test_no_column_is_the_same_answer_however_it_is_worded(table):
    assert outcome("note", table, {"note": said(None, "no_candidate")}) == "agreed"
    reports = {"quantity": said(None, "no_candidate")}
    assert outcome("quantity", table, reports, {"quantity": None}) == "agreed"


class TestDisagreement:
    @pytest.mark.parametrize("column", ["Sent", "Placed", None, "Ghost"])
    def test_overruling_a_sure_subagent_goes_to_a_person(self, table, column):
        """Plan validation alone lets a plausible wrong column through."""
        reports = {"order_date": said("Order Date", fits={"Sent": "possible"})}
        assert outcome("order_date", table, reports, {"order_date": column}) == (
            "escalated"
        )

    def test_dropping_an_optional_field_goes_to_a_person(self, table):
        assert outcome("note", table, {"note": said("Remark")}) == "escalated"

    def test_finding_a_column_nobody_saw_goes_to_a_person(self, table):
        assert outcome("note", table, plan={"note": "Remark"}) == "escalated"

    def test_the_question_names_both_sides(self, table):
        checked, _ = gate(table, plan={"order_date": "Sent"})
        issue = checked.issues[0]
        assert issue.kind == "ambiguous"
        assert issue.candidates == ["Sent", "Order Date"]
        assert "subagent says" in issue.message
        assert "The arbiter chose `Sent`" in issue.message

    def test_code_backs_the_arbiter_on_the_only_exact_name(self, table):
        reports = {"order_date": said("Sent")}
        assert outcome("order_date", table, reports) == "confirmed_by_code"

    def test_an_exact_name_with_bad_values_is_no_proof(self, tmp_path):
        text = "ID\tOrder Date\tSent\tQty\nA1\t1.10.26\t2026-10-01\t1\n"
        bad = write_table(tmp_path, text)
        reports = {"order_date": said("Sent")}
        assert outcome("order_date", bad, reports) == "escalated"

    @pytest.mark.parametrize("twin", ["Order Date", "order date"])
    def test_a_repeated_header_is_no_proof(self, tmp_path, twin):
        """The second one is renamed on reading, but the file has two."""
        text = f"ID\tOrder Date\t{twin}\tQty\nA1\t2026-10-01\t2026-10-02\t1\n"
        twice = write_table(tmp_path, text)
        reports = {"order_date": said("Order Date", "ambiguous")}
        assert outcome("order_date", twice, reports) == "escalated"

    def test_two_exact_names_are_no_proof(self, tmp_path):
        text = "ID\tOrder Date\tOrder_Date\tSent\tQty\nA1\t2026-10-01\t2026-10-02\t2026-10-03\t1\n"
        twice = write_table(tmp_path, text)
        reports = {"order_date": said("Sent")}
        assert outcome("order_date", twice, reports) == "escalated"


class TestReallocation:
    FIELDS = make_fields(order_id_spec(), order_date_spec(), ship_date_spec())

    def rule(self, table, order_date, ship_date, plan):
        reports = {"order_date": order_date, "ship_date": ship_date}
        checked, rulings = apply_gate(
            self.FIELDS,
            table,
            MappingPlan(
                mappings=[mapping("order_id", "ID")]
                + [mapping(name, column) for name, column in plan.items()]
            ),
            {
                name: FieldAnalysis(field_name=name, status="ok", report=report)
                for name, report in {"order_id": said("ID"), **reports}.items()
            },
            set(),
        )
        return {r.field_name: r.outcome for r in rulings}

    def test_second_choice_when_the_first_belongs_to_another_field(self, table):
        rulings = self.rule(
            table,
            said("Sent", fits={"Placed": "possible"}),
            said("Sent"),
            {"order_date": "Placed", "ship_date": "Sent"},
        )
        assert rulings["order_date"] == "reallocated"
        assert rulings["ship_date"] == "agreed"

    def test_second_choice_must_be_the_subagents_own(self, table):
        for fits in ({}, {"Placed": "weak"}, {"Placed": "rejected"}):
            rulings = self.rule(
                table,
                said("Sent", fits=fits),
                said("Sent"),
                {"order_date": "Placed", "ship_date": "Sent"},
            )
            assert rulings["order_date"] == "escalated", fits

    def test_optional_field_may_lose_its_column(self, table):
        rulings = self.rule(
            table,
            said("Sent"),
            said("Sent"),
            {"order_date": "Sent", "ship_date": None},
        )
        assert rulings["ship_date"] == "reallocated"

    @pytest.mark.parametrize("swap", [False, True])
    def test_two_undecided_fields_cannot_vouch_for_each_other(self, table, swap):
        """Either assignment would be a coin flip."""
        a, b = ("Sent", "Placed") if swap else ("Placed", "Sent")
        unsure = said(a, "ambiguous", rivals=["Placed", "Sent"])
        rulings = self.rule(table, unsure, unsure, {"order_date": a, "ship_date": b})
        assert rulings["order_date"] == rulings["ship_date"] == "escalated"

    def test_elimination(self, table):
        """The only rival is another field's for sure, so one column is left."""
        rulings = self.rule(
            table,
            said("Placed", "ambiguous", rivals=["Placed", "Sent"]),
            said("Sent"),
            {"order_date": "Placed", "ship_date": "Sent"},
        )
        assert rulings["order_date"] == "settled_by_elimination"


class TestGroupedFields:
    """
    One subagent studied both fields, so it knew what it gave to the other when
    it stated its doubt. Its two answers cannot vouch for each other.
    """

    def rule(self, table, order_date, ship_date, plan):
        fields = make_fields(order_id_spec(), order_date_spec(), ship_date_spec())
        reports = {"order_date": order_date, "ship_date": ship_date}
        analyses = {
            name: FieldAnalysis(
                field_name=name, group="dates", status="ok", report=report
            )
            for name, report in reports.items()
        }
        analyses["order_id"] = FieldAnalysis(
            field_name="order_id", status="ok", report=said("ID")
        )
        mappings = [mapping(n, c) for n, c in {"order_id": "ID", **plan}.items()]
        _, rulings = apply_gate(
            fields, table, MappingPlan(mappings=mappings), analyses, set()
        )
        return {r.field_name: r.outcome for r in rulings if r.field_name in reports}

    @pytest.mark.parametrize(
        "report",
        [
            said("Placed", "ambiguous", rivals=["Placed", "Sent"]),
            said("Placed", confidence=0.4, fits={"Sent": "possible"}),
            said("Sent", fits={"Placed": "possible"}),
        ],
        ids=["ambiguous", "low confidence", "sure of one column for both"],
    )
    def test_its_own_doubt_is_not_settled(self, table, report):
        plan = {"order_date": "Placed", "ship_date": "Sent"}
        assert self.rule(table, report, said("Sent"), plan) == {
            "order_date": "escalated",
            "ship_date": "agreed",
        }

    def test_code_may_still_settle_it(self, tmp_path):
        table = write_table(
            tmp_path, "ID\tOrder Date\tSent\nA1\t2026-10-01\t2026-10-02\n"
        )
        rulings = self.rule(
            table,
            said("Order Date"),
            said("Sent", "ambiguous", rivals=["Sent", "Order Date"]),
            {"order_date": "Order Date", "ship_date": "Sent"},
        )
        assert rulings["ship_date"] == "settled_by_elimination"


class TestDoubt:
    def test_ambiguity_is_not_the_arbiters_to_wave_away(self, table):
        unsure = said(None, "ambiguous", rivals=["Placed", "Sent"])
        for column in ("Placed", "Sent"):
            plan = {"order_date": column}
            assert outcome("order_date", table, {"order_date": unsure}, plan) == (
                "escalated"
            )

    @pytest.mark.parametrize("rivals", [[], ["Sent"], ["Ghost", "Sent"]])
    def test_ambiguity_without_real_rivals_is_not_settled(self, table, rivals):
        reports = {"order_date": said("Sent", "ambiguous", rivals=rivals)}
        assert outcome("order_date", table, reports, {"order_date": "Sent"}) == (
            "escalated"
        )

    def test_needless_doubt_does_not_block_a_clear_file(self, table):
        unsure = said("Order Date", "ambiguous", rivals=["Order Date", "Sent"])
        assert outcome("order_date", table, {"order_date": unsure}) == (
            "confirmed_by_code"
        )

    def test_low_confidence_survives_a_confident_arbiter(self, table):
        reports = {"order_date": said("Sent", confidence=0.5)}
        _, rulings = gate(table, reports, {"order_date": "Sent"})
        assert rulings["order_date"].stance == "ambiguous"
        assert rulings["order_date"].outcome == "escalated"

    def test_field_threshold_counts(self, table):
        strict = make_fields(
            order_id_spec(),
            order_date_spec(review_threshold=0.97),
            quantity_spec(),
            note_spec(),
        )
        reports, plan = {"order_date": said("Sent")}, {"order_date": "Sent"}
        assert outcome("order_date", table, reports, plan) == "agreed"
        assert outcome("order_date", table, reports, plan, fields=strict) == "escalated"

    def test_other_always_goes_to_a_person(self, table):
        reports = {"quantity": said("Qty", "other", suggestion="split the file")}
        checked, rulings = gate(table, reports)
        assert rulings["quantity"].outcome == "escalated"
        assert (checked.issues[0].kind, checked.issues[0].suggestion) == (
            "other",
            "split the file",
        )

    def test_contradictory_report_is_doubt(self, table):
        reports = {"order_date": said("Sent", "no_candidate")}
        _, rulings = gate(table, reports, {"order_date": "Sent"})
        assert rulings["order_date"].stance == "ambiguous"


class TestMissingAnalysis:
    def test_failed_subagent(self, table):
        checked, rulings = gate(table, {"quantity": None})
        assert rulings["quantity"].outcome == "escalated"
        assert checked.issues[0].kind == "other"
        assert "crashed" in checked.issues[0].message

    def test_unread_analysis(self, table):
        assert outcome("quantity", table, unread=["quantity"]) == "escalated"

    def test_field_left_out(self, table):
        checked, rulings = apply_gate(FIELDS, table, MappingPlan(), {}, set(BASE_PLAN))
        assert {r.outcome for r in rulings} == {"escalated"}
        assert checked.issues == []  # plan validation reports missing fields


class TestReviewFindings:
    """Holes found by an adversarial review of the first version of the gate."""

    FIELDS = make_fields(order_id_spec(), order_date_spec(), ship_date_spec())

    def rule(self, table, order_date, ship_date, plan, required=False, **kwargs):
        fields = self.FIELDS
        if required:
            fields = make_fields(
                order_id_spec(),
                order_date_spec(),
                ship_date_spec().model_copy(update={"required": True}),
            )
        reports = {"order_id": said("ID"), "order_date": order_date}
        reports["ship_date"] = ship_date
        checked, rulings = apply_gate(
            fields,
            table,
            MappingPlan(
                mappings=[mapping("order_id", "ID")]
                + [mapping(name, column) for name, column in plan.items()]
            ),
            {
                name: FieldAnalysis(field_name=name, status="ok", report=r)
                for name, r in reports.items()
            },
            set(),
            **kwargs,
        )
        return checked.is_resolved, {r.field_name: r.outcome for r in rulings}

    def test_two_sure_fields_want_one_column(self, table):
        """Neither assignment is better than its mirror image."""
        a = said("Sent", fits={"Placed": "possible"})
        for plan in (
            {"order_date": "Sent", "ship_date": "Placed"},
            {"order_date": "Placed", "ship_date": "Sent"},
        ):
            assert not self.rule(table, a, a, plan, required=True)[0]

    def test_an_exact_name_is_not_taken_by_another_field(self, table):
        resolved, _ = self.rule(
            table,
            said("Order Date", fits={"Sent": "possible"}),
            said("Order Date"),
            {"order_date": "Sent", "ship_date": "Order Date"},
        )
        assert not resolved

    def test_one_of_several_alternatives_is_a_guess(self, table):
        three = said("Order Date", fits={"Placed": "possible", "Sent": "possible"})
        for column in ("Placed", "Sent", None):
            plan = {"order_date": "Order Date", "ship_date": column}
            assert not self.rule(table, said("Order Date"), three, plan)[0]

    def test_shared_columns_prove_nothing(self, table):
        reuse = ValidationConfig(allow_column_reuse=True)
        plan = {"order_date": "Order Date", "ship_date": "Sent"}
        for ship in (
            said("Order Date", fits={"Sent": "possible"}),
            said("Sent", "ambiguous", rivals=["Order Date", "Sent"]),
        ):
            for config, expected in ((None, True), (reuse, False)):
                resolved, _ = self.rule(
                    table, said("Order Date"), ship, plan, validation_config=config
                )
                assert resolved is expected

    def test_doubt_about_a_taken_column_does_not_block(self, table):
        maybe = said("Order Date", confidence=0.5)
        plan = {"order_date": "Order Date", "ship_date": None}
        resolved, rulings = self.rule(table, said("Order Date"), maybe, plan)
        assert resolved
        assert rulings["ship_date"] == "settled_by_elimination"

    def test_unsure_no_column_is_doubt(self, table):
        unsure = said(None, confidence=0.05, fits={"Remark": "strong"})
        assert outcome("note", table, {"note": unsure}) == "escalated"

    def test_unsure_no_column_is_confirmed_when_nothing_fits(self, table):
        fields = make_fields(
            order_id_spec(),
            order_date_spec(),
            quantity_spec(
                required=False,
                parser=BoolParser(true_tokens=("t",), false_tokens=("f",)),
            ),
            note_spec(),
        )
        reports = {"quantity": said(None, confidence=0.1)}
        plan = {"quantity": None}
        # "Qty" has the exact name, so "no column" is not obvious.
        assert outcome("quantity", table, reports, plan, fields=fields) == "escalated"
        nameless = quantity_spec(
            required=False,
            parser=BoolParser(true_tokens=("t",), false_tokens=("f",)),
            candidate_columns=(),
        )
        fields = make_fields(order_id_spec(), order_date_spec(), nameless, note_spec())
        assert outcome("quantity", table, reports, plan, fields=fields) == (
            "confirmed_by_code"
        )

    def test_reported_bad_values_do_not_become_no_column(self, table):
        for kind in ("bad_values", "duplicate_identifier"):
            reports = {"note": said(None, kind, rivals=["Remark", "Broken"])}
            checked, rulings = gate(table, reports)
            assert rulings["note"].outcome == "escalated"
            assert checked.issues[0].kind == kind

    def test_true_bad_values_are_not_agreed_away(self, tmp_path):
        empty = write_table(tmp_path, "ID\tOrder Date\tQty\nA1\t2026-10-01\t\n")
        reports = {"quantity": said("Qty", "bad_values")}
        assert outcome("quantity", empty, reports) == "escalated"

    def test_free_text_cannot_refute_bad_values(self, table):
        bad = {"note": said("Remark", "bad_values")}
        assert outcome("note", table, bad, {"note": "Remark"}) == "escalated"
        issue = MappingIssue(
            field_name="note", kind="bad_values", candidates=["Remark"], message="m"
        )
        assert outcome("note", table, bad, issues=[issue]) == "asked"

    def test_low_confidence_counts_with_checkable_claims(self, table):
        fields = make_fields(
            order_id_spec(),
            order_date_spec(),
            quantity_spec(candidate_columns=()),
            note_spec(),
        )
        reports = {"quantity": said("Packs", "bad_values", confidence=0.2)}
        plan = {"quantity": "Packs"}
        assert outcome("quantity", table, reports, plan, fields=fields) == "escalated"
        issue = MappingIssue(
            field_name="quantity",
            kind="bad_values",
            candidates=["Packs"],
            message="m",
            confidence=0.1,
        )
        checked, _ = gate(table, issues=[issue], fields=fields)
        assert checked.get_mapping("quantity").confidence == 0.1

    @pytest.mark.parametrize("n", [2, 3])
    def test_contradicting_plans_never_both_pass(self, tmp_path, n):
        """
        Random analyses of n date fields over n columns without telling names:
        whatever the subagents say, at most one full assignment gets through.
        """
        rng = random.Random(0)
        columns = ["P", "Q", "R"][:n]
        rows = ["\t".join(columns), "\t".join(["2026-10-01"] * n)]
        table = write_table(tmp_path, "\n".join(rows) + "\n")
        passed = 0
        for _ in range(250):
            names = ["order_date", "ship_date", "due_date"][:n]
            specs = [
                ship_date_spec().model_copy(
                    update={"field_name": name, "required": rng.random() < 0.6}
                )
                for name in names
            ]
            fields = make_fields(*specs)
            analyses = {}
            for name in names:
                kind = rng.choice(["none", "none", "ambiguous"])
                fits = ["strong", "possible", "weak", "rejected"]
                analyses[name] = FieldAnalysis(
                    field_name=name,
                    status="ok",
                    report=said(
                        rng.choice([*columns, None]),
                        kind,
                        confidence=rng.choice([0.4, 0.95, 0.95]),
                        rivals=rng.sample(columns, 2) if kind == "ambiguous" else (),
                        fits={
                            c: rng.choice(fits)
                            for c in rng.sample(columns, rng.randint(0, n))
                        },
                    ),
                )
            winners = []
            for chosen in itertools.product([*columns, None], repeat=n):
                used = [c for c in chosen if c is not None]
                missing = any(
                    c is None and s.required for c, s in zip(chosen, specs, strict=True)
                )
                if missing or len(set(used)) < len(used):
                    continue  # plan validation stops these
                plan = MappingPlan(
                    mappings=[mapping(*m) for m in zip(names, chosen, strict=True)]
                )
                checked, _ = apply_gate(fields, table, plan, analyses, set())
                if checked.is_resolved:
                    winners.append(chosen)
            assert len(winners) <= 1, (analyses, winners)
            passed += len(winners)
        assert passed > 10  # the gate is not simply closed


class TestCheckableClaims:
    def issue(self, kind, *candidates, field="quantity"):
        return MappingIssue(
            field_name=field, kind=kind, candidates=list(candidates), message="m"
        )

    def test_false_claims_become_mappings(self, table):
        for kind in ("bad_values", "duplicate_identifier"):
            checked, rulings = gate(
                table, {"quantity": said("Qty", kind)}, issues=[self.issue(kind, "Qty")]
            )
            assert checked.is_resolved
            assert checked.get_mapping("quantity").source_column == "Qty"
            assert kind in checked.get_mapping("quantity").rationale
            assert rulings["quantity"].outcome == "agreed"

    def test_true_or_vague_claims_stay(self, table):
        for candidates in (["Broken"], ["Qty", "Packs"], [], ["Ghost"]):
            checked, rulings = gate(
                table, issues=[self.issue("bad_values", *candidates)]
            )
            assert rulings["quantity"].outcome == "asked"
            assert len(checked.issues) == 1

    def test_refuted_claim_still_has_to_match_the_subagent(self, table):
        checked, rulings = gate(table, issues=[self.issue("bad_values", "Packs")])
        assert rulings["quantity"].outcome == "escalated"

    def test_column_named_only_in_the_candidates(self, table):
        reports = {"quantity": said(None, "bad_values", rivals=["Qty"])}
        assert outcome("quantity", table, reports) == "agreed"

    def test_other_kinds_are_left_alone(self, table):
        assert outcome("quantity", table, issues=[self.issue("ambiguous", "Qty")]) == (
            "asked"
        )


def test_no_column_in_play_is_not_an_ambiguity(table):
    reports = {"note": said(None, "other")}
    checked, _ = gate(table, reports)
    assert (checked.issues[0].kind, checked.issues[0].candidates) == ("other", [])


class TestSuggestions:
    """What a person reads must fit what is asked."""

    def ask(self, table, name, report, column):
        checked, _ = gate(table, {name: report}, {name: column})
        (issue,) = [i for i in checked.issues if i.field_name == name]
        return issue.suggestion

    def test_two_columns(self, table):
        text = self.ask(table, "quantity", said("Packs", "ambiguous"), "Broken")
        assert "Say which of them holds Quantity: `Broken` or `Packs`" in text

    def test_one_column(self, table):
        text = self.ask(table, "quantity", said("Packs", "ambiguous"), "Packs")
        assert text.startswith("Confirm that `Packs` holds Quantity.")

    def test_no_column_for_an_optional_field(self, table):
        text = self.ask(
            table, "note", said(None, confidence=0.4, rivals=["Remark"]), None
        )
        assert "If `Remark` holds Note, say so" in text
        assert "nothing has to change" in text

    def test_no_column_at_all(self, table):
        text = self.ask(table, "note", said(None, confidence=0.4), None)
        assert text.startswith("If the file has no Note, confirm that")
