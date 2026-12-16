"""
Onboarding settings of the distributor sales use case: the business facts the
Mapping Agent should know beyond single fields, and any threshold that differs
from the framework defaults.

Entry point: :data:`ONBOARDING_CONFIG`, passed to every ``onboard`` call.
"""

from ...api import AgentConfig, OnboardingConfig

#: Settings of every distributor sales onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    agent=AgentConfig(
        cross_field_notes=[
            "When a file also has a ship date, order_date is never later than it.",
        ],
    ),
)
