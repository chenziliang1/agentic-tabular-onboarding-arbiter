import datetime
import enum

import polars as pl
import pytest
from pydantic import ValidationError

from onboarding_arbiter.core.candidates import (
    CandidateEvidence,
    ColumnComparison,
    FieldContext,
    MappingContext,
    RankingConfig,
    build_mapping_context,
    compare_columns,
    compute_evidence,
    match_name,
    profile_column,
    rank_candidates,
    read_column,
    value_shape,
)
from onboarding_arbiter.core.field_spec import FieldSpec
from onboarding_arbiter.core.parsers import (
    DateParser,
    DatetimeParser,
    FloatParser,
    IntParser,
    StrParser,
)
from onboarding_arbiter.core.read_table import RawTable
from onboarding_arbiter.core.templating import describe_model
from tests.fixtures import order_date_spec, order_id_spec, write_table

ORDER_ID = FieldSpec(
    field_name="order_id",
    display_name="Order ID",
    description="Order number.",
    parser=StrParser(),
    required=True,
    is_nullable=False,
    is_distinct=True,
    is_identifier=True,
    candidate_columns=("order no",),
    keywords=("order",),
)
QUANTITY = FieldSpec(
    field_name="quantity",
    display_name="Quantity",
    description="Cases sold.",
    parser=IntParser(),
    required=True,
    candidate_columns=("qty",),
    keywords=("units",),
)
ORDER_DATE = FieldSpec(
    field_name="order_date",
    display_name="Order Date",
    description="Order date.",
    parser=DateParser(formats=("%Y-%m-%d",)),
    required=True,
)


class Fields(enum.Enum):
    order_id = ORDER_ID
    quantity = QUANTITY
    order_date = ORDER_DATE


@pytest.fixture
def table(tmp_path) -> RawTable:
    return write_table(
        tmp_path,
        "Order No.\tQty\tTotal Units\tOrdr Dt\tNotes\tEmpty\n"
        "A1\t3\t3\t2026-10-01\tx\t\n"
        "A2\t4\tfour\t2026-10-02\t\t\n"
        "A2\tN/A\t5\tbad\ty\t\n"
        "A4\t12.5\t6\t2026-10-04\tz\tN/A\n",
    )


def test_ranking_config_bounds():
    with pytest.raises(ValidationError):
        RankingConfig(min_parse_rate=1.5)
    with pytest.raises(ValidationError):
        RankingConfig(max_candidates=0)


def test_ranking_config_resolves_field_overrides():
    config = RankingConfig(min_parse_rate=0.8, fuzzy_threshold=0.75)
    assert config.min_parse_rate_for(QUANTITY) == 0.8
    assert config.fuzzy_threshold_for(QUANTITY) == 0.75
    # An override of 0.0 is a real value, not "unset".
    zero = QUANTITY.model_copy(update={"min_parse_rate": 0.0, "fuzzy_threshold": 0.0})
    assert config.min_parse_rate_for(zero) == 0.0
    assert config.fuzzy_threshold_for(zero) == 0.0


@pytest.mark.parametrize(
    "spec, column, tier",
    [
        (ORDER_ID, "ORDER-NO", 1),  # candidate column
        (ORDER_ID, "orderId", 1),  # field name
        (ORDER_ID, "Order ID", 1),  # display name
        (ORDER_ID, "Order Date", 2),  # keyword token
        (ORDER_ID, "Reorder", 4),  # keyword is a token, not a substring
        (QUANTITY, "Total Units", 2),
        (QUANTITY, "#", 4),  # empty compact never matches tier 1
        (ORDER_DATE, "Ordr Dt", 3),  # fuzzy
        (ORDER_DATE, "Notes", 4),
    ],
)
def test_match_name(spec, column, tier):
    name_tier, name_score = match_name(spec, column, fuzzy_threshold=0.75)
    assert name_tier == tier
    if tier in (1, 2):
        assert name_score == 1.0
    elif tier == 3:
        assert 0.75 <= name_score < 1.0
    else:
        assert name_score == 0.0


def test_match_name_symbol_keyword():
    spec = ORDER_ID.model_copy(update={"keywords": ("#",)})
    assert match_name(spec, "Ref #", fuzzy_threshold=0.75)[0] == 4


def test_profile_none_cells():
    """
    Excel files can produce None cells; they count as null.
    """
    df = pl.DataFrame({"_row_no": [1, 2], "V": ["a", None]})
    table = RawTable(source_path="a.xlsx", df=df, columns=["V"])
    profile = profile_column(table, "V", RankingConfig())
    assert profile.null_count == 1
    assert profile.samples == ["a", None]


