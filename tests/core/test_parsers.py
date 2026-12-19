import datetime
import zoneinfo

import polars as pl
import pytest
from pydantic import TypeAdapter, ValidationError

from onboarding_arbiter.core.parsers import (
    DEFAULT_NULL_TOKENS,
    AnyParser,
    BoolParser,
    DateParser,
    DatetimeParser,
    EnumParser,
    FloatParser,
    IntParser,
    ParseResult,
    StrParser,
)

STATUS_PARSER = EnumParser(
    values=("COMPLETED", "CANCELLED", "RETURNED"),
    value_map={"done": "COMPLETED", "void": "CANCELLED"},
    keyword_map={
        "shipped": "COMPLETED",
        "cancelled": "CANCELLED",
        "returned": "RETURNED",
        "refund": "RETURNED",
        "取消": "CANCELLED",
    },
)


def assert_ok(result: ParseResult, value):
    assert result.ok is True
    assert result.is_null is False
    assert result.value == value
    assert result.error is None


def assert_failed(result: ParseResult):
    assert result.ok is False
    assert result.value is None
    assert result.error


class TestParseResult:
    def test_constructors(self):
        assert_ok(ParseResult.success(1), 1)
        null = ParseResult.null()
        assert null.ok is True
        assert null.is_null is True
        assert null.value is None
        assert_failed(ParseResult.failure("bad"))


class TestNullHandling:
    @pytest.mark.parametrize(
        "raw", [None, "", "   ", "N/A", " null ", "-", "None", "na"]
    )
    def test_null_tokens(self, raw):
        result = IntParser().parse(raw)
        assert result.ok is True
        assert result.is_null is True

    def test_custom_null_tokens(self):
        parser = IntParser(null_tokens=("?",))
        assert parser.parse("?").is_null is True
        assert parser.parse("").is_null is True  # empty is always null
        assert_failed(parser.parse("N/A"))

    def test_default_tokens(self):
        assert "n/a" in DEFAULT_NULL_TOKENS

    def test_canonical_none(self):
        parser = IntParser()
        assert parser.to_canonical(None) is None
        assert parser.from_canonical(None) is None


class TestStrParser:
    def test_parse(self):
        assert_ok(StrParser().parse("  SO-1001 "), "SO-1001")
        assert StrParser().describe() == "text"
        assert StrParser().dtype() == pl.String()

    def test_regex(self):
        parser = StrParser(regex=r"ORD-\d{3}")
        assert_ok(parser.parse("ORD-123"), "ORD-123")
        assert_failed(parser.parse("ORD-1234"))
        assert "regex" in parser.describe()

    def test_canonical(self):
        parser = StrParser()
        assert parser.to_canonical("abc") == "abc"
        assert parser.from_canonical("abc") == "abc"


