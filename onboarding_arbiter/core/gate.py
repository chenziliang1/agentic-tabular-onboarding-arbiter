"""
The gate after the arbiter: deterministic checks of its decisions against the
subagents' analyses and the data.

The one rule: when the arbiter and the subagent differ, or the subagent was not
sure, a person decides, unless code can confirm the arbiter's choice from the
data. The gate only adds issues. It never changes a mapping, so plan validation
still sees every one of them afterwards.

Entry point: :func:`apply_gate`. The rules are explained in
``docs/03-arbitration.md``.
"""

from __future__ import annotations

import enum
import typing as T

from .candidates import CandidateEvidence, RankingConfig, compute_evidence
from .dossier import FieldAnalysis, named_columns
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import (
    ColumnMapping,
    FieldRuling,
    MappingIssue,
    MappingPlan,
    Outcome,
)
from .notation import spec_for_column
from .parsers import StrParser
from .plan_validation import ValidationConfig
from .read_table import RawTable

#: Issue kinds that are facts about the data, which code can check.
CHECKABLE_KINDS = ("bad_values", "duplicate_identifier")
#: Those that only a person can clear up, even when the column is right.
UNCHECKABLE_KINDS = ("unclear_values", "other")


class Stance(T.NamedTuple):
    """
    What one subagent's analysis comes down to.
    """

    # "sure", "missing", or an issue kind; low confidence counts as ambiguous.
    kind: str
    column: str | None
    # Existing columns that could hold the field, the recommended one included.
    options: list[str]


def stance_of(
    spec: FieldSpec,
    analysis: FieldAnalysis | None,
    columns: list[str],
    validation_config: ValidationConfig,
) -> Stance:
    """
    Reduce an analysis to a :class:`Stance`.
    """
    if analysis is None or analysis.report is None:
        return Stance("missing", None, [])
    report = analysis.report
    ruled_out = {a.column for a in report.assessments if a.fit in ("weak", "rejected")}
    ruled_out -= {report.recommended_column, *report.issue_candidates}
    options = [c for c in named_columns(report) if c in columns and c not in ruled_out]
    column = report.recommended_column
    kind = report.issue_kind
    if kind in CHECKABLE_KINDS and column is None and len(options) == 1:
        column = options[0]
    sure = report.confidence >= validation_config.review_threshold_for(spec)
    if column is None and kind in ("none", "no_candidate"):
        if spec.required:
            return Stance("no_candidate", None, options)
        kind = "none"  # "no column" is a full answer for an optional field
    if kind == "no_candidate":
        kind = "ambiguous"  # it names a column and says there is none
    if kind == "none":
        kind = "sure"
    if not sure and kind in ("sure", *CHECKABLE_KINDS):
        kind = "ambiguous"
    return Stance(kind, column, options)


