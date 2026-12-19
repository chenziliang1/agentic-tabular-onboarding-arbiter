"""
Candidate ranking: a fully deterministic step that, for every target field,
finds and ranks the source columns that could hold it, profiles every source
column, and packs both into a :class:`MappingContext` for the agent.

Also holds :func:`compare_columns`, the row-by-row comparison of two columns
that both the agent's tools and the issue evidence use.

Entry point: :func:`build_mapping_context`. :func:`compute_evidence` measures
one column against one field; the other functions build on it.
"""

from __future__ import annotations

import datetime
import difflib
import enum
import random
import re
import statistics
import typing as T
from collections import Counter

from pydantic import BaseModel, Field

from .field_spec import FieldSpec, compact_name, iter_field_specs, tokenize_name
from .notation import spec_for_column
from .parsers import (
    DEFAULT_NULL_TOKENS,
    ZERO_FRACTION,
    ParseResult,
    contains_token_run,
)
from .read_table import MAX_SHOWN_CHARS, ROW_NO_COLUMN, RawTable, clip_value

#: Number of failed raw values kept as examples in the evidence.
MAX_FAILED_EXAMPLES = 5
#: Number of most frequent values kept in a column profile.
MAX_TOP_VALUES = 5
#: Number of parsed values kept as examples in the evidence.
MAX_PARSED_EXAMPLES = 5
#: Most null values mixed into a column's samples when it has enough non-null ones.
MAX_NULL_SAMPLES = 2
#: Example rows kept per outcome by :func:`compare_columns`.
MAX_COMPARE_EXAMPLES = 3
#: Share of a column's values written like an amount, such as 12.50 or $12, from
#: which a decimal field prefers it to whole numbers, which may be anything.
MIN_AMOUNT_RATE = 0.1
#: A text of more characters than this is no code or name.
MAX_SHORT_TEXT = 100
#: Parser kinds whose values have a meaningful order.
ORDERED_KINDS = ("int", "float", "date", "datetime")


class RankingConfig(BaseModel):
    """
    Global settings of candidate ranking. ``min_parse_rate`` and
    ``fuzzy_threshold`` are defaults that a :class:`FieldSpec` may override.
    """

    # fmt: off
    min_parse_rate: float = Field(default=0.8, ge=0.0, le=1.0)  #: A column parsing less of its non-null values is at most a partial candidate.
    partial_parse_rate: float = Field(default=0.2, ge=0.0, le=1.0)  #: A column parsing less than this is no candidate at all; from here up to min_parse_rate it is a partial one.
    fuzzy_threshold: float = Field(default=0.75, ge=0.0, le=1.0)  #: Lowest name similarity for tier 3.
    max_candidates: int = Field(default=7, ge=1)  #: Compatible candidates kept per field.
    max_tied: int = Field(default=8, ge=0)  #: Compatible candidates kept beyond that when they rank exactly as high as the last one kept: cutting between them would go by their place in the file. For long text, every further column that is long.
    max_partial: int = Field(default=3, ge=0)  #: Partial candidates kept per field, in addition; 0 leaves them out.
    sample_size: int = Field(default=20, ge=1)  #: Sample values kept per column.
    long_text_chars: int = Field(default=200, ge=1)  #: A column whose median value has at least this many characters counts as long text.
    long_sample_size: int = Field(default=6, ge=1)  #: Sample values kept of a long text column: fewer, but shown further.
    long_sample_chars: int = Field(default=1500, ge=1)  #: Characters shown of each of them.
    random_seed: int = Field(default=42)  #: Seed of the sampling, for reproducible samples.
    # fmt: on

    def min_parse_rate_for(self, spec: FieldSpec) -> float:
        """
        The minimum parse rate of one field: its own override, else the global one.
        """
        if spec.min_parse_rate is not None:
            return spec.min_parse_rate
        return self.min_parse_rate

    def fuzzy_threshold_for(self, spec: FieldSpec) -> float:
        """
        The tier 3 similarity threshold of one field: its own override, else the global one.
        """
        if spec.fuzzy_threshold is not None:
            return spec.fuzzy_threshold
        return self.fuzzy_threshold