class TestIntParser:
    @pytest.mark.parametrize(
        "raw, value",
        [("12", 12), ("-3", -3), ("+7", 7), ("1,200", 1200), ("12,345,678", 12345678)],
    )
    def test_ok(self, raw, value):
        assert_ok(IntParser().parse(raw), value)

    @pytest.mark.parametrize("raw", ["1,20", "twelve", "1 200", "$12"])
    def test_failed(self, raw):
        assert_failed(IntParser().parse(raw))

    @pytest.mark.parametrize(
        "raw, value, conversions",
        [
            ("12.0", 12, ("trailing .0 removed",)),
            ("-3.0", -3, ("trailing .0 removed",)),
            ("0.0", 0, ("trailing .0 removed",)),
            ("1000.0", 1000, ("trailing .0 removed",)),
            (
                "1,200.0",
                1200,
                ("thousands separators removed", "trailing .0 removed"),
            ),
        ],
    )
    def test_zero_fraction(self, raw, value, conversions):
        """As pandas writes a whole number column with an empty cell: 1.0, 2.0."""
        result = IntParser().parse(raw)
        assert_ok(result, value)
        assert result.conversions == conversions

    @pytest.mark.parametrize(
        "raw", ["12.5", "12.01", "12.", ".0", "1e3", "1.0e3", "12,0", "1.0.0", "1,20.0"]
    )
    def test_no_other_fraction(self, raw):
        """12,0 too: a whole number field has no decimal comma."""
        assert_failed(IntParser().parse(raw))

    @pytest.mark.parametrize("raw", ["25.00", "12.00", "1,200.00", "0.000", "1000.000"])
    def test_no_money(self, raw):
        """Two zeros or more is how money is written, not counts."""
        result = IntParser().parse(raw)
        assert_failed(result)
        assert "money" in result.error

    @pytest.mark.parametrize("raw", ["1.000", "12.000", "-100.000"])
    def test_point_that_may_separate_thousands(self, raw):
        """1.000 is a thousand where the point separates thousands."""
        result = IntParser().parse(raw)
        assert_failed(result)
        assert "thousands" in result.error

    def test_zero_fraction_without_thousands_sep(self):
        parser = IntParser(allow_thousands_sep=False)
        assert_ok(parser.parse("1200.0"), 1200)
        assert_failed(parser.parse("1,200.0"))

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("(500)", -500.0),
            ("($1,200.50)", -1200.5),
            ("$ (3)", -3.0),
            ("(0)", 0.0),
            ("500", 500.0),
            ("-5", -5.0),
        ],
    )
    def test_parentheses(self, raw, value):
        parser = FloatParser(allow_parentheses=True)
        assert_ok(parser.parse(raw), value)
        assert parser.to_canonical(parser.parse(raw).value) == repr(value)
        assert "(500) means -500" in parser.describe()

    @pytest.mark.parametrize("raw", ["(-5)", "-(5)", "(5", "()", "((5))", "(a)"])
    def test_bad_parentheses(self, raw):
        assert_failed(FloatParser(allow_parentheses=True).parse(raw))

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("1.234,56", 1234.56),
            ("12,5", 12.5),
            ("1.234", 1234.0),
            ("1.234.567 EUR", 1234567.0),
            ("-0,5", -0.5),
        ],
    )
    def test_decimal_comma(self, raw, value):
        parser = FloatParser(decimal_comma=True, currency_symbols=("EUR",))
        assert_ok(parser.parse(raw), value)

    @pytest.mark.parametrize("raw", ["1,234.56", "12.5", "1.23,4.5"])
    def test_decimal_comma_does_not_guess(self, raw):
        assert_failed(FloatParser(decimal_comma=True).parse(raw))

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("12 kg", 12.0),
            ("1,250 g", 1.25),
            ("1250G", 1.25),
            ("3", 3.0),
            ("1.1 t", 1100.0),
            ("0.07t", 70.0),
            ("-2 kg", -2.0),
        ],
    )
    def test_units(self, raw, value):
        parser = FloatParser(units={"kg": 1, "g": 0.001, "t": 1000})
        assert_ok(parser.parse(raw), value)
        assert "kg = 1, g = 0.001, t = 1000" in parser.describe()

    @pytest.mark.parametrize(
        "raw", ["12 mg", "kg", "12 kg kg", "1e999999999999999999g"]
    )
    def test_unknown_unit(self, raw):
        assert_failed(FloatParser(units={"kg": 1, "g": 0.001}).parse(raw))

    def test_units_with_money(self):
        parser = FloatParser(
            units={"K": 1000, "M": 1e6}, allow_parentheses=True, decimal_comma=True
        )
        assert_ok(parser.parse("$1,2k"), 1200.0)
        assert_ok(parser.parse("(1,2 M $)"), -1200000.0)

    @pytest.mark.parametrize(
        "units", [{"": 1}, {"m2": 1}, {"g": 0}, {"g": float("inf")}, {"m": 1, "M": 1e6}]
    )
    def test_bad_units(self, units):
        with pytest.raises(ValidationError):
            FloatParser(units=units)

    def test_nothing_more_is_read_unless_declared(self):
        for raw in ("(500)", "1.2K", "12 kg", "1.234,56", "12,5"):
            assert_failed(FloatParser().parse(raw))

    def test_no_thousands_sep(self):
        parser = IntParser(allow_thousands_sep=False)
        assert_failed(parser.parse("1,200"))
        assert parser.describe() == "whole number"
        assert "thousands" in IntParser().describe()

    def test_dtype_and_canonical(self):
        parser = IntParser()
        assert parser.dtype() == pl.Int64()
        assert parser.to_canonical(1200) == "1200"
        assert parser.from_canonical("1200") == 1200


def test_percentages_are_exact():
    """Like units: 35% is 0.35, not 0.35000000000000003."""
    parser = FloatParser(allow_percent=True)
    assert parser.parse("35%").value == 0.35
    assert parser.parse("0.35%").value == 0.0035
    header = FloatParser(allow_percent=True, default_unit="%")
    assert header.parse("35").value == 0.35


@pytest.mark.parametrize(
    "raw, error",
    [
        ("1e400", "too large"),
        ("-1e400", "too large"),
        ("1E-400", "too small"),
        ("0." + "0" * 400 + "1", "too small"),
    ],
)
def test_no_float_beyond_its_range(raw, error):
    """No infinity and no zero for a number a float cannot hold."""
    result = FloatParser().parse(raw)
    assert not result.ok and error in result.error
    assert FloatParser(units={"K": 1000}).parse(f"{raw} K").ok is False
    assert FloatParser().parse("1.7e308").ok and FloatParser().parse("5e-324").ok
    assert FloatParser().parse("0e-500").value == 0.0


