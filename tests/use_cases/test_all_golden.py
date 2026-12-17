"""
What holds for the golden answers of every use case.
"""

import pytest

from onboarding_arbiter.api import fixed_plan_step, onboard
from onboarding_arbiter.cli import USE_CASES, load_use_case

CASES = [
    (suite, case)
    for suite in (load_use_case(name) for name in USE_CASES)
    for case in suite.cases
]


@pytest.mark.parametrize("suite, case", CASES, ids=[case.filename for _, case in CASES])
def test_issue_kinds_name_every_issue_of_a_right_column(suite, case):
    """Scoring accepts such an issue as the right answer, and no other."""
    result = onboard(
        suite.schema,
        case.path,
        mapping_step=fixed_plan_step(case.plan()),
        onboarding_config=suite.config,
    )
    found = {i.field_name: i.kind for i in result.plan.issues if i.field_name}
    on_top = {name: kind for name, kind in found.items() if name in case.sources}
    named = {n: kind for n, kind in case.issue_kinds.items() if n in case.sources}
    assert on_top == named