#: How a source column's values fare with a field's parser. compatible: at least
#: the field's minimum parse rate; partial: a good share, but not enough;
#: incompatible: too few, or the column is empty.
Compatibility = T.Literal["compatible", "partial", "incompatible"]


class ParsedExample(BaseModel):
    """
    One value before and after parsing.
    """

    # fmt: off
    raw: str = Field(description="The value in the file.")
    parsed: str = Field(description="What the field's parser read it as.")
    # fmt: on


def _is_empty(value: T.Any) -> bool:
    return not value


def _ways_in_words(conversions: T.Mapping[str, int]) -> str:
    return ", ".join(f"{kind} ({n})" for kind, n in conversions.items())


class _Conversions:
    """
    Counts how the values of a column were read, value by value.
    """

    def __init__(self) -> None:
        self.parsed = 0
        self.converted = 0
        self.kinds: Counter[str] = Counter()

    def add(self, result: ParseResult, count: int = 1) -> None:
        """One value that parsed, which the column has ``count`` times."""
        self.parsed += count
        if result.conversions:
            self.converted += count
            for kind in result.conversions:
                self.kinds[kind] += count

    @property
    def rate(self) -> float:
        """Share of the values that parsed which were converted."""
        return self.converted / self.parsed if self.parsed else 0.0

    def by_kind(self) -> dict[str, int]:
        """Values per kind of conversion, the most frequent first."""
        return dict(sorted(self.kinds.items(), key=lambda item: (-item[1], item[0])))

    def in_words(self) -> str:
        """
        The share of the values converted, then each kind with its number of
        values: ``all: currency removed (6000)``, ``40%: thousands separators
        removed (120)``. Empty when none was.
        """
        if not self.converted:
            return ""
        share = "all" if self.converted == self.parsed else f"{self.rate:.0%}"
        share = {"0%": "<1%", "100%": ">99%"}.get(share, share)
        return f"{share}: {_ways_in_words(self.by_kind())}"


class ColumnReading(BaseModel):
    """
    How the values of one source column were read for one field.
    """

    # fmt: off
    column: str = Field()  #: The source column.
    parsed: int = Field()  #: Non-empty values that parsed.
    converted: int = Field()  #: Of them, those whose text had to be converted to read them.
    conversions: dict[str, int] = Field(default_factory=dict)  #: Values per kind of conversion, the most frequent first; one value may have several.
    # fmt: on

    def in_words(self) -> str:
        """
        For people: ``as written``, or how many values were converted and how,
        such as ``120 of 300 converted: thousands separators removed (120)``.
        Empty when no value parsed.
        """
        if not self.parsed:
            return ""
        if not self.converted:
            return "as written"
        share = f"{self.converted} of {self.parsed}"
        if self.converted == self.parsed:
            share = f"all {self.parsed}"
        return f"{share} converted: {_ways_in_words(self.conversions)}"


def read_column(
    spec: FieldSpec,
    raw_table: RawTable,
    column: str,
    row_nos: T.Collection[int] | None = None,
) -> ColumnReading:
    """
    Read the values of a source column with the field's parser, as the column
    is read for it, and count how they had to be converted.

    :param row_nos: the rows (``_row_no``) to read, such as those loaded; all
        when None.
    """
    parser = spec_for_column(spec, raw_table, column).parser
    tally = _Conversions()
    values = raw_table.df[column]
    if row_nos is not None:
        kept = raw_table.df[ROW_NO_COLUMN].is_in(list(row_nos))
        values = values.filter(kept)
    for raw, count in Counter(values.to_list()).items():
        result = parser.parse(raw)
        if result.ok and not result.is_null:
            tally.add(result, count)
    return ColumnReading(
        column=column,
        parsed=tally.parsed,
        converted=tally.converted,
        conversions=tally.by_kind(),
    )