class TestFloatParser:
    @pytest.mark.parametrize(
        "raw, value",
        [
            ("1234.5", 1234.5),
            ("$1,234.50", 1234.5),
            ("-$5", -5.0),
            ("12 $", 12.0),
            (".5", 0.5),
            ("1e3", 1000.0),
        ],
    )
    def test_ok(self, raw, value):
        assert_ok(FloatParser().parse(raw), value)

    def test_currency_words(self):
        parser = FloatParser(currency_symbols=("$", "USD"))
        assert_ok(parser.parse("USD 980"), 980.0)
        assert_ok(parser.parse("980 usd"), 980.0)

    @pytest.mark.parametrize("raw", ["1.050,00", "abc", "1,23.4", "€5", "nan"])
    def test_failed(self, raw):
        assert_failed(FloatParser().parse(raw))

    def test_percent(self):
        parser = FloatParser(allow_percent=True)
        assert_ok(parser.parse("12.5%"), 0.125)
        assert_ok(parser.parse("1,000 %"), 10.0)
        assert_failed(FloatParser().parse("12.5%"))
        assert "percent" in parser.describe()

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("(500)", -500.0),
            ("($1,200.50)", -1200.5),
            ("$ (3)", -3.0),
            ("(0)", 0.0),
            ("500", 500.0),
            ("-5", -5.0),
        ],
    )
    def test_parentheses(self, raw, value):
        parser = FloatParser(allow_parentheses=True)
        assert_ok(parser.parse(raw), value)
        assert parser.to_canonical(parser.parse(raw).value) == repr(value)
        assert "(500) means -500" in parser.describe()

    @pytest.mark.parametrize("raw", ["(-5)", "-(5)", "(5", "()", "((5))", "(a)"])
    def test_bad_parentheses(self, raw):
        assert_failed(FloatParser(allow_parentheses=True).parse(raw))

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("1.234,56", 1234.56),
            ("12,5", 12.5),
            ("1.234", 1234.0),
            ("1.234.567 EUR", 1234567.0),
            ("-0,5", -0.5),
        ],
    )
    def test_decimal_comma(self, raw, value):
        parser = FloatParser(decimal_comma=True, currency_symbols=("EUR",))
        assert_ok(parser.parse(raw), value)

    @pytest.mark.parametrize("raw", ["1,234.56", "12.5", "1.23,4.5"])
    def test_decimal_comma_does_not_guess(self, raw):
        assert_failed(FloatParser(decimal_comma=True).parse(raw))

    @pytest.mark.parametrize(
        "raw, value",
        [
            ("12 kg", 12.0),
            ("1,250 g", 1.25),
            ("1250G", 1.25),
            ("3", 3.0),
            ("1.1 t", 1100.0),
            ("0.07t", 70.0),
            ("-2 kg", -2.0),
        ],
    )
    def test_units(self, raw, value):
        parser = FloatParser(units={"kg": 1, "g": 0.001, "t": 1000})
        assert_ok(parser.parse(raw), value)
        assert "kg = 1, g = 0.001, t = 1000" in parser.describe()

    @pytest.mark.parametrize(
        "raw", ["12 mg", "kg", "12 kg kg", "1e999999999999999999g"]
    )
    def test_unknown_unit(self, raw):
        assert_failed(FloatParser(units={"kg": 1, "g": 0.001}).parse(raw))

    def test_units_with_money(self):
        parser = FloatParser(
            units={"K": 1000, "M": 1e6}, allow_parentheses=True, decimal_comma=True
        )
        assert_ok(parser.parse("$1,2k"), 1200.0)
        assert_ok(parser.parse("(1,2 M $)"), -1200000.0)

    @pytest.mark.parametrize(
        "units", [{"": 1}, {"m2": 1}, {"g": 0}, {"g": float("inf")}, {"m": 1, "M": 1e6}]
    )
    def test_bad_units(self, units):
        with pytest.raises(ValidationError):
            FloatParser(units=units)

    def test_nothing_more_is_read_unless_declared(self):
        for raw in ("(500)", "1.2K", "12 kg", "1.234,56", "12,5"):
            assert_failed(FloatParser().parse(raw))

    def test_no_thousands_sep(self):
        parser = FloatParser(allow_thousands_sep=False, currency_symbols=())
        assert_failed(parser.parse("1,234.5"))
        assert parser.describe() == "decimal number"

    def test_dtype_and_canonical(self):
        parser = FloatParser()
        assert parser.dtype() == pl.Float64()
        assert parser.to_canonical(1234.5) == "1234.5"
        assert parser.to_canonical(3) == "3.0"
        assert parser.from_canonical("1234.5") == 1234.5


class TestBoolParser:
    @pytest.mark.parametrize(
        "raw, value", [("Yes", True), ("1", True), ("n", False), ("FALSE", False)]
    )
    def test_ok(self, raw, value):
        assert_ok(BoolParser().parse(raw), value)

    def test_failed(self):
        assert_failed(BoolParser().parse("maybe"))

    def test_overlap_rejected(self):
        with pytest.raises(ValidationError):
            BoolParser(true_tokens=("y",), false_tokens=("Y",))

    def test_describe_dtype_canonical(self):
        parser = BoolParser()
        assert "true: true" in parser.describe()
        assert parser.dtype() == pl.Boolean()
        assert parser.to_canonical(True) == "true"
        assert parser.to_canonical(False) == "false"
        assert parser.from_canonical("true") is True
        assert parser.from_canonical("false") is False


