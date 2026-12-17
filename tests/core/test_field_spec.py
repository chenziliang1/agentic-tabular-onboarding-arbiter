import enum

import pytest
from pydantic import ValidationError

from onboarding_arbiter.core.field_spec import (
    FieldDefEnumError,
    FieldSpec,
    Policy,
    check_field_def_enum,
    compact_name,
    iter_field_specs,
    tokenize_name,
)
from onboarding_arbiter.core.parsers import EnumParser, IntParser, StrParser


def make_id(**kwargs) -> FieldSpec:
    params = dict(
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
    params.update(kwargs)
    return FieldSpec(**params)


def make_qty(**kwargs) -> FieldSpec:
    params = dict(
        field_name="quantity",
        display_name="Quantity",
        description="Cases sold.",
        parser=IntParser(),
        required=True,
    )
    params.update(kwargs)
    return FieldSpec(**params)


def make_enum(**specs: FieldSpec) -> type[enum.Enum]:
    return enum.Enum("TestFields", specs)


@pytest.mark.parametrize(
    "name, tokens",
    [
        ("Order-ID ", ["order", "id"]),
        ("order_id", ["order", "id"]),
        ("OrderID", ["order", "id"]),
        ("unitPrice2", ["unit", "price", "2"]),
        ("Total ($)", ["total"]),
        ("Date 1", ["date", "1"]),
        ("订单号", ["订单号"]),
        ("", []),
    ],
)
def test_tokenize_name(name, tokens):
    assert tokenize_name(name) == tokens


def test_compact_name():
    assert compact_name("Order No.") == "orderno"
    assert compact_name("order_no") == "orderno"


class TestFieldSpec:
    def test_defaults(self):
        spec = make_qty()
        assert spec.is_nullable is True
        assert spec.on_parse_error == Policy.DROP_ROW
        assert spec.on_null == Policy.DROP_ROW
        assert spec.on_duplicate == Policy.ERROR
        assert spec.min_parse_rate is None

    def test_frozen_and_strict(self):
        spec = make_qty()
        with pytest.raises(ValidationError):
            spec.required = False
        with pytest.raises(ValidationError):
            make_qty(unknown_attr=1)

    def test_parser_from_dict(self):
        spec = make_qty(parser={"kind": "enum", "values": ["A"]})
        assert isinstance(spec.parser, EnumParser)

    def test_tier1_names(self):
        assert make_id().tier1_names() == ("order_id", "Order ID", "order no")

    def test_render_for_agent(self):
        text = make_id().render_for_agent()
        assert "field_name: order_id" in text
        assert "description: Order number." in text
        assert "value: text" in text
        assert "identifier: yes" in text
        assert "exact column names: order_id, Order ID, order no" in text
        assert "column name keywords: order" in text
        assert "on_null" not in text
        assert "keywords" not in make_qty().render_for_agent()
        assert "nullable: yes" in make_qty().render_for_agent()
        assert "long text" not in make_qty().render_for_agent()
        essay = make_qty(parser=StrParser(), is_long_text=True)
        assert "long text: yes" in essay.render_for_agent()

    def test_render_examples(self):
        spec = make_qty(
            examples=("1,200", "7"), counter_examples={"12 boxes": "what a box\nholds"}
        )
        assert spec.render_for_agent().endswith(
            "example values, made up, not from this file:\n- 1,200\n- 7\n"
            "not this field, though it may look like it:\n- 12 boxes (what a box holds)"
        )


class TestCheckFieldDefEnum:
    def test_valid(self):
        fields = make_enum(order_id=make_id(), quantity=make_qty())
        check_field_def_enum(fields)
        assert [spec.field_name for spec in iter_field_specs(fields)] == [
            "order_id",
            "quantity",
        ]

    def check_errors(self, fields: type[enum.Enum], *expected: str):
        with pytest.raises(FieldDefEnumError) as excinfo:
            check_field_def_enum(fields)
        message = str(excinfo.value)
        for text in expected:
            assert text in message

    def test_not_a_field_spec(self):
        self.check_errors(
            make_enum(order_id=make_id(), other=1), "other: value is not a FieldSpec"
        )

    def test_name_mismatch_and_case(self):
        self.check_errors(
            make_enum(
                order_id=make_id(),
                qty=make_qty(),
                Bad=make_qty(field_name="Bad", display_name="Bad"),
            ),
            "qty: member name differs",
            "'Bad' is not snake_case",
        )

    def test_identifier_count(self):
        self.check_errors(
            make_enum(quantity=make_qty()),
            "exactly one identifier field is required, found 0",
        )
        self.check_errors(
            make_enum(order_id=make_id(), quantity=make_qty(is_identifier=True)),
            "found 2",
            "quantity: an identifier must be required, not nullable, and distinct",
        )

    def test_policies(self):
        self.check_errors(
            make_enum(
                order_id=make_id(on_duplicate=Policy.SET_NULL),
                quantity=make_qty(
                    on_null=Policy.KEEP_FIRST, on_parse_error=Policy.KEEP_FIRST
                ),
            ),
            "order_id: on_duplicate cannot be set_null",
            "quantity: on_null cannot be keep_first",
            "quantity: on_parse_error cannot be keep_first",
        )

    def test_parse_error_needs_nullable(self):
        self.check_errors(
            make_enum(
                order_id=make_id(),
                quantity=make_qty(is_nullable=False, on_parse_error=Policy.WARN),
            ),
            "quantity: on_parse_error warn needs a nullable field",
        )
        check_field_def_enum(
            make_enum(
                order_id=make_id(), quantity=make_qty(on_parse_error=Policy.SET_NULL)
            )
        )

    def test_long_text(self):
        self.check_errors(
            make_enum(order_id=make_id(), quantity=make_qty(is_long_text=True)),
            "quantity: long text needs a StrParser without a regex",
        )
        self.check_errors(
            make_enum(
                order_id=make_id(is_long_text=True),
                quantity=make_qty(parser=StrParser(regex="a+"), is_long_text=True),
            ),
            "order_id: long text cannot be distinct",
            "quantity: long text needs a StrParser without a regex",
        )

    def test_thresholds(self):
        self.check_errors(
            make_enum(
                order_id=make_id(review_threshold=1.5),
                quantity=make_qty(min_parse_rate=-0.1),
            ),
            "order_id: review_threshold must be between 0 and 1",
            "quantity: min_parse_rate must be between 0 and 1",
        )
        check_field_def_enum(
            make_enum(order_id=make_id(fuzzy_threshold=0.9), quantity=make_qty())
        )

    def test_tier1_collision(self):
        self.check_errors(
            make_enum(
                order_id=make_id(), quantity=make_qty(candidate_columns=("Order-No",))
            ),
            "tier 1 name 'Order-No' of quantity collides with order_id",
        )


@pytest.mark.parametrize(
    "changes, message",
    [
        (
            dict(examples=("many",)),
            "quantity: example 'many' is no value of this field",
        ),
        (dict(examples=("n/a",)), "reads as empty"),
        (
            dict(examples=("7",), counter_examples={"7": "x"}),
            "both an example and a counter example",
        ),
    ],
)
def test_examples_must_be_true(changes, message):
    fields = make_enum(order_id=make_id(), quantity=make_qty(**changes))
    with pytest.raises(FieldDefEnumError, match=message):
        check_field_def_enum(fields)