class CandidateEvidence(BaseModel):
    """
    Evidence, computed by code, that one source column holds one target field.
    """

    # fmt: off
    column: str = Field(description="Exact source column name.")
    name_tier: int = Field(description="How well the column name matches the field's names: 1 = exactly one of its names after normalization, 2 = contains one of its keywords, 3 = similar spelling, 4 = no name match.")
    name_score: float = Field(description="1.0 for tiers 1 and 2, the spelling similarity (0 to 1) for tier 3, 0.0 for tier 4.")
    parse_rate: float = Field(description="Share of the column's non-empty values that the field's parser accepts; 1.0 means every non-empty value fits the field's type.")
    null_rate: float = Field(description="Share of all rows that are empty for this field.")
    distinct_rate: float | None = Field(default=None, description="Share of distinct values among the non-empty ones, compared as read: 1200 and 1,200 are one. Only set for fields whose values must be unique; null otherwise.")
    median_length: int | None = Field(default=None, description="Median length in characters of the non-empty values. Only set for long text fields, where length says more than the parse rate; null otherwise.")
    smallest: str | None = Field(default=None, description="Smallest value after parsing. Only set for numbers and dates; null otherwise.")
    largest: str | None = Field(default=None, description="Largest value after parsing. Only set for numbers and dates; null otherwise.")
    parsed_examples: list[ParsedExample] = Field(default_factory=list, description="Up to five distinct values spread over the file that the field's parser accepted, and what it read. Empty for text, which is kept as it is.")
    failed_examples: list[str] = Field(default_factory=list, description="Up to five distinct raw values the field's parser rejected.")
    converted: str = Field(default="", exclude_if=_is_empty, description="Values that parse only after converting: their share, then each way with its count, such as \"40%: thousands separators removed (120)\". Left out when every value is used as written. Much converting is weaker evidence; a header unit or scale changes the numbers a lot.")
    looks_typical: bool = Field(default=True, exclude=True)  #: Whether the values are written as this kind of field usually is. Only ranks columns whose names say nothing; agents are not shown it.
    plain_parse_rate: float | None = Field(default=None, exclude=True)  #: Share of the non-null values that parse without dropping a lone .0, as pandas writes whole numbers; None when no value had one. Agents are not shown it.
    shape_rate: float = Field(default=0.0, exclude=True)  #: How much the values are written like the field's examples, 0 to 1. Only for short text; only ranks columns whose names say nothing; agents are not shown it.
    # fmt: on

    def read_in_words(self) -> str:
        """
        For people: ``as written``, or :attr:`converted`; empty when no value
        parses.
        """
        if not self.parse_rate:
            return ""
        if not self.converted:
            return "as written"
        share, _, ways = self.converted.partition(": ")
        return f"{share} converted: {ways}"


class Candidate(CandidateEvidence):
    """
    A source column judged by its type for one target field.
    """

    # fmt: off
    compatibility: Compatibility = Field(description="compatible: nearly all values parse, so the type fits, which does not mean the column is the right one. partial: doubtful, because many values do not parse; it may be the right column with bad values, or a different one. incompatible: empty, or hardly any value parses; never on a shortlist.")
    # fmt: on


class FieldContext(BaseModel):
    """
    One target field and the source columns that could hold it.
    """

    # fmt: off
    field_name: str = Field(description="The target field, as the system prompt describes it.")
    candidates: list[Candidate] = Field(default_factory=list, description="Shortlist of source columns that could hold the field: compatible ones, best first, then partial ones. A column is left out when it is entirely empty or hardly any of its values parse as the field's type. An empty list means no column fits.")
    further: list[str] = Field(default_factory=list, description="Columns that could hold the field as well but did not fit on the shortlist, best first; of the last ones only a part of the values may parse. When no candidate convinces you, look at these before you conclude that the file has no column for the field.")
    # fmt: on


class LengthStats(BaseModel):
    """
    How long the non-empty values of a column are, in characters.
    """

    # fmt: off
    shortest: int = Field(description="Characters of the shortest value.")
    median: int = Field(description="Characters of the median value. Sentences written by people run to hundreds; codes and names stay in the tens.")
    longest: int = Field(description="Characters of the longest value.")
    # fmt: on