class TestComputeEvidence:
    def test_counts(self, table):
        evidence = compute_evidence(QUANTITY, table, "Qty", fuzzy_threshold=0.75)
        assert isinstance(evidence, CandidateEvidence)
        assert evidence.name_tier == 1
        assert evidence.parse_rate == pytest.approx(2 / 3)
        assert evidence.null_rate == pytest.approx(1 / 4)
        assert evidence.distinct_rate is None
        assert evidence.failed_examples == ["12.5"]

    def test_distinct_rate(self, table):
        evidence = compute_evidence(ORDER_ID, table, "Order No.", fuzzy_threshold=0.75)
        assert evidence.distinct_rate == pytest.approx(3 / 4)

    def test_distinct_rate_compares_values_as_read(self, tmp_path):
        """1200 and 1,200 are one number, as loading and the checks count them."""
        spec = order_id_spec(parser=IntParser())
        table = write_table(tmp_path, "ID\n1200\n1,200\n1300\nx\nx\n")
        evidence = compute_evidence(spec, table, "ID", fuzzy_threshold=0.75)
        assert evidence.distinct_rate == pytest.approx(3 / 5)

    def test_all_null_column(self, table):
        evidence = compute_evidence(ORDER_ID, table, "Empty", fuzzy_threshold=0.75)
        assert evidence.parse_rate == 0.0
        assert evidence.null_rate == 1.0
        assert evidence.distinct_rate is None

    def test_failed_examples_are_distinct_and_capped(self, tmp_path):
        rows = "".join(f"x{i % 7}\n" for i in range(20))
        table = write_table(tmp_path, "Qty\n" + rows)
        evidence = compute_evidence(QUANTITY, table, "Qty", fuzzy_threshold=0.75)
        assert evidence.failed_examples == ["x0", "x1", "x2", "x3", "x4"]

    def test_empty_table(self, tmp_path):
        table = write_table(tmp_path, "Qty\n")
        evidence = compute_evidence(QUANTITY, table, "Qty", fuzzy_threshold=0.75)
        assert evidence.parse_rate == 0.0
        assert evidence.null_rate == 0.0


class TestRankCandidates:
    def test_filter_and_order(self, table):
        config = RankingConfig()
        columns = [
            e.column for e in rank_candidates(QUANTITY, table, config).candidates
        ]
        # Qty parses 2/3 < 0.8 and Total Units 3/4 < 0.8: both doubtful.
        assert columns == ["Qty", "Total Units"]
        config = RankingConfig(max_partial=0)
        assert rank_candidates(QUANTITY, table, config).candidates == []
        config = RankingConfig(min_parse_rate=0.6)
        columns = [
            e.column for e in rank_candidates(QUANTITY, table, config).candidates
        ]
        assert columns == ["Qty", "Total Units"]

    def test_field_overrides(self, table):
        spec = QUANTITY.model_copy(update={"min_parse_rate": 0.6})
        columns = [
            e.column for e in rank_candidates(spec, table, RankingConfig()).candidates
        ]
        assert columns == ["Qty", "Total Units"]
        strict = ORDER_DATE.model_copy(
            update={"min_parse_rate": 0.6, "fuzzy_threshold": 0.99}
        )
        evidence = rank_candidates(strict, table, RankingConfig()).candidates
        assert [(e.column, e.name_tier) for e in evidence] == [("Ordr Dt", 4)]

    def test_distinct_rate_breaks_ties(self, tmp_path):
        table = write_table(tmp_path, "Name\tRef\nx\tR1\nx\tR2\ny\tR3\n")
        columns = [
            e.column
            for e in rank_candidates(ORDER_ID, table, RankingConfig()).candidates
        ]
        assert columns == ["Ref", "Name"]

    def test_max_candidates(self, table):
        config = RankingConfig(max_candidates=2)
        assert len(rank_candidates(ORDER_ID, table, config).candidates) == 2


class TestTies:
    """Columns that rank the same are not cut by their place in the file."""

    def fields(self, tmp_path, n_columns, **config):
        header = "\t".join(["Qty", *(f"N{i}" for i in range(n_columns))])
        table = write_table(tmp_path, f"{header}\n" + "\t".join("1" * (n_columns + 1)))
        return rank_candidates(QUANTITY, table, RankingConfig(**config))

    def test_ties_with_the_last_one_are_kept(self, tmp_path):
        field = self.fields(tmp_path, 11)
        assert (len(field.candidates), len(field.further)) == (12, 0)

    def test_up_to_a_limit(self, tmp_path):
        field = self.fields(tmp_path, 30)
        assert (len(field.candidates), len(field.further)) == (15, 16)
        field = self.fields(tmp_path, 30, max_tied=0)
        assert (len(field.candidates), len(field.further)) == (7, 24)

    def test_a_lower_rank_is_still_cut(self, tmp_path):
        field = self.fields(tmp_path, 5, max_candidates=1)
        assert [c.column for c in field.candidates] == ["Qty"]
        assert field.further == [f"N{i}" for i in range(5)]


