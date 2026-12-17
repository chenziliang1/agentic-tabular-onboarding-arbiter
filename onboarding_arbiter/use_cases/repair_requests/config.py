"""
Onboarding settings of the repair requests use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import OnboardingConfig, ValidationConfig

#: Settings of every repair requests onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    validation=ValidationConfig(field_orders=[("reported_date", "completed_date")]),
)