class ColumnProfile(BaseModel):
    """
    Statistics and sample values of one source column, independent of any field.
    """

    # fmt: off
    column: str = Field(description="Exact source column name.")
    null_count: int = Field(description="Cells that are empty or a common null marker such as N/A or -.")
    distinct_count: int = Field(description="Distinct non-empty values.")
    lengths: LengthStats | None = Field(default=None, description="Lengths of the non-empty values; null when there are none.")
    top_values: list[tuple[str, int]] = Field(default_factory=list, description="Up to five most frequent non-empty values, each with its count. For long text only values that repeat.")
    samples: list[str | None] = Field(default_factory=list, description="Raw values of sampled rows, in row order: every row of a short file, otherwise mostly non-empty rows plus a few empty ones. Null is a missing cell and an empty string an empty one. Long text has fewer samples, each shown further; read them to learn what the column is about.")
    # fmt: on


class MappingContext(BaseModel):
    """
    What deterministic code worked out about the uploaded file before you
    started. Read the two lists together: a candidate names a column, and that
    column's entry in columns shows its values. The same column can be a
    candidate for several fields, and a column on no shortlist can still be
    checked with a tool.
    """

    # fmt: off
    n_rows: int = Field(description="Number of data rows in the file, header excluded.")
    fields: list[FieldContext] = Field(default_factory=list, description="One entry per target field, in the order of the target schema.")
    columns: list[ColumnProfile] = Field(default_factory=list, description="A profile of every source column, in file order, whether or not it is a candidate for any field.")
    # fmt: on


class ComparisonExample(BaseModel):
    """
    One row of a column comparison.
    """

    # fmt: off
    row_no: int = Field(description="Row number in the file.")
    a: str | None = Field(description="Raw value of column_a.")
    b: str | None = Field(description="Raw value of column_b.")
    # fmt: on


class ColumnComparison(BaseModel):
    """
    Two source columns read with one field's parser and compared row by row.
    """

    # fmt: off
    column_a: str = Field(description="First source column.")
    column_b: str = Field(description="Second source column.")
    field_name: str = Field(description="Target field whose parser read both columns.")
    value_kind: str = Field(description="The parser kind: str, int, float, bool, date, datetime, or enum.")
    compared_rows: int = Field(description="Rows where both values parsed and were not empty.")
    not_comparable: int = Field(description="Rows where either value was empty or did not parse.")
    counts: dict[str, int] = Field(description="Rows per outcome: a_less_than_b, a_equal_b, a_greater_than_b for numbers and dates; a_equal_b and a_differs_from_b otherwise.")
    examples: dict[str, list[ComparisonExample]] = Field(description="Up to three example rows per outcome.")
    # fmt: on

    @property
    def ordered(self) -> bool:
        """
        Whether the values have an order (numbers and dates).
        """
        return self.value_kind in ORDERED_KINDS

    def summary(self) -> str:
        """
        One sentence for humans, such as "`Date 1` is earlier than `Date 2` in 13
        rows, the same in 0, and later in 12."
        """
        a = f"`{self.column_a}`"
        b = f"`{self.column_b}`"
        if not self.ordered:
            text = f"{a} equals {b} in {self.counts['a_equal_b']} rows and differs in {self.counts['a_differs_from_b']}"
        else:
            less, more = "smaller", "larger"
            if self.value_kind in ("date", "datetime"):
                less, more = "earlier", "later"
            text = (
                f"{a} is {less} than {b} in {self.counts['a_less_than_b']} rows, "
                f"the same in {self.counts['a_equal_b']}, and {more} in {self.counts['a_greater_than_b']}"
            )
        if self.not_comparable:
            text = f"{text}; {self.not_comparable} rows could not be compared"
        return text + "."


def comparable(value: T.Any) -> T.Any:
    """
    A typed value as it must be compared: a datetime with a timezone in UTC,
    because Python compares two of the same zone by the clock on the wall, which
    is wrong in the hour that is repeated when summer time ends.
    """
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        try:
            return value.astimezone(datetime.timezone.utc)
        except OverflowError:
            # Within hours of year 1 or 9999, such as a "no end date" of
            # 9999-12-31 23:59:59. The clock on the wall is close enough there.
            return value.replace(tzinfo=datetime.timezone.utc)
    return value