class TestHowValuesAreWritten:
    """When the names say nothing, the values decide who is on the shortlist."""

    def table(self, tmp_path):
        numbers = [f"No {i}" for i in range(20)]
        rows = [
            [*(str(1000 + r + i) for i in range(20)), f"{r}.50", "x" * 101]
            for r in range(10)
        ]
        lines = ["\t".join(cells) for cells in [[*numbers, "Sum 1", "Memo"], *rows]]
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def test_amounts_come_before_whole_numbers(self, tmp_path):
        spec = FieldSpec(
            field_name="amount",
            display_name="Amount",
            description="Order total.",
            parser=FloatParser(),
            required=True,
        )
        field = rank_candidates(spec, self.table(tmp_path), RankingConfig())
        assert field.candidates[0].column == "Sum 1"
        # The others may still hold amounts: none goes missing.
        assert len(field.candidates) + len(field.further) == 21

    def test_whole_amounts_keep_their_place_while_there_is_room(self, tmp_path):
        """Typical values go first, but they do not shorten the list."""
        lines = [
            "Held\tSum 1\tSum 2",
            *(f"{150 + r}\t{r}.50\t{r}.25" for r in range(10)),
        ]
        table = write_table(tmp_path, "\n".join(lines) + "\n")
        spec = FieldSpec(
            field_name="deposit",
            display_name="Deposit",
            description="Deposit held.",
            parser=FloatParser(),
            required=False,
        )
        field = rank_candidates(spec, table, RankingConfig())
        assert [c.column for c in field.candidates] == ["Sum 1", "Sum 2", "Held"]
        assert field.further == []

    def test_sentences_are_the_last_to_be_codes(self, tmp_path):
        spec = ORDER_ID.model_copy(update={"is_distinct": False})
        field = rank_candidates(spec, self.table(tmp_path), RankingConfig())
        assert field.further[-1] == "Memo"

    def test_agents_are_not_shown_it(self, tmp_path):
        field = rank_candidates(ORDER_ID, self.table(tmp_path), RankingConfig())
        assert "looks_typical" not in field.model_dump_json()
        assert "looks_typical" not in describe_model(FieldContext)


class TestShapeOfExamples:
    """Short text whose name says nothing is ranked by how it is written."""

    SPEC = FieldSpec(
        field_name="plate",
        display_name="Plate",
        description="Number on the plate of the van.",
        parser=StrParser(),
        required=False,
        keywords=("plate",),
        examples=("KX-4471", "BD-0938"),
    )

    def table(self, tmp_path, extra: dict[str, list[str]], n_codes=20, n_rows=6):
        # Codes and words that parse as text just as well, ahead in the file.
        columns = {
            f"Ref {i}": [f"R{i}C{100 + r}" for r in range(n_rows)]
            for i in range(n_codes)
        }
        columns["Remark"] = [f"looked fine {r}" for r in range(n_rows)]
        columns.update(extra)
        lines = ["\t".join(columns)]
        lines += [
            "\t".join(values[r] for values in columns.values()) for r in range(n_rows)
        ]
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def test_the_right_column_comes_first_from_the_end_of_the_file(self, tmp_path):
        van = [
            f"{a}{b}-{1000 + r * 37}"
            for r, (a, b) in enumerate(["MN", "TE", "QA", "ZR", "PL", "HU"])
        ]
        field = rank_candidates(
            self.SPEC, self.table(tmp_path, {"Van": van}), RankingConfig()
        )
        assert field.candidates[0].column == "Van"

    def test_without_examples_the_file_order_stays(self, tmp_path):
        """Nothing to compare with: the column is only named in further."""
        van = [f"MN-{1000 + r}" for r in range(6)]
        spec = self.SPEC.model_copy(update={"examples": ()})
        field = rank_candidates(
            spec, self.table(tmp_path, {"Van": van}), RankingConfig()
        )
        assert "Van" in field.further

    def test_the_same_length_counts_more(self, tmp_path):
        extra = {
            "Short": [f"M-{r}" for r in range(6)],
            "Van": [f"MN-{1000 + r}" for r in range(6)],
            "Mixed": ["MN-1000", "MN-1001", "MN-1002", "MN-1003", "x", "y"],
        }
        field = rank_candidates(self.SPEC, self.table(tmp_path, extra), RankingConfig())
        assert [c.column for c in field.candidates[:3]] == ["Van", "Mixed", "Short"]

    def test_a_name_still_comes_first(self, tmp_path):
        extra = {
            "Plate Info": ["fleet"] * 6,
            "Van": [f"MN-{1000 + r}" for r in range(6)],
        }
        field = rank_candidates(self.SPEC, self.table(tmp_path, extra), RankingConfig())
        assert [c.column for c in field.candidates[:2]] == ["Plate Info", "Van"]

    def test_only_short_text(self, tmp_path):
        table = write_table(tmp_path, "A\n12\n")
        spec = QUANTITY.model_copy(update={"examples": ("12",)})
        assert compute_evidence(spec, table, "A", 0.75).shape_rate == 0.0
        spec = self.SPEC.model_copy(update={"examples": ("12",)})
        assert compute_evidence(spec, table, "A", 0.75).shape_rate == 1.0

    def test_agents_are_not_shown_it(self, tmp_path):
        field = rank_candidates(self.SPEC, self.table(tmp_path, {}), RankingConfig())
        assert "shape_rate" not in field.model_dump_json()
        assert "shape_rate" not in describe_model(FieldContext)