class TestDateParser:
    parser = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"))

    @pytest.mark.parametrize("raw", ["2026-10-05", "10/05/2026", "05-Oct-2026"])
    def test_ok(self, raw):
        assert_ok(self.parser.parse(raw), datetime.date(2026, 10, 5))

    def test_first_format_wins(self):
        parser = DateParser(formats=("%m/%d/%Y", "%d/%m/%Y"))
        assert_ok(parser.parse("03/04/2026"), datetime.date(2026, 3, 4))

    @pytest.mark.parametrize("raw", ["2026.10.05", "2026-13-01", "yesterday"])
    def test_failed(self, raw):
        assert_failed(self.parser.parse(raw))

    def test_formats_required(self):
        with pytest.raises(ValidationError):
            DateParser(formats=())

    def test_describe_dtype_canonical(self):
        assert "%m/%d/%Y" in self.parser.describe()
        assert self.parser.dtype() == pl.Date()
        value = datetime.date(2026, 10, 5)
        assert self.parser.to_canonical(value) == "2026-10-05"
        assert self.parser.from_canonical("2026-10-05") == value


class TestDatetimeParser:
    def test_naive(self):
        parser = DatetimeParser(formats=("%Y-%m-%d %H:%M",))
        assert_ok(
            parser.parse("2026-10-05 14:30"), datetime.datetime(2026, 10, 5, 14, 30)
        )
        assert_failed(parser.parse("2026-10-05"))
        assert parser.dtype() == pl.Datetime("us")
        assert "timezone" not in parser.describe()

    def test_aware_without_timezone_fails(self):
        parser = DatetimeParser(formats=("%Y-%m-%dT%H:%M:%S%z",))
        assert_failed(parser.parse("2026-10-05T14:30:00+0000"))

    def test_timezone(self):
        parser = DatetimeParser(
            formats=("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S%z"),
            timezone="America/New_York",
        )
        zone = zoneinfo.ZoneInfo("America/New_York")
        naive = parser.parse("2026-10-05 14:30")
        assert_ok(naive, datetime.datetime(2026, 10, 5, 14, 30, tzinfo=zone))
        aware = parser.parse("2026-10-05T18:30:00+0000")
        assert aware.value == datetime.datetime(2026, 10, 5, 14, 30, tzinfo=zone)
        assert aware.value.tzinfo == zone
        assert "America/New_York" in parser.describe()
        assert parser.dtype() == pl.Datetime("us", time_zone="America/New_York")

    def test_unknown_timezone(self):
        with pytest.raises(ValidationError):
            DatetimeParser(formats=("%Y",), timezone="Mars/Olympus")

    def test_canonical_round_trip(self):
        parser = DatetimeParser(formats=("%Y-%m-%d %H:%M",), timezone="UTC")
        value = parser.parse("2026-10-05 14:30").value
        text = parser.to_canonical(value)
        assert text == "2026-10-05T14:30:00+00:00"
        assert parser.from_canonical(text) == value


class TestEnumParser:
    @pytest.mark.parametrize(
        "raw, value",
        [
            ("done", "COMPLETED"),  # value_map
            ("  VOID ", "CANCELLED"),  # value_map, case and whitespace
            ("completed", "COMPLETED"),  # standard value
            ("Order shipped to store", "COMPLETED"),  # keyword
            ("customer cancelled the order", "CANCELLED"),
            ("Returned (damaged cases)", "RETURNED"),
            ("refund issued", "RETURNED"),
            ("订单已取消", "CANCELLED"),  # non-ASCII substring
        ],
    )
    def test_ok(self, raw, value):
        assert_ok(STATUS_PARSER.parse(raw), value)

    def test_no_match(self):
        result = STATUS_PARSER.parse("awaiting payment")
        assert_failed(result)
        assert "not a recognized value" in result.error

    def test_conflicting_keywords(self):
        result = STATUS_PARSER.parse("shipped, then returned by customer")
        assert_failed(result)
        assert "COMPLETED, RETURNED" in result.error

    def test_keyword_is_token_not_substring(self):
        # "refunded" contains "refund" as a substring but not as a token
        assert_failed(STATUS_PARSER.parse("refunded"))

    def test_empty_keyword_never_matches(self):
        parser = EnumParser(values=("A",), keyword_map={"!!": "A"})
        assert_failed(parser.parse("anything"))

    def test_unknown_target_rejected(self):
        with pytest.raises(ValidationError):
            EnumParser(values=("A",), value_map={"x": "B"})
        with pytest.raises(ValidationError):
            EnumParser(values=("A",), keyword_map={"x": "B"})

    def test_describe_dtype_canonical(self):
        assert "COMPLETED, CANCELLED, RETURNED" in STATUS_PARSER.describe()
        assert STATUS_PARSER.dtype() == pl.Enum(["COMPLETED", "CANCELLED", "RETURNED"])
        assert STATUS_PARSER.to_canonical("RETURNED") == "RETURNED"
        assert STATUS_PARSER.from_canonical("RETURNED") == "RETURNED"