def compare_columns(
    spec: FieldSpec, raw_table: RawTable, column_a: str, column_b: str
) -> ColumnComparison:
    """
    Read two source columns with a field's parser and compare them row by row.
    """
    parser_a = spec_for_column(spec, raw_table, column_a).parser
    parser_b = spec_for_column(spec, raw_table, column_b).parser
    ordered = spec.parser.kind in ORDERED_KINDS
    outcomes = ["a_less_than_b", "a_equal_b", "a_greater_than_b"]
    if not ordered:
        outcomes = ["a_equal_b", "a_differs_from_b"]
    counts = {outcome: 0 for outcome in outcomes}
    examples: dict[str, list[ComparisonExample]] = {outcome: [] for outcome in outcomes}
    not_comparable = 0
    row_nos = raw_table.df[ROW_NO_COLUMN].to_list()
    values_a = raw_table.df[column_a].to_list()
    values_b = raw_table.df[column_b].to_list()
    for row_no, raw_a, raw_b in zip(row_nos, values_a, values_b, strict=True):
        result_a = parser_a.parse(raw_a)
        result_b = parser_b.parse(raw_b)
        if not (result_a.ok and result_b.ok) or result_a.is_null or result_b.is_null:
            not_comparable += 1
            continue
        value_a, value_b = comparable(result_a.value), comparable(result_b.value)
        if value_a == value_b:
            outcome = "a_equal_b"
        elif not ordered:
            outcome = "a_differs_from_b"
        elif value_a < value_b:
            outcome = "a_less_than_b"
        else:
            outcome = "a_greater_than_b"
        counts[outcome] += 1
        if len(examples[outcome]) < MAX_COMPARE_EXAMPLES:
            example = ComparisonExample(
                row_no=row_no, a=clip_value(raw_a), b=clip_value(raw_b)
            )
            examples[outcome].append(example)
    return ColumnComparison(
        column_a=column_a,
        column_b=column_b,
        field_name=spec.field_name,
        value_kind=spec.parser.kind,
        compared_rows=sum(counts.values()),
        not_comparable=not_comparable,
        counts=counts,
        examples=examples,
    )


def match_name(
    spec: FieldSpec, column: str, fuzzy_threshold: float
) -> tuple[int, float]:
    """
    The name tier and name score of a source column for a field.
    """
    column_compact = compact_name(column)
    tier1_compacts = [compact_name(name) for name in spec.tier1_names()]
    if column_compact and column_compact in tier1_compacts:
        return 1, 1.0
    column_tokens = tokenize_name(column)
    for keyword in spec.keywords:
        if contains_token_run(column_tokens, tokenize_name(keyword)):
            return 2, 1.0
    best = 0.0
    for name_compact in tier1_compacts:
        ratio = difflib.SequenceMatcher(None, column_compact, name_compact).ratio()
        best = max(best, ratio)
    if best >= fuzzy_threshold:
        return 3, best
    return 4, 0.0


#: A fraction behind a point, as money and measures are written (25.00,
#: 12.5): not the lone .0 pandas gives whole numbers (12.0), and not three
#: digits, which may be a group of thousands (1.200). A whole number field
#: reads none of them.
_FRACTION = re.compile(r"\.(?:[1-9]|\d{2}|\d{4,})\s*$")
#: The lone .0 too: pandas writes money 25.0 next to 12.5.
_POINTED = re.compile(r"\.(?:\d{1,2}|\d{4,})\s*$")


def _looks_typical(spec: FieldSpec, counts: T.Mapping[str, int]) -> bool:
    """
    Whether a column's values are written as a field of this kind usually is:
    amounts with a decimal point, a currency, or a unit, whole numbers mostly
    without one, and codes and names in few characters. Contract numbers parse
    as amounts too, and any text as a name, so without this they would fill a
    shortlist in the order of the file.
    """
    total = sum(counts.values())
    if spec.parser.kind == "float":
        amounts = sum(n for text, n in counts.items() if not text.isdecimal())
        return amounts >= MIN_AMOUNT_RATE * total
    if spec.parser.kind == "int":
        # A column of 12.0, as pandas writes whole numbers, has no other
        # fraction; one of 25.0 and 12.5 is money.
        pointed = sum(n for text, n in counts.items() if _POINTED.search(text))
        fraction = any(_FRACTION.search(text) for text in counts)
        return not fraction or pointed <= total / 2
    if spec.parser.kind == "str" and not spec.is_long_text:
        short = sum(n for text, n in counts.items() if len(text) <= MAX_SHORT_TEXT)
        return short >= total / 2
    return True


