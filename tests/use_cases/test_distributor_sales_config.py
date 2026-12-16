from onboarding_arbiter.api import OnboardingConfig, build_system_prompt
from onboarding_arbiter.use_cases.distributor_sales.config import (
    ONBOARDING_CONFIG,
)
from onboarding_arbiter.use_cases.distributor_sales.schema import (
    OrderFields,
)


def test_config_reaches_the_prompt():
    assert isinstance(ONBOARDING_CONFIG, OnboardingConfig)
    prompt = build_system_prompt(
        OrderFields,
        [],
        agent_config=ONBOARDING_CONFIG.agent,
        validation_config=ONBOARDING_CONFIG.validation,
        ranking_config=ONBOARDING_CONFIG.ranking,
    )
    assert "## Facts about how fields relate" in prompt
    assert "order_date is never later than it" in prompt