def test_any_parser_discriminator():
    adapter = TypeAdapter(AnyParser)
    parser = adapter.validate_python({"kind": "date", "formats": ["%Y-%m-%d"]})
    assert isinstance(parser, DateParser)
    dumped = adapter.dump_python(STATUS_PARSER)
    assert isinstance(adapter.validate_python(dumped), EnumParser)


@pytest.mark.parametrize(
    "raw", ["9223372036854775808", "-9223372036854775809", "9" * 5000]
)
def test_int_outside_int64_is_a_failure(raw):
    """Such a value would otherwise crash the executor when it builds the Typed Table."""
    result = IntParser().parse(raw)
    assert result.ok is False
    assert "64-bit" in result.error


def test_int64_bounds_are_accepted():
    assert IntParser().parse("9223372036854775807").value == 2**63 - 1


@pytest.mark.parametrize(
    "timezone, text",
    [
        ("Asia/Shanghai", "9999-12-31T23:59:59Z"),
        ("America/New_York", "0001-01-01T00:00:00Z"),
    ],
)
def test_a_placeholder_outside_the_calendar_is_a_bad_value(timezone, text):
    """Such as the zero value of .NET and Go: one cell must not end the run."""
    parser = DatetimeParser(formats=("%Y-%m-%dT%H:%M:%S%z",), timezone=timezone)
    result = parser.parse(text)
    assert "outside the calendar" in result.error
    assert parser.parse("2026-10-01T10:00:00Z").error is None


class TestDatesFromExcelAndDatabases:
    """Their date cells read the same whatever formats the schema names."""

    PARSER = DateParser(formats=("%m/%d/%Y",))

    @pytest.mark.parametrize(
        "text",
        [
            "2026-10-05",
            "2026-10-05 00:00:00",
            "2026-10-05T00:00",
            "2026-10-05 00:00:00.000",
        ],
    )
    def test_date(self, text):
        assert_ok(self.PARSER.parse(text), datetime.date(2026, 10, 5))

    @pytest.mark.parametrize("text", ["2026-10-05 14:30:00", "2026-13-05", "2026-1-5"])
    def test_not_a_date(self, text):
        assert_failed(self.PARSER.parse(text))

    def test_the_agent_is_told(self):
        assert self.PARSER.describe().endswith("%m/%d/%Y, then 2026-10-05")
        parser = DateParser(formats=("%m/%d/%Y", "%Y-%m-%d"))
        assert parser.describe().endswith("%m/%d/%Y, %Y-%m-%d")

    def test_formats_come_first_and_are_not_mixed_with_iso(self):
        parser = DateParser(formats=("%Y-%d-%m",))
        assert_ok(parser.parse("2026-05-10"), datetime.date(2026, 10, 5))
        assert_failed(parser.parse("2026-10-25"))  # ISO would read it
        assert "then" not in parser.describe()

    def test_datetime(self):
        parser = DatetimeParser(formats=("%d.%m.%Y %H:%M",))
        value = datetime.datetime(2026, 10, 5, 14, 30)
        assert_ok(parser.parse("2026-10-05 14:30:00"), value)
        assert_ok(parser.parse("05.10.2026 14:30"), value)
        assert_failed(parser.parse("2026-10-05"))
        assert_failed(parser.parse("2026-10-05 25:00:00"))


@pytest.mark.parametrize(
    "parser, text",
    [
        # Excel writes these for a date cell that holds no date.
        (DateParser(formats=("%m/%d/%Y",)), "1899-12-31 00:00:00"),
        (DatetimeParser(formats=("%m/%d/%Y %H:%M",)), "1899-12-31 09:30:00"),
        (DatetimeParser(formats=("%Y-%m-%d %H:%M:%S",)), "1899-12-31 09:30:00"),
        (DateParser(formats=("%Y-%m-%d %H:%M:%S",)), "1899-12-31 00:00:00"),
        # Nobody writes 123 like this.
        (FloatParser(), "0,123"),
        (FloatParser(decimal_comma=True), "0.123"),
        (FloatParser(decimal_comma=True, units={"kg": 1}), "0.250 kg"),
        (IntParser(allow_thousands_sep=True), "0,123"),
        # The point belongs to the symbol.
        (FloatParser(currency_symbols=("Rs",)), "Rs.500"),
    ],
)
def test_no_number_or_date_is_better_than_a_wrong_one(parser, text):
    assert_failed(parser.parse(text))


def test_a_date_written_in_1899():
    """Only with a time is it Excel's day zero; a field of old dates takes it."""
    parser = DateParser(formats=("%Y-%m-%d",), earliest=datetime.date(1850, 1, 1))
    assert_ok(parser.parse("1899-12-31"), datetime.date(1899, 12, 31))