def value_shape(text: str, exact: bool = True) -> str:
    """
    How a value is written: every digit a 9, every capital an A, every other
    letter an a, any other character as it is. Unless exact, a run of one kind
    is a single character, so the length no longer counts.

    >>> value_shape("43K2336")
    '99A9999'
    >>> value_shape("43K2336", exact=False)
    '9A9'
    """
    kinds = []
    for char in text:
        if char.isdigit():
            char = "9"
        elif char.isalpha():
            char = "A" if char.isupper() else "a"
        if exact or not kinds or kinds[-1] != char:
            kinds.append(char)
    return "".join(kinds)


def _shape_rate(spec: FieldSpec, counts: T.Mapping[str, int]) -> float:
    """
    How much a column's values are written like the field's examples: a value
    counts fully when it has the shape of one of them, character by character,
    and half when only the order of digits, letters and signs is the same.
    Any short text parses as text, so this is what tells a serial number from
    a contract number when the names say nothing.
    """
    if spec.parser.kind != "str" or spec.is_long_text or not spec.examples:
        return 0.0
    examples = [example.strip() for example in spec.examples]
    exact = {value_shape(example) for example in examples}
    loose = {value_shape(example, exact=False) for example in examples}
    total = sum(counts.values())
    if not total:
        return 0.0
    score = 0.0
    for text, n in counts.items():
        if value_shape(text) in exact:
            score += n
        elif value_shape(text, exact=False) in loose:
            score += n / 2
    return score / total


def compute_evidence(
    spec: FieldSpec,
    raw_table: RawTable,
    column: str,
    fuzzy_threshold: float,
) -> CandidateEvidence:
    """
    Parse every value of a source column with the field's parser and measure the result.
    """
    spec = spec_for_column(spec, raw_table, column)
    values = raw_table.df[column].to_list()
    non_null_count = 0
    ok_count = 0
    null_count = 0
    accepted: list[tuple[str, T.Any]] = []
    failed: list[str] = []
    lengths: Counter[int] = Counter()
    texts: Counter[str] = Counter()
    distinct: set[tuple[str, T.Any]] = set()
    tally = _Conversions()
    # Values repeat a lot, so parse each one once.
    for raw, count in Counter(values).items():
        result = spec.parser.parse(raw)
        if result.is_null:
            null_count += count
            continue
        non_null_count += count
        text = raw.strip()
        # Distinct as loaded: 1200 and 1,200 are one number. A value that does
        # not read counts as written.
        texts[text] += count
        distinct.add(("value", result.value) if result.ok else ("text", text))
        lengths[len(text)] += count
        if result.ok:
            ok_count += count
            accepted.append((raw, result.value))
            tally.add(result, count)
        elif len(failed) < MAX_FAILED_EXAMPLES:
            failed.append(raw)
    parse_rate = 0.0
    if non_null_count:
        parse_rate = ok_count / non_null_count
    null_rate = 0.0
    if values:
        null_rate = null_count / len(values)
    distinct_rate = None
    if spec.is_distinct and non_null_count:
        distinct_rate = len(distinct) / non_null_count
    median_length = None
    if spec.is_long_text and non_null_count:
        median_length = statistics.median_low(lengths.elements())
    smallest = largest = None
    if spec.parser.kind in ORDERED_KINDS and accepted:
        typed = [value for _, value in accepted]
        smallest = spec.parser.to_canonical(min(typed, key=comparable))
        largest = spec.parser.to_canonical(max(typed, key=comparable))
    parsed_examples = []
    if spec.parser.kind != "str":
        step = max(1, len(accepted) / MAX_PARSED_EXAMPLES)
        places = [int(i * step) for i in range(MAX_PARSED_EXAMPLES)]
        parsed_examples = [
            ParsedExample(raw=clip_value(raw), parsed=spec.parser.to_canonical(value))
            for raw, value in (accepted[i] for i in places if i < len(accepted))
        ]
    # A repeated header was given a suffix here; judge the name in the file, or
    # two columns with the same exact name would look like one good match.
    header = raw_table.renamed_columns.get(column, column)
    name_tier, name_score = match_name(spec, header, fuzzy_threshold)
    return CandidateEvidence(
        column=column,
        name_tier=name_tier,
        name_score=name_score,
        parse_rate=parse_rate,
        null_rate=null_rate,
        distinct_rate=distinct_rate,
        median_length=median_length,
        smallest=smallest,
        largest=largest,
        parsed_examples=parsed_examples,
        failed_examples=[clip_value(raw) for raw in failed],
        converted=tally.in_words(),
        looks_typical=_looks_typical(spec, texts),
        # From counts: a difference of rates would not be exact.
        plain_parse_rate=(
            (ok_count - tally.kinds[ZERO_FRACTION]) / non_null_count
            if tally.kinds[ZERO_FRACTION]
            else None
        ),
        shape_rate=_shape_rate(spec, texts),
    )