@pytest.mark.parametrize(
    "text, exact, shape",
    [
        ("43K233618", True, "99A999999"),
        ("43K233618", False, "9A9"),
        ("Fjord Farms 86", False, "Aa Aa 9"),
        ("订单A-12", True, "aaA-99"),
    ],
)
def test_value_shape(text, exact, shape):
    assert value_shape(text, exact=exact) == shape


class TestPartialCandidates:
    """Columns whose values only partly parse are kept, and marked as doubtful."""

    def table(self, tmp_path, n_partial=1, n_full=1):
        # Of ten values, a partial column has six whole numbers.
        header = [f"Mixed {i}" for i in range(n_partial)]
        header += [f"Full {i}" for i in range(n_full)] + ["Rare", "Word"]
        rows = [
            [
                *(str(i) if i < 6 else "n.b." for _ in range(n_partial)),
                *(str(i) for _ in range(n_full)),
                "1" if i == 0 else "x",
                "word",
            ]
            for i in range(10)
        ]
        lines = ["\t".join(cells) for cells in [header, *rows]]
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def test_marked_and_after_the_compatible_ones(self, tmp_path):
        field = rank_candidates(QUANTITY, self.table(tmp_path), RankingConfig())
        assert [(c.column, c.compatibility) for c in field.candidates] == [
            ("Full 0", "compatible"),
            ("Mixed 0", "partial"),
        ]
        assert field.candidates[1].parse_rate == pytest.approx(0.6)

    def test_an_exact_name_does_not_lift_a_partial_one(self, tmp_path):
        spec = QUANTITY.model_copy(update={"candidate_columns": ("mixed 0",)})
        field = rank_candidates(spec, self.table(tmp_path), RankingConfig())
        assert [c.column for c in field.candidates] == ["Full 0", "Mixed 0"]

    def test_they_have_a_limit_of_their_own(self, tmp_path):
        table = self.table(tmp_path, n_partial=5, n_full=9)
        field = rank_candidates(QUANTITY, table, RankingConfig())
        kinds = [c.compatibility for c in field.candidates]
        assert kinds == ["compatible"] * 9 + ["partial"] * 3

    @pytest.mark.parametrize("lowest, listed", [(0.1, True), (0.11, False)])
    def test_lowest_rate(self, tmp_path, lowest, listed):
        config = RankingConfig(partial_parse_rate=lowest)
        field = rank_candidates(QUANTITY, self.table(tmp_path), config)
        assert ("Rare" in [c.column for c in field.candidates]) == listed

    def test_empty_columns_are_never_listed(self, table):
        config = RankingConfig(min_parse_rate=0.0, partial_parse_rate=0.0)
        field = rank_candidates(QUANTITY, table, config)
        assert "Empty" not in [c.column for c in field.candidates]


