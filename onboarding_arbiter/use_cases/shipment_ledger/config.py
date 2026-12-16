"""
Onboarding settings of the shipment ledger use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import AgentConfig, OnboardingConfig

#: Settings of every shipment ledger onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    agent=AgentConfig(
        cross_field_notes=[
            "order_date is never later than ship_date, and ship_date is never later than delivery_date.",
            "net_amount plus tax_amount equals gross_amount in every row.",
        ],
    ),
)