class TestPlaceholderDates:
    """Dates that people and systems write where no date is known."""

    PARSER = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y"))

    @pytest.mark.parametrize(
        "text",
        [
            "1900-01-01",  # Excel's first day
            "01/01/1900",
            "1900-01-01 00:00:00",  # the same, from a date cell
            "12/31/1899",
            "9999-12-31",  # no end date
            "12/31/2100",
            "0026-10-05",  # a year of two digits, read as four
        ],
    )
    def test_are_no_dates(self, text):
        result = self.PARSER.parse(text)
        assert_failed(result)
        assert "looks like a placeholder or a wrong year" in result.error
        assert "1901-01-01 and 2099-12-31" in result.error

    @pytest.mark.parametrize(
        "text, value",
        [
            ("1901-01-01", datetime.date(1901, 1, 1)),
            ("12/31/2099", datetime.date(2099, 12, 31)),
            ("03/14/1958", datetime.date(1958, 3, 14)),
            ("2026-10-05 00:00:00", datetime.date(2026, 10, 5)),
        ],
    )
    def test_real_dates_are_kept(self, text, value):
        assert_ok(self.PARSER.parse(text), value)

    def test_a_field_says_which_dates_it_takes(self):
        parser = DateParser(
            formats=("%Y-%m-%d",),
            earliest=datetime.date(1850, 1, 1),
            latest=datetime.date(2026, 12, 31),
        )
        assert_ok(parser.parse("1880-05-01"), datetime.date(1880, 5, 1))
        assert "2027-01-01" in parser.parse("2027-01-01").error
        assert "from 1850-01-01 to 2026-12-31" in parser.describe()
        assert parser.in_words().endswith("from 1850-01-01 to 2026-12-31")

    def test_a_range_that_is_none(self):
        with pytest.raises(ValidationError, match="is after latest"):
            DateParser(
                formats=("%Y-%m-%d",),
                earliest=datetime.date(2030, 1, 1),
                latest=datetime.date(2020, 1, 1),
            )

    def test_timestamps(self):
        parser = DatetimeParser(formats=("%Y-%m-%d %H:%M:%S",))
        assert_failed(parser.parse("9999-12-31 23:59:59"))
        assert_failed(parser.parse("1900-01-01 00:00:00"))
        value = datetime.datetime(2026, 10, 5, 14, 30)
        assert_ok(parser.parse("2026-10-05 14:30:00"), value)
        assert "from 1901-01-01 to 2099-12-31" in parser.describe()

    def test_a_timestamp_is_dated_in_the_field_timezone(self):
        parser = DatetimeParser(formats=("%Y-%m-%dT%H:%M:%S%z",), timezone="Asia/Tokyo")
        assert parser.parse("2099-12-31T05:00:00-05:00").ok
        # The evening in New York is already the year 2100 in Tokyo.
        assert_failed(parser.parse("2099-12-31T20:00:00-05:00"))

    def test_the_range_is_part_of_the_schema(self):
        adapter = TypeAdapter(AnyParser)
        parser = DateParser(formats=("%Y-%m-%d",), earliest=datetime.date(1850, 1, 1))
        assert adapter.validate_json(adapter.dump_json(parser)) == parser


def test_the_longest_currency_symbol_wins():
    parser = FloatParser(currency_symbols=("Rs", "Rs."))
    assert_ok(parser.parse("Rs.500"), 500.0)
    assert_ok(parser.parse("Rs 500"), 500.0)
    assert_ok(FloatParser(currency_symbols=("$",)).parse("$.50"), 0.5)