class TestZeroFraction:
    def test_a_whole_number_column_written_by_pandas(self, tmp_path):
        """A column of 1.0 to 7.0 holds whole numbers, converted as such."""
        rows = "".join(f"{i}.0\t{i}.5\n" for i in range(1, 8))
        table = write_table(tmp_path, "Units\tHalf\n" + rows + "\t\n", "a.csv")
        field = rank_candidates(QUANTITY, table, RankingConfig())
        assert [c.column for c in field.candidates] == ["Units"]
        units = field.candidates[0]
        assert units.compatibility == "compatible"
        assert units.parse_rate == 1.0
        assert units.converted == "all: trailing .0 removed (7)"
        assert read_column(QUANTITY, table, "Units").in_words() == (
            "all 7 converted: trailing .0 removed (7)"
        )

    def test_whole_amounts_are_no_counts(self, tmp_path):
        """
        Money of whole amounts, 25.00, does not read as whole numbers: with
        no other column, code would load it as a count.
        """
        fees = [f"Fee {i}" for i in range(9)]
        codes = [f"Code {i}" for i in range(7)]
        rows = [
            [
                *(f"{(r + i) * 25}.00" for i in range(9)),
                *(str(100 + r * 3 + i) for i in range(7)),
                str(r % 9 + 1),
            ]
            for r in range(20)
        ]
        lines = [",".join(cells) for cells in [[*fees, *codes, "Span"], *rows]]
        table = write_table(tmp_path, "\n".join(lines) + "\n", "a.csv")
        field = rank_candidates(QUANTITY, table, RankingConfig())
        listed = [c.column for c in field.candidates]
        assert listed == [*codes, "Span"]
        assert not set(fees) & set(field.further)

    def test_money_is_no_partial_candidate(self, tmp_path):
        """Some of its amounts may read as whole numbers, as pandas writes them."""
        rows = "".join(f"{i}.0\n{i}.50\n" for i in range(1, 6))
        table = write_table(tmp_path, "Price\n" + rows, "a.csv")
        assert compute_evidence(QUANTITY, table, "Price", 0.75).parse_rate == 0.5
        field = rank_candidates(QUANTITY, table, RankingConfig())
        assert field.candidates == []
        assert field.further == []

    def test_whole_numbers_with_some_fractions_are_one(self, tmp_path):
        """Written mostly without a point, they are whole numbers with bad values."""
        rows = "".join(f"{i}\n{i + 10}\n{i}.5\n" for i in range(1, 6))
        table = write_table(tmp_path, "Units\n" + rows, "a.csv")
        field = rank_candidates(QUANTITY, table, RankingConfig())
        assert [c.compatibility for c in field.candidates] == ["partial"]


class TestParsedValues:
    def test_dates(self, tmp_path):
        spec = ORDER_DATE.model_copy(
            update={"parser": DateParser(formats=("%m/%d/%Y", "%Y-%m-%d"))}
        )
        table = write_table(tmp_path, "D\n10/02/2026\n2025-12-31\nsoon\n10/02/2026\n")
        evidence = compute_evidence(spec, table, "D", fuzzy_threshold=0.75)
        assert [(e.raw, e.parsed) for e in evidence.parsed_examples] == [
            ("10/02/2026", "2026-10-02"),
            ("2025-12-31", "2025-12-31"),
        ]
        # By value: as text, 10/02/2026 would come first.
        assert (evidence.smallest, evidence.largest) == ("2025-12-31", "2026-10-02")

    def test_examples_are_spread_over_the_file(self, tmp_path):
        rows = "".join(f"{i:,}\n" for i in range(1000, 1100))
        table = write_table(tmp_path, "Qty\n" + rows)
        evidence = compute_evidence(QUANTITY, table, "Qty", fuzzy_threshold=0.75)
        assert [e.parsed for e in evidence.parsed_examples] == [
            "1000",
            "1020",
            "1040",
            "1060",
            "1080",
        ]
        assert evidence.parsed_examples[0].raw == "1,000"
        assert (evidence.smallest, evidence.largest) == ("1000", "1099")

    def test_text_is_not_repeated(self, table):
        evidence = compute_evidence(ORDER_ID, table, "Notes", fuzzy_threshold=0.75)
        assert evidence.parsed_examples == []
        assert evidence.smallest is None

    def test_nothing_parses(self, table):
        evidence = compute_evidence(QUANTITY, table, "Notes", fuzzy_threshold=0.75)
        assert (evidence.smallest, evidence.parsed_examples) == (None, [])


LONG = "The lift stopped between two floors and the doors would not open. " * 5


