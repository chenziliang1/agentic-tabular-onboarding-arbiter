"""
Onboarding settings of the shipment ledger use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import (
    FieldAgentConfig,
    FieldSizes,
    FieldSum,
    OnboardingConfig,
    ValidationConfig,
)

#: Settings of every shipment ledger onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    field_agent=FieldAgentConfig(
        groups={
            "dates": ("order_date", "ship_date", "delivery_date"),
            "amounts": ("net_amount", "tax_amount", "gross_amount"),
        }
    ),
    validation=ValidationConfig(
        field_orders=[("order_date", "ship_date", "delivery_date")],
        field_sums=[FieldSum(parts=("net_amount", "tax_amount"), total="gross_amount")],
        field_sizes=[
            FieldSizes(smallest_first=("tax_amount", "net_amount", "gross_amount"))
        ],
    ),
)