class TestExcelDayNumbers:
    """46300 is 2026-10-05 to Excel; a field reads it so only when it is told to."""

    DATE = DateParser(formats=("%m/%d/%Y",), excel_serial="1900")
    STAMP = DatetimeParser(formats=("%m/%d/%Y %H:%M",), excel_serial="1900")

    @pytest.mark.parametrize("text", ["46300", "46300.0", "46300.00"])
    def test_a_date(self, text):
        assert_ok(self.DATE.parse(text), datetime.date(2026, 10, 5))

    @pytest.mark.parametrize(
        "parser",
        [
            DateParser(formats=("%m/%d/%Y",)),
            DatetimeParser(formats=("%m/%d/%Y %H:%M",)),
        ],
    )
    def test_not_by_default(self, parser):
        """Ids, amounts and counts are numbers too."""
        assert_failed(parser.parse("46300"))
        assert "Excel" not in parser.describe()

    def test_the_formats_come_first(self):
        parser = DateParser(formats=("%Y%m%d",), excel_serial="1900")
        assert_ok(parser.parse("20261005"), datetime.date(2026, 10, 5))
        assert_ok(parser.parse("46300"), datetime.date(2026, 10, 5))
        assert_ok(self.DATE.parse("10/05/2026"), datetime.date(2026, 10, 5))

    @pytest.mark.parametrize(
        "text, value",
        [
            ("46300", datetime.datetime(2026, 10, 5)),
            ("46300.5", datetime.datetime(2026, 10, 5, 12)),
            # 12:30 as Excel stores it, a little off.
            ("46300.520833333336", datetime.datetime(2026, 10, 5, 12, 30)),
            ("46300.99999999999", datetime.datetime(2026, 10, 6)),
            ("46300.0000115741", datetime.datetime(2026, 10, 5, 0, 0, 1)),
        ],
    )
    def test_a_date_with_its_time(self, text, value):
        assert_ok(self.STAMP.parse(text), value)

    def test_a_time_of_day_is_no_date(self):
        result = self.DATE.parse("46300.5")
        assert_failed(result)
        assert "time of day" in result.error

    def test_in_the_field_timezone(self):
        parser = self.STAMP.model_copy(update={"timezone": "Asia/Tokyo"})
        value = parser.parse("46300.5").value
        assert value == datetime.datetime(
            2026, 10, 5, 12, tzinfo=zoneinfo.ZoneInfo("Asia/Tokyo")
        )

    @pytest.mark.parametrize(
        "text, error",
        [
            ("0", "day 0"),
            ("0.5", "day 0"),  # a time without a date
            ("1", "before 1900-03-01"),
            ("60", "before 1900-03-01"),  # 1900-02-29, which never was
            ("366", "placeholder"),  # 1900-12-31
            ("73051", "placeholder"),  # 2100-01-01
            ("9" * 30, "too large"),
            ("-46300", "matches none"),
            ("4.63E+04", "matches none"),
            ("46,300", "matches none"),
        ],
    )
    def test_no_date(self, text, error):
        result = self.DATE.parse(text)
        assert_failed(result)
        assert error in result.error

    def test_the_range_of_the_field(self):
        assert_ok(self.DATE.parse("367"), datetime.date(1901, 1, 1))
        assert_ok(self.DATE.parse("73050"), datetime.date(2099, 12, 31))
        old = self.DATE.model_copy(update={"earliest": datetime.date(1850, 1, 1)})
        assert_ok(old.parse("61"), datetime.date(1900, 3, 1))
        assert "before 1900-03-01" in old.parse("59").error

    def test_the_1904_date_system(self):
        parser = DateParser(formats=("%m/%d/%Y",), excel_serial="1904")
        assert_ok(parser.parse("44838"), datetime.date(2026, 10, 5))
        old = parser.model_copy(update={"earliest": datetime.date(1850, 1, 1)})
        assert_ok(old.parse("1"), datetime.date(1904, 1, 2))
        assert "day 0" in old.parse("0").error
        assert "1904 date system" in parser.describe()

    def test_told_to_the_agents(self):
        assert "Excel day numbers (1900 date system), such as 46320 for 2026-10-25" in (
            self.DATE.describe()
        )
        assert "46320.5 for noon" in self.STAMP.describe()
        assert "Excel" not in self.DATE.in_words()

    def test_part_of_the_schema(self):
        adapter = TypeAdapter(AnyParser)
        assert adapter.validate_json(adapter.dump_json(self.STAMP)) == self.STAMP
        with pytest.raises(ValidationError):
            DateParser(formats=("%m/%d/%Y",), excel_serial="1901")


MONEY = FloatParser(
    currency_symbols=("$", "USD"), allow_parentheses=True, allow_percent=True
)
WEIGHT = FloatParser(units={"kg": 1, "t": 1000, "lb": 0.45359237})
THOUSANDS_OF = FloatParser(units={"K": 1000, "M": 1000000})
BOOKED = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y"), excel_serial="1900")
STAMPED = DatetimeParser(
    formats=("%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M:%S%z"), timezone="Europe/London"
)