class TestLongText:
    """Every column parses as text, so length ranks them and is reported."""

    SPEC = FieldSpec(
        field_name="problem",
        display_name="Problem",
        description="What went wrong.",
        parser=StrParser(),
        required=True,
        is_long_text=True,
        keywords=("problem",),
    )

    def table(self, tmp_path, n_rows=10, n_codes=12):
        header = [f"Code {i}" for i in range(n_codes)]
        header += ["Problem type", "Remarks", "Essay"]
        rows = [
            [*(f"c{i}" for i in range(n_codes)), "leak", f"{row} {LONG}", LONG * 2]
            for row in range(n_rows)
        ]
        lines = ["\t".join(cells) for cells in [header, *rows]]
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def test_long_columns_come_before_codes(self, tmp_path):
        field = rank_candidates(self.SPEC, self.table(tmp_path), RankingConfig())
        columns = [e.column for e in field.candidates]
        # The two long ones, then the one whose name matches, then the rest.
        assert columns[:3] == ["Essay", "Remarks", "Problem type"]
        assert len(columns) == 7
        assert len(field.further) == 8
        assert field.candidates[2].median_length == len("leak")

    def test_no_long_column_is_cut(self, tmp_path):
        """Not the longest text need be the right one."""
        header = [f"Text {i}" for i in range(10)]
        row = [LONG * (i + 1) for i in range(10)]
        table = write_table(tmp_path, "\t".join(header) + "\n" + "\t".join(row) + "\n")
        field = rank_candidates(self.SPEC, table, RankingConfig())
        assert field.candidates[-1].column == "Text 0"
        assert field.further == []

    def test_an_exact_name_still_comes_first(self, tmp_path):
        spec = self.SPEC.model_copy(update={"candidate_columns": ("code 3",)})
        field = rank_candidates(spec, self.table(tmp_path), RankingConfig())
        assert [e.column for e in field.candidates][:2] == ["Code 3", "Essay"]

    def test_length_is_only_measured_for_long_text(self, table):
        evidence = compute_evidence(ORDER_ID, table, "Notes", fuzzy_threshold=0.75)
        assert evidence.median_length is None

    def test_all_null(self, table):
        evidence = compute_evidence(self.SPEC, table, "Empty", fuzzy_threshold=0.75)
        assert evidence.median_length is None
        assert profile_column(table, "Empty", RankingConfig()).lengths is None

    def test_profile_shows_fewer_but_longer_samples(self, tmp_path):
        table = self.table(tmp_path, n_rows=30)
        profile = profile_column(table, "Remarks", RankingConfig())
        assert len(profile.samples) == 6
        assert all(sample.strip().endswith("open.") for sample in profile.samples)
        assert profile.top_values == []  # no value repeats
        assert profile.lengths.median == len(f"10 {LONG}".strip())
        assert profile.lengths.shortest == profile.lengths.median - 1
        repeated = profile_column(table, "Essay", RankingConfig())
        assert [count for _, count in repeated.top_values] == [30]
        codes = profile_column(table, "Code 0", RankingConfig())
        assert (len(codes.samples), codes.lengths.median) == (20, 2)

    def test_very_long_samples_are_cut(self, tmp_path):
        table = self.table(tmp_path, n_rows=30)
        config = RankingConfig(long_sample_chars=250)
        sample = profile_column(table, "Remarks", config).samples[0]
        assert sample[250:].startswith("… [")

    def test_empty_cells_are_not_sampled(self, tmp_path):
        rows = "".join(f'{i} {LONG}\n""\n' for i in range(10))
        path_table = write_table(tmp_path, "Remarks\n" + rows, name="a.csv")
        profile = profile_column(path_table, "Remarks", RankingConfig())
        assert profile.null_count == 10
        assert all(profile.samples)


class TestProfileColumn:
    def test_small_table_keeps_every_row(self, table):
        profile = profile_column(table, "Order No.", RankingConfig())
        assert profile.null_count == 0
        assert profile.distinct_count == 3
        assert profile.top_values[0] == ("A2", 2)
        assert profile.samples == ["A1", "A2", "A2", "A4"]

    def test_nulls(self, table):
        profile = profile_column(table, "Notes", RankingConfig())
        assert profile.null_count == 1
        assert profile.samples == ["x", "", "y", "z"]

    def test_sampling(self, tmp_path):
        values = [str(i) if i % 4 else "" for i in range(1, 41)]
        table = write_table(tmp_path, "V\n" + "\n".join(values) + "\n")
        config = RankingConfig(sample_size=10)
        profile = profile_column(table, "V", config)
        assert len(profile.samples) == 10
        assert sum(1 for v in profile.samples if v == "") == 2
        assert (
            profile_column(table, "V", config).samples == profile.samples
        )  # reproducible
        order = [values.index(v) for v in profile.samples if v]
        assert order == sorted(order)

    def test_sampling_with_few_non_null(self, tmp_path):
        values = ["a", "b"] + [""] * 10
        table = write_table(tmp_path, "V\n" + "\n".join(values) + "\n")
        profile = profile_column(table, "V", RankingConfig(sample_size=5))
        assert sorted(v for v in profile.samples if v) == ["a", "b"]
        assert len(profile.samples) == 5


def test_build_mapping_context(table):
    context = build_mapping_context(Fields, table)
    assert isinstance(context, MappingContext)
    assert context.n_rows == 4
    assert [f.field_name for f in context.fields] == [
        "order_id",
        "quantity",
        "order_date",
    ]
    assert context.fields[0].candidates[0].column == "Order No."
    assert [c.column for c in context.columns] == table.columns
    assert MappingContext.model_validate_json(context.model_dump_json()) == context