def assess_column(
    spec: FieldSpec, raw_table: RawTable, column: str, ranking_config: RankingConfig
) -> Candidate:
    """
    Measure one source column against a field and say how well its type fits.

    A column of whole amounts as pandas writes them, 25.0, next to amounts
    with a fraction, 12.5, holds money or measures. It is no partial
    candidate of a whole number field when it would not be one without those
    whole amounts: before whole numbers were read from 12.0, it was none.
    """
    threshold = ranking_config.fuzzy_threshold_for(spec)
    evidence = compute_evidence(spec, raw_table, column, threshold)
    compatibility: Compatibility = "incompatible"
    decimals = (
        spec.parser.kind == "int"
        and not evidence.looks_typical
        and (
            evidence.parse_rate
            if evidence.plain_parse_rate is None
            else evidence.plain_parse_rate
        )
        < ranking_config.partial_parse_rate
    )
    if evidence.null_rate < 1.0:
        if evidence.parse_rate >= ranking_config.min_parse_rate_for(spec):
            compatibility = "compatible"
        elif evidence.parse_rate >= ranking_config.partial_parse_rate and not decimals:
            compatibility = "partial"
    return Candidate(**dict(evidence), compatibility=compatibility)


def _sort_key(
    evidence: CandidateEvidence, ranking_config: RankingConfig
) -> tuple[float, ...]:
    if evidence.median_length is not None:
        # Any column parses as text, so without this the shortlist of a long
        # text field would fill up with codes and names in source order.
        hinted = (
            evidence.name_tier <= 3
            or evidence.median_length >= ranking_config.long_text_chars
        )
        return (
            evidence.name_tier != 1,
            not hinted,
            -evidence.median_length,
            evidence.name_tier,
        )
    distinct_rate = evidence.distinct_rate or 0.0
    # A name match says more than the shape of the values.
    shape_rate = 0.0
    if evidence.name_tier == 4:
        shape_rate = evidence.shape_rate
    return (
        evidence.name_tier,
        -evidence.name_score,
        -shape_rate,
        not evidence.looks_typical,
        -evidence.parse_rate,
        -distinct_rate,
    )


def rank_candidates(
    spec: FieldSpec,
    raw_table: RawTable,
    ranking_config: RankingConfig,
) -> FieldContext:
    """
    The shortlist of one field, best first.

    Compatible columns come first, up to ``max_candidates`` and those that tie
    with the last of them (``max_tied``), apart from how typical their values look. Partial ones, below
    the field's ``min_parse_rate`` but not below ``partial_parse_rate``, follow
    with a limit of their own, so they never push a compatible one out. What
    does not fit on the list is named in ``further``, so that no column that
    could be the right one goes missing; only incompatible ones are dropped.
    Both parts are sorted by name tier, name score, for short text whose
    column name says nothing how much the values are written like the field's
    examples, whether the values look typical, parse rate, and, for distinct
    fields, distinct rate; ties keep source order. For long text, an exact
    name comes first, then columns that are long or have a matching name, the
    longest first.
    """
    found: dict[Compatibility, list[Candidate]] = {
        "compatible": [],
        "partial": [],
        "incompatible": [],
    }
    for column in raw_table.columns:
        candidate = assess_column(spec, raw_table, column, ranking_config)
        found[candidate.compatibility].append(candidate)
    for candidates in found.values():
        candidates.sort(key=lambda c: _sort_key(c, ranking_config))
    compatible = found["compatible"]
    kept = compatible[: ranking_config.max_candidates]
    for candidate in compatible[len(kept) :][: ranking_config.max_tied]:
        if spec.is_long_text:
            # Length says which texts are long, not which one is meant.
            stays = candidate.median_length >= ranking_config.long_text_chars
        else:
            # Typical values come first, but do not push the others off the list.
            last, this = (
                _sort_key(c.model_copy(update={"looks_typical": True}), ranking_config)
                for c in (kept[-1], candidate)
            )
            stays = this <= last
        if not stays:
            break
        kept.append(candidate)
    partial = found["partial"]
    beyond = compatible[len(kept) :]
    if ranking_config.max_partial:
        beyond += partial[ranking_config.max_partial :]
    return FieldContext(
        field_name=spec.field_name,
        candidates=kept + partial[: ranking_config.max_partial],
        further=[candidate.column for candidate in beyond],
    )