class TestConversions:
    """Every parser says how it had to convert a text, in fixed words."""

    @pytest.mark.parametrize(
        "parser, raw, value",
        [
            (StrParser(), "A1", "A1"),
            (IntParser(), "1200", 1200),
            (IntParser(), "-7", -7),
            (MONEY, "1000", 1000.0),
            (MONEY, "-12.50", -12.5),
            (MONEY, "1e3", 1000.0),
            (FloatParser(decimal_comma=True), "1000", 1000.0),
            (WEIGHT, "12.5", 12.5),
            (BoolParser(), "true", True),
            (BoolParser(), "false", False),
            (BOOKED, "2026-10-05", datetime.date(2026, 10, 5)),
            (BOOKED, "2026-10-05 00:00:00", datetime.date(2026, 10, 5)),
            (STATUS_PARSER, "RETURNED", "RETURNED"),
            (
                DatetimeParser(
                    formats=("%Y-%m-%d %H:%M:%S%z",), timezone="Europe/London"
                ),
                "2026-10-05 13:30:00+01:00",
                datetime.datetime(
                    2026, 10, 5, 13, 30, tzinfo=zoneinfo.ZoneInfo("Europe/London")
                ),
            ),
        ],
    )
    def test_used_as_written(self, parser, raw, value):
        result = parser.parse(raw)
        assert_ok(result, value)
        assert result.conversions == ()

    @pytest.mark.parametrize(
        "parser, raw, value, conversions",
        [
            (StrParser(), " A1\n", "A1", ("whitespace trimmed",)),
            (IntParser(), "1,200", 1200, ("thousands separators removed",)),
            (
                MONEY,
                " $1,234.50",
                1234.5,
                (
                    "whitespace trimmed",
                    "currency removed",
                    "thousands separators removed",
                ),
            ),
            (MONEY, "12 USD", 12.0, ("currency removed",)),
            (MONEY, "12.5%", 0.125, ("percent sign read as /100",)),
            (MONEY, "(500)", -500.0, ("parentheses read as a minus",)),
            (
                MONEY,
                "($500)",
                -500.0,
                ("currency removed", "parentheses read as a minus"),
            ),
            (
                FloatParser(decimal_comma=True),
                "1.234,56",
                1234.56,
                ("decimal comma read", "thousands separators removed"),
            ),
            (FloatParser(decimal_comma=True), "12,5", 12.5, ("decimal comma read",)),
            (
                FloatParser(decimal_comma=True),
                "1.000",
                1000.0,
                ("thousands separators removed",),
            ),
            (WEIGHT, "12 kg", 12.0, ("unit kg removed",)),
            (WEIGHT, "2 t", 2000.0, ("unit t converted to kg (x1000)",)),
            (
                WEIGHT,
                "10 lb",
                4.5359237,
                ("unit lb converted to kg (x0.45359237)",),
            ),
            (THOUSANDS_OF, "1.1 K", 1100.0, ("scale K applied (x1000)",)),
            (THOUSANDS_OF, "2 M", 2000000.0, ("scale M applied (x1000000)",)),
            (BoolParser(), "yes", True, ("word read as true or false",)),
            (BoolParser(), "TRUE", True, ("word read as true or false",)),
            (BoolParser(), "0", False, ("word read as true or false",)),
            (
                BOOKED,
                "10/05/2026",
                datetime.date(2026, 10, 5),
                ("written as MM/DD/YYYY",),
            ),
            (
                BOOKED,
                "46300",
                datetime.date(2026, 10, 5),
                ("Excel day number read as a date",),
            ),
            (STATUS_PARSER, "returned", "RETURNED", ("case or spacing changed",)),
            (
                STATUS_PARSER,
                "  Returned ",
                "RETURNED",
                ("whitespace trimmed", "case or spacing changed"),
            ),
            (STATUS_PARSER, "done", "COMPLETED", ("synonym mapped",)),
            (
                STATUS_PARSER,
                "item was shipped",
                "COMPLETED",
                ("keyword in a phrase mapped",),
            ),
        ],
    )
    def test_converted(self, parser, raw, value, conversions):
        result = parser.parse(raw)
        assert_ok(result, value)
        assert result.conversions == conversions

    def test_a_unit_named_by_the_header(self):
        pounds = WEIGHT.model_copy(update={"default_unit": "lb"})
        assert pounds.parse("10").conversions == (
            "header unit lb converted to kg (x0.45359237)",
        )
        # A unit in the cell is its own.
        assert pounds.parse("10 kg").conversions == ("unit kg removed",)
        # The field's own unit changes nothing.
        kilos = WEIGHT.model_copy(update={"default_unit": "kg"})
        assert kilos.parse("10").conversions == ()

    def test_a_scale_named_by_the_header(self):
        thousands = THOUSANDS_OF.model_copy(update={"default_unit": "K"})
        assert_ok(thousands.parse("1.5"), 1500.0)
        assert thousands.parse("1.5").conversions == ("header scale K applied (x1000)",)

    def test_percent_named_by_the_header(self):
        shares = MONEY.model_copy(update={"default_unit": "%"})
        assert shares.parse("12.5").conversions == ("header % read as /100",)
        assert shares.parse("12.5%").conversions == ("percent sign read as /100",)

    def test_datetimes(self):
        london = zoneinfo.ZoneInfo("Europe/London")
        result = STAMPED.parse("2026-10-05 14:30")
        assert_ok(result, datetime.datetime(2026, 10, 5, 14, 30, tzinfo=london))
        assert result.conversions == ()
        assert STAMPED.parse("05/10/2026 14:30").conversions == (
            "written as DD/MM/YYYY hh:mm",
        )
        moved = STAMPED.parse("2026-10-05T14:30:00+02:00")
        assert moved.value.hour == 13
        assert "time converted to the field's time zone" in moved.conversions
        # The same time in the zone of the field is not moved.
        same = STAMPED.parse("2026-10-05T14:30:00+01:00")
        assert "time converted to the field's time zone" not in same.conversions

    def test_nulls_and_failures_have_none(self):
        assert IntParser().parse(" N/A ").conversions == ()
        assert IntParser().parse("1,2").conversions == ()
        assert MONEY.parse("$abc").ok is False

    def test_each_kind_once(self):
        # The currency on both sides of the parentheses is one kind.
        assert MONEY.parse("$($500)").conversions == (
            "currency removed",
            "parentheses read as a minus",
        )


@pytest.mark.parametrize("raw", ["1_000.0", "$12.0", "１２.０"])
def test_a_fraction_is_not_blamed_for_another_fault(raw):
    assert "money" not in IntParser().parse(raw).error


def test_a_thousands_sep_is_not_blamed_on_the_fraction():
    assert "money" not in IntParser(allow_thousands_sep=False).parse("1,200.00").error