class TestCompareColumns:
    def test_dates(self, tmp_path):
        table = write_table(
            tmp_path,
            "A\tB\n2026-10-01\t2026-10-02\n2026-10-03\t2026-10-03\n2026-10-05\t2026-10-04\nbad\t2026-10-01\n",
        )
        comparison = compare_columns(ORDER_DATE, table, "A", "B")
        assert isinstance(comparison, ColumnComparison)
        assert comparison.ordered is True
        assert comparison.counts == {
            "a_less_than_b": 1,
            "a_equal_b": 1,
            "a_greater_than_b": 1,
        }
        assert comparison.not_comparable == 1
        assert comparison.compared_rows == 3
        assert comparison.examples["a_less_than_b"][0].row_no == 1
        assert comparison.summary() == (
            "`A` is earlier than `B` in 1 rows, the same in 1, and later in 1; 1 rows could not be compared."
        )

    def test_numbers(self, tmp_path):
        table = write_table(tmp_path, "A\tB\n1\t2\n")
        comparison = compare_columns(QUANTITY, table, "A", "B")
        assert (
            comparison.summary()
            == "`A` is smaller than `B` in 1 rows, the same in 0, and larger in 0."
        )

    def test_unordered(self, tmp_path):
        table = write_table(tmp_path, "A\tB\nx\tx\ny\tz\n")
        comparison = compare_columns(ORDER_ID, table, "A", "B")
        assert comparison.ordered is False
        assert comparison.counts == {"a_equal_b": 1, "a_differs_from_b": 1}
        assert comparison.summary() == "`A` equals `B` in 1 rows and differs in 1."

    def test_examples_capped(self, tmp_path):
        table = write_table(tmp_path, "A\tB\n" + "1\t2\n" * 10)
        assert (
            len(compare_columns(QUANTITY, table, "A", "B").examples["a_less_than_b"])
            == 3
        )


@pytest.mark.parametrize(
    "timezone, value",
    [
        ("America/New_York", "9999-12-31 23:59:59"),
        ("Asia/Shanghai", "0001-01-01 00:00:00"),
    ],
)
def test_the_ends_of_the_calendar_do_not_break_a_timezone(tmp_path, timezone, value):
    """ "No end date" is often written as the last second of the calendar."""
    parser = DatetimeParser(
        formats=("%Y-%m-%d %H:%M:%S",),
        timezone=timezone,
        earliest=datetime.date.min,  # a field that takes them as dates
        latest=datetime.date.max,
    )
    spec = order_date_spec(parser=parser)
    table = write_table(tmp_path, f"Until\tAt\n{value}\t2026-10-01 10:00:00\n")
    field = rank_candidates(spec, table, RankingConfig())
    assert [c.column for c in field.candidates] == ["Until", "At"]
    counts = compare_columns(spec, table, "Until", "At").counts
    later = value.startswith("9999")
    assert counts["a_greater_than_b"] == later


WEIGHT = FieldSpec(
    field_name="weight",
    display_name="Weight",
    description="Weight in kg.",
    parser=FloatParser(units={"kg": 1, "t": 1000, "lb": 0.45359237}),
    required=False,
)
REVENUE = FieldSpec(
    field_name="revenue",
    display_name="Revenue",
    description="Revenue.",
    parser=FloatParser(units={"K": 1000}),
    required=False,
)


