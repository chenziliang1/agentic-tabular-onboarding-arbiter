import datetime

import pytest

from onboarding_arbiter.api import check_field_def_enum, iter_field_specs
from onboarding_arbiter.use_cases.distributor_sales.schema import (
    OrderFields,
)


def test_schema_is_valid():
    check_field_def_enum(OrderFields)
    names = [spec.field_name for spec in iter_field_specs(OrderFields)]
    assert names == ["order_id", "order_date", "quantity", "amount", "status"]


def test_order_date_is_month_first():
    parser = OrderFields.order_date.value.parser
    assert parser.parse("03/04/2026").value == datetime.date(2026, 3, 4)
    assert parser.parse("05-Oct-2026").value == datetime.date(2026, 10, 5)
    assert parser.parse("2026.10.05").ok is False


def test_amount_and_quantity():
    amount = OrderFields.amount.value.parser
    assert amount.parse("$1,234.50").value == 1234.5
    assert amount.parse("USD 980").value == 980.0
    assert amount.parse("1.050,00").ok is False
    quantity = OrderFields.quantity.value.parser
    assert quantity.parse("1,200").value == 1200
    assert quantity.parse("12.0").value == 12
    assert quantity.parse("12.5").ok is False


@pytest.mark.parametrize(
    "raw, value",
    [
        ("Completed", "COMPLETED"),
        ("cancelled", "CANCELLED"),
        ("done", "COMPLETED"),
        ("void", "CANCELLED"),
        ("已完成", "COMPLETED"),
        ("退货", "RETURNED"),
        ("Order shipped to store", "COMPLETED"),
        ("Delivered - signed by store manager", "COMPLETED"),
        ("customer cancelled the order", "CANCELLED"),
        ("Returned (damaged cases)", "RETURNED"),
        ("refund issued", "RETURNED"),
        ("订单已取消", "CANCELLED"),
        ("shipped via UPS", "COMPLETED"),
        ("Cancelled by distributor", "CANCELLED"),
    ],
)
def test_status_spellings_from_mock_files(raw, value):
    """
    Every status spelling planned for the mock files resolves to one value.
    """
    result = OrderFields.status.value.parser.parse(raw)
    assert result.ok is True
    assert result.value == value


@pytest.mark.parametrize(
    "raw", ["awaiting payment", "shipped, then returned by customer"]
)
def test_status_unrecognized(raw):
    assert OrderFields.status.value.parser.parse(raw).ok is False
