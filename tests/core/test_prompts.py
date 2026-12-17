"""
The rendered prompts of every agent: headings stand apart, nothing is left of
the template language, and the part about long text is there when it is needed.
"""

import re

import pytest

from onboarding_arbiter.api import onboard
from onboarding_arbiter.core.baselines import baseline_step
from onboarding_arbiter.use_cases import distributor_sales, repair_requests
from tests.agents import decide, fields_of
from tests.scripted_model import ScriptedModel
from tests.use_cases.golden_agents import golden_decisions, run_golden

CASES = [
    (distributor_sales.OrderFields, distributor_sales),
    (repair_requests.RepairFields, repair_requests),
]


@pytest.fixture(params=CASES, ids=["no long text", "long text"])
def prompts(request, tmp_path, monkeypatch):
    """Every system prompt of both modes, by the fields its agent works on."""
    fields, module = request.param
    models = []
    init = ScriptedModel.__init__

    def remember(self, *args, **kwargs):
        init(self, *args, **kwargs)
        models.append(self)

    monkeypatch.setattr(ScriptedModel, "__init__", remember)
    case, config = module.GOLDEN_CASES[0], module.ONBOARDING_CONFIG
    run_golden(fields, config, case, tmp_path)
    onboard(
        fields,
        case.path,
        model=ScriptedModel(lambda turn: decide(**golden_decisions(case))),
        mode="single",
        onboarding_config=config,
    )
    onboard(
        fields,
        case.path,
        mapping_step=baseline_step(
            "one_shot", ScriptedModel(lambda turn: "no"), config
        ),
        onboarding_config=config,
    )
    single, one_shot = models[1].turns[0], models[2].turns[0]
    found = {tuple(fields_of(t)): t.system_prompt for t in models[0].turns}
    return fields, {
        **found,
        "single": single.system_prompt,
        "one_shot": one_shot.system_prompt,
    }


def test_layout(prompts):
    for name, text in prompts[1].items():
        assert not re.search(r"[^\n]\n#+ ", text), name
        assert not re.search(r"^ \S", text, re.MULTILINE), name
        assert "\n\n\n" not in text, name
        assert "{%" not in text
        assert "{{" not in text


def test_long_text_is_explained_where_it_is_decided(prompts):
    fields, texts = prompts
    del texts["one_shot"]  # it has no tools to look further with
    for names, text in texts.items():
        decided = (
            names if isinstance(names, tuple) and names else [f.name for f in fields]
        )
        wanted = any(fields[name].value.is_long_text for name in decided)
        assert ("## Long text" in text) == wanted, names