class TestConversions:
    """Whether the values of a column were used as written, or converted."""

    def test_none_is_left_out(self, table):
        evidence = compute_evidence(QUANTITY, table, "Total Units", 0.75)
        assert evidence.converted == ""
        assert "converted" not in evidence.model_dump()
        assert "converted" not in evidence.model_dump_json()
        assert evidence.read_in_words() == "as written"

    def test_counted_by_value_and_kind(self, tmp_path):
        table = write_table(tmp_path, "Qty\n1,200\n1,200\n7\n 8 \nbad\nN/A\n2,000\n7\n")
        evidence = compute_evidence(QUANTITY, table, "Qty", 0.75)
        # Six values parse: three with a separator, one with spaces around.
        assert evidence.converted == (
            "67%: thousands separators removed (3), whitespace trimmed (1)"
        )
        assert evidence.model_dump()["converted"] == evidence.converted
        assert evidence.read_in_words() == (
            "67% converted: thousands separators removed (3), whitespace trimmed (1)"
        )

    def test_all_converted(self, tmp_path):
        table = write_table(tmp_path, "Qty\n1,200\n2,000\n")
        evidence = compute_evidence(QUANTITY, table, "Qty", 0.75)
        assert evidence.converted == "all: thousands separators removed (2)"

    def test_shares_near_the_ends_are_not_rounded_away(self, tmp_path):
        rows = "1,200\n" + "7\n" * 299
        table = write_table(tmp_path, "Qty\n" + rows)
        evidence = compute_evidence(QUANTITY, table, "Qty", 0.75)
        assert evidence.converted.startswith("<1%: ")
        table = write_table(tmp_path, "Qty\n7\n" + "1,200\n" * 299, name="b.tsv")
        evidence = compute_evidence(QUANTITY, table, "Qty", 0.75)
        assert evidence.converted.startswith(">99%: ")

    def test_nothing_parses(self, table):
        evidence = compute_evidence(QUANTITY, table, "Notes", 0.75)
        assert evidence.converted == ""
        assert evidence.read_in_words() == ""

    def test_a_unit_from_the_header(self, tmp_path):
        table = write_table(tmp_path, "Weight (lb)\tWeight (kg)\n10\t10\n2 t\t3\n")
        pounds = compute_evidence(WEIGHT, table, "Weight (lb)", 0.75)
        assert pounds.converted == (
            "all: header unit lb converted to kg (x0.45359237) (1), "
            "unit t converted to kg (x1000) (1)"
        )
        assert pounds.largest == "2000.0"
        assert read_column(WEIGHT, table, "Weight (lb)").conversions == {
            "header unit lb converted to kg (x0.45359237)": 1,
            "unit t converted to kg (x1000)": 1,
        }
        # The field's own unit in the header changes no number.
        kilos = compute_evidence(WEIGHT, table, "Weight (kg)", 0.75)
        assert kilos.converted == ""

    def test_a_scale_from_the_header(self, tmp_path):
        table = write_table(tmp_path, "Revenue (K)\tRevenue\n1.5\t1.5\n2 K\t2 K\n")
        scaled = compute_evidence(REVENUE, table, "Revenue (K)", 0.75)
        assert scaled.converted == (
            "all: header scale K applied (x1000) (1), scale K applied (x1000) (1)"
        )
        plain = compute_evidence(REVENUE, table, "Revenue", 0.75)
        assert plain.converted == "50%: scale K applied (x1000) (1)"
        assert (scaled.smallest, plain.smallest) == ("1500.0", "1.5")

    def test_ranking_does_not_weigh_them(self, tmp_path):
        # The same values, once with separators: file order decides alone.
        table = write_table(tmp_path, "A\tB\n1,200\t1200\n1,300\t1300\n")
        ranked = rank_candidates(QUANTITY, table, RankingConfig())
        assert [c.column for c in ranked.candidates] == ["A", "B"]
        assert ranked.candidates[0].converted

    def test_shown_to_the_agents(self):
        described = describe_model(CandidateEvidence)
        assert "`converted`" in described
        assert "separators removed (120)" in described

    def test_read_column(self, tmp_path):
        table = write_table(tmp_path, "Qty\n1,200\n7\n\nbad\n")
        reading = read_column(QUANTITY, table, "Qty")
        assert (reading.parsed, reading.converted) == (2, 1)
        assert (
            reading.in_words() == "1 of 2 converted: thousands separators removed (1)"
        )
        plain = read_column(QUANTITY, write_table(tmp_path, "Q\n7\n", "b.tsv"), "Q")
        assert plain.in_words() == "as written"
        nothing = read_column(QUANTITY, table, "Qty").model_copy(
            update={"parsed": 0, "converted": 0, "conversions": {}}
        )
        assert nothing.in_words() == ""
        every = read_column(QUANTITY, write_table(tmp_path, "Q\n1,200\n", "c.tsv"), "Q")
        assert every.in_words() == "all 1 converted: thousands separators removed (1)"


def test_whole_amounts_next_to_plain_numbers_stay_partial(tmp_path):
    """3.00 does not read as a whole number; the plain numbers beside it do."""
    rows = "".join(f"{i}.00\n" for i in range(1, 7)) + "".join(
        f"{i}\n" for i in range(4)
    )
    table = write_table(tmp_path, "Quantity\n" + rows, "a.csv")
    field = rank_candidates(QUANTITY, table, RankingConfig())
    assert [c.compatibility for c in field.candidates] == ["partial"]


@pytest.mark.parametrize(("plain", "zeros", "cents"), [(2, 1, 7), (4, 3, 13)])
def test_the_partial_edge_counts_values_not_rates(tmp_path, plain, zeros, cents):
    """
    Read 20% without the lone .0 values: partial, as before 12.0 was read,
    whatever rounding the rates would give.
    """
    rows = [str(i + 1) for i in range(plain)]
    rows += [f"{i + 5}.0" for i in range(zeros)] + [f"{i + 1}.50" for i in range(cents)]
    table = write_table(tmp_path, "Cases Sold\n" + "\n".join(rows) + "\n", "a.csv")
    field = rank_candidates(QUANTITY, table, RankingConfig())
    assert [c.compatibility for c in field.candidates] == ["partial"]