class _Gate:
    def __init__(
        self,
        field_def_enum: type[enum.Enum],
        raw_table: RawTable,
        plan: MappingPlan,
        analyses: dict[str, FieldAnalysis],
        unread: set[str],
        validation_config: ValidationConfig,
        ranking_config: RankingConfig,
    ):
        self.specs = {s.field_name: s for s in iter_field_specs(field_def_enum)}
        self.raw_table = raw_table
        self.analyses = analyses
        self.unread = unread
        self.validation_config = validation_config
        self.ranking_config = ranking_config
        self.evidence: dict[str, list[CandidateEvidence]] = {}
        self.plan = self._settle_checkable_issues(plan)
        self.stances = {
            name: stance_of(
                spec, analyses.get(name), raw_table.columns, validation_config
            )
            for name, spec in self.specs.items()
        }

    def _evidence(self, field_name: str) -> list[CandidateEvidence]:
        """
        Every source column measured against one field.
        """
        if field_name not in self.evidence:
            spec = self.specs[field_name]
            threshold = self.ranking_config.fuzzy_threshold_for(spec)
            self.evidence[field_name] = [
                compute_evidence(spec, self.raw_table, column, threshold)
                for column in self.raw_table.columns
            ]
        return self.evidence[field_name]

    def _parses(self, field_name: str, column: str) -> bool:
        """
        Whether a column meets the field's minimum parse rate.
        """
        minimum = self.ranking_config.min_parse_rate_for(self.specs[field_name])
        for e in self._evidence(field_name):
            if e.column == column:
                return e.null_rate < 1.0 and e.parse_rate >= minimum
        return False

    def _refutes_bad_values(self, field_name: str, column: str) -> bool:
        """
        Whether the data shows that a column's values are fine after all. A
        field that accepts any text can never show that.
        """
        parser = self.specs[field_name].parser
        if isinstance(parser, StrParser) and parser.regex is None:
            return False
        return self._parses(field_name, column)

    def _nothing_fits(self, field_name: str) -> bool:
        """
        Whether the data alone settles that no column holds the field: none has
        its exact name, and none has values that fit.
        """
        return all(
            e.name_tier != 1 and not self._parses(field_name, e.column)
            for e in self._evidence(field_name)
        )

    def _confirmed(self, field_name: str, column: str | None) -> bool:
        """
        Whether the data alone settles that this column holds the field: it is
        the only one named exactly as the schema says, and its values parse.
        Never for long text: every column parses as text, and a name alone is
        what the subagent read the texts to see through.
        """
        if self.specs[field_name].is_long_text:
            return False
        exact = [e.column for e in self._evidence(field_name) if e.name_tier == 1]
        return exact == [column] and self._parses(field_name, column)

    def _same_subagent(self, field_name: str, other: str) -> bool:
        groups = [
            self.analyses[name].group if name in self.analyses else None
            for name in (field_name, other)
        ]
        return groups[0] is not None and groups[0] == groups[1]

    def _owned_by_another(
        self, column: str, field_name: str, decided: str | None
    ) -> bool:
        """
        Whether this field must do without a column because another field holds
        it for sure: it is mapped there, and that field's own subagent was sure
        of it or code confirms it. Two undecided fields cannot vouch for each
        other.

        When both subagents were sure of the column, one of them being sure
        proves nothing: giving it to the other field would look just as good.
        Then the holder must have no other option, and the opposite assignment
        must be impossible.

        Two fields of one group were studied by the same subagent. It knew which
        column it was giving to the other field when it stated its doubt, so
        that column being taken is no news: only code can settle it.

        :param decided: the column the arbiter gave this field instead.
        """
        if self.validation_config.allow_column_reuse:
            return False  # another field using it takes nothing away
        if self._confirmed(field_name, column):
            return False
        stance = self.stances[field_name]
        both_sure = stance.kind == "sure" and stance.column == column
        for mapping in self.plan.mappings:
            other = mapping.field_name
            if mapping.source_column != column or other == field_name:
                continue
            if other not in self.specs or other in self.unread:
                continue
            if self._confirmed(other, column):
                return True
            if self._same_subagent(field_name, other):
                continue
            holder = self.stances[other]
            if holder.kind != "sure" or holder.column != column:
                continue
            if not both_sure:
                return True
            only_option = set(holder.options) <= {column}
            if only_option and (self.specs[other].required or decided is not None):
                return True
        return False

    def _settle_checkable_issues(self, plan: MappingPlan) -> MappingPlan:
        """
        Turn an issue that only states a fact about one column into a mapping
        to it, when the data refutes the issue. Plan validation raises a
        repeated identifier again when it is real.
        """
        mappings = list(plan.mappings)
        issues = []
        for issue in plan.issues:
            name = issue.field_name
            known = [c for c in issue.candidates if c in self.raw_table.columns]
            refuted = (
                issue.kind in CHECKABLE_KINDS
                and name in self.specs
                and len(known) == 1
                and plan.get_mapping(name) is None
                and (
                    self._refutes_bad_values(name, known[0])
                    if issue.kind == "bad_values"
                    else self._parses(name, known[0])
                )
            )
            if not refuted:
                issues.append(issue)
                continue
            confidence = issue.confidence
            if confidence is None or self._confirmed(name, known[0]):
                # Its doubt was about the values, and code has just checked those.
                confidence = 1.0
            mappings.append(
                ColumnMapping(
                    field_name=name,
                    source_column=known[0],
                    confidence=confidence,
                    rationale=f"{issue.message} (The arbiter reported {issue.kind}; left to the code checks.)",
                )
            )
        return MappingPlan(mappings=mappings, issues=issues)

    def _rule(self, field_name: str, column: str | None) -> tuple[Outcome, str]:
        spec = self.specs[field_name]
        stance = self.stances[field_name]
        if stance.kind == "missing":
            error = None
            if field_name in self.analyses:
                error = self.analyses[field_name].error
            return "escalated", f"there is no independent analysis of it: {error}"
        if field_name in self.unread:
            return "escalated", "the arbiter decided without reading its analysis"
        if stance.kind in UNCHECKABLE_KINDS:
            return (
                "escalated",
                "its subagent reported a problem that code cannot check",
            )
        if column is not None and column not in self.raw_table.columns:
            return "escalated", "the arbiter chose a column that does not exist"
        same = column == stance.column
        if same and stance.kind in CHECKABLE_KINDS:
            if column is None:
                return "escalated", "its subagent reported a problem with the values"
            refuted = self._refutes_bad_values(field_name, column)
            if stance.kind == "bad_values" and not refuted:
                return (
                    "escalated",
                    "its subagent reported bad values, and the data does not refute that",
                )
        if same and stance.kind in ("sure", *CHECKABLE_KINDS):
            return "agreed", "the arbiter followed the subagent"
        if same and stance.kind == "no_candidate":
            return "agreed", "both found no column"
        if column is not None and self._confirmed(field_name, column):
            return (
                "confirmed_by_code",
                f"`{column}` is the only column with the field's exact name, and its values fit",
            )
        if same and column is None and self._nothing_fits(field_name):
            return "confirmed_by_code", "no column has values that fit this field"
        # What is left is proof by elimination: every other option of the
        # subagent belongs to another field.
        rivals = [c for c in stance.options if c != column]
        eliminated = bool(rivals) and all(
            self._owned_by_another(c, field_name, column) for c in rivals
        )
        allowed = (
            not spec.required
            if column is None
            else column in stance.options and self._parses(field_name, column)
        )
        if stance.kind == "ambiguous":
            if eliminated and allowed:
                return (
                    "settled_by_elimination",
                    "every other candidate belongs to another field",
                )
            return "escalated", "its subagent could not tell the candidates apart"
        if stance.column is not None and eliminated and allowed:
            instead = "this is the only alternative left"
            if column is None:
                instead = "this optional field has no alternative left"
            return (
                "reallocated",
                f"`{stance.column}` belongs to another field, and {instead}",
            )
        return "escalated", "the subagent and the arbiter disagree"

    def run(self) -> tuple[MappingPlan, list[FieldRuling]]:
        issues = list(self.plan.issues)
        asked = {issue.field_name for issue in issues}
        rulings = []
        for name in self.specs:
            mapping = self.plan.get_mapping(name)
            stance = self.stances[name]
            ruling = FieldRuling(
                field_name=name,
                recommended_column=stance.column,
                stance=stance.kind,
                outcome="asked",
            )
            if mapping is not None:
                column = mapping.source_column
                ruling.decided_column = column
                ruling.outcome, ruling.reason = self._rule(name, column)
                if ruling.outcome == "escalated":
                    issues.append(self._issue(ruling, mapping, stance))
            elif name in asked:
                ruling.reason = "the arbiter asks a person"
            else:
                ruling.outcome = "escalated"
                ruling.reason = "the arbiter left it out"  # validation reports it
            rulings.append(ruling)
        return MappingPlan(mappings=list(self.plan.mappings), issues=issues), rulings

    def _issue(
        self, ruling: FieldRuling, mapping: ColumnMapping, stance: Stance
    ) -> MappingIssue:
        name = ruling.field_name
        columns = dict.fromkeys([mapping.source_column, stance.column, *stance.options])
        candidates = [c for c in columns if c in self.raw_table.columns]
        said = "no column"
        if stance.column is not None:
            said = f"`{stance.column}`"
        decided = "no column"
        if mapping.source_column is not None:
            decided = f"`{mapping.source_column}`"
        parts = [f"{name} needs a person: {ruling.reason}."]
        kind = "ambiguous"
        suggestion = self._suggest(name, candidates, mapping.source_column)
        if stance.kind == "missing":
            kind = "other"
            parts.append(f"The arbiter chose {decided}: {mapping.rationale}")
            suggestion = "Run the file again; if it keeps failing, report it to the platform team."
        else:
            report = self.analyses[name].report
            parts.append(
                f"The subagent chose {said} ({report.confidence:.2f}): {report.summary}"
            )
            parts.append(
                f"The arbiter chose {decided} ({mapping.confidence:.2f}): {mapping.rationale}"
            )
            same = mapping.source_column == stance.column
            if stance.kind in UNCHECKABLE_KINDS or (
                same and stance.kind in CHECKABLE_KINDS
            ):
                kind = stance.kind
                if kind == "unclear_values":
                    # A new name would only hide what the header says.
                    suggestion = self._suggest_units(name, candidates)
                suggestion = report.suggestion or suggestion
            elif not candidates:
                kind = "other"
        return MappingIssue(
            field_name=name,
            kind=kind,
            candidates=candidates,
            message=" ".join(parts),
            suggestion=suggestion,
        )

    def _suggest_units(self, name: str, candidates: list[str]) -> str:
        spec = self.specs[name]
        columns = " and ".join(map(self.raw_table.in_words, candidates))
        # The way the column is read, which may follow a unit in its header.
        how = spec.parser.in_words()
        if len(candidates) == 1:
            how = spec_for_column(spec, self.raw_table, candidates[0]).parser.in_words()
        return (
            f"Say what the values of {columns or 'the column'} are in. If that is not what "
            f"{spec.display_name} is read as ({how}), convert them."
        )

    def _suggest(self, name: str, candidates: list[str], decided: str | None) -> str:
        """
        What to do about a field that agents disagree on or are not sure of.
        """
        spec = self.specs[name]
        label = spec.display_name
        listed = " or ".join(map(self.raw_table.in_words, candidates))
        if decided is not None:
            question = f"Confirm that {listed} holds {label}"
            if len(candidates) > 1:
                question = f"Say which of them holds {label}: {listed}"
            return f"{question}. From now on, name that column {label!r}."
        if spec.required:
            return f"Say which column holds {label}, or add one named {label!r}."
        if not candidates:
            return f"If the file has no {label}, confirm that; nothing has to change, the field is optional."
        return (
            f"If {listed} holds {label}, say so, and name that column {label!r}. If the file has no "
            f"{label}, confirm that; nothing has to change, the field is optional."
        )


def apply_gate(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
    analyses: dict[str, FieldAnalysis],
    unread: set[str],
    *,
    validation_config: ValidationConfig | None = None,
    ranking_config: RankingConfig | None = None,
) -> tuple[MappingPlan, list[FieldRuling]]:
    """
    Check the arbiter's plan against the analyses.

    :param analyses: every subagent's analysis, by field name.
    :param unread: fields whose analysis the arbiter had not read when it decided.
    :returns: the plan with issues added, and one ruling per field, in schema order.
    """
    gate = _Gate(
        field_def_enum,
        raw_table,
        plan,
        analyses,
        unread,
        validation_config or ValidationConfig(),
        ranking_config or RankingConfig(),
    )
    return gate.run()