def _is_default_null(raw: str | None) -> bool:
    if raw is None:
        return True
    return raw.strip().lower() in DEFAULT_NULL_TOKENS


def profile_column(
    raw_table: RawTable,
    column: str,
    ranking_config: RankingConfig,
) -> ColumnProfile:
    """
    Profile one source column with the default null tokens.

    Samples: every row when the table has at most ``sample_size`` rows.
    Otherwise ``sample_size`` rows, drawn with a seed derived from
    ``random_seed`` and the column name and returned in row order: up to
    :data:`MAX_NULL_SAMPLES` null rows, the rest non-null, and more null rows
    when the column has too few non-null ones.

    A long text column (``long_text_chars``) gets ``long_sample_size`` rows,
    non-null ones as far as there are any, each shown up to
    ``long_sample_chars``.
    """
    values = raw_table.df[column].to_list()
    null_indexes = [i for i, raw in enumerate(values) if _is_default_null(raw)]
    non_null_indexes = [i for i, raw in enumerate(values) if not _is_default_null(raw)]
    counter = Counter(values[i].strip() for i in non_null_indexes)
    lengths = None
    if non_null_indexes:
        sizes = [len(values[i].strip()) for i in non_null_indexes]
        lengths = LengthStats(
            shortest=min(sizes), median=statistics.median_low(sizes), longest=max(sizes)
        )
    is_long = lengths is not None and lengths.median >= ranking_config.long_text_chars
    sample_size, shown_chars = ranking_config.sample_size, MAX_SHOWN_CHARS
    if is_long:
        sample_size = ranking_config.long_sample_size
        shown_chars = ranking_config.long_sample_chars
    if len(values) <= sample_size:
        chosen = list(range(len(values)))
    else:
        rng = random.Random(f"{ranking_config.random_seed}:{column}")
        n_null = 0 if is_long else min(MAX_NULL_SAMPLES, len(null_indexes))
        n_non_null = min(sample_size - n_null, len(non_null_indexes))
        n_null = sample_size - n_non_null
        chosen = rng.sample(non_null_indexes, n_non_null) + rng.sample(
            null_indexes, n_null
        )
        chosen.sort()
    return ColumnProfile(
        column=column,
        null_count=len(null_indexes),
        distinct_count=len(counter),
        lengths=lengths,
        top_values=[
            (clip_value(value), count)
            for value, count in counter.most_common(MAX_TOP_VALUES)
            if count > 1 or not is_long
        ],
        samples=[clip_value(values[i], shown_chars) for i in chosen],
    )


def build_mapping_context(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    *,
    ranking_config: RankingConfig | None = None,
) -> MappingContext:
    """
    Rank the candidates of every field and profile every source column.
    """
    if ranking_config is None:
        ranking_config = RankingConfig()
    fields = [
        rank_candidates(spec, raw_table, ranking_config)
        for spec in iter_field_specs(field_def_enum)
    ]
    columns = [
        profile_column(raw_table, column, ranking_config)
        for column in raw_table.columns
    ]
    return MappingContext(n_rows=raw_table.n_rows, fields=fields, columns=columns)
