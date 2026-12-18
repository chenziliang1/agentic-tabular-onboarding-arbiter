"""
The rendered prompts of every agent: headings stand apart, nothing is left of
the template language, and the part about long text is there when it is needed.
"""

import re

import pytest

from onboarding_arbiter.api import onboard
from onboarding_arbiter.core.baselines import baseline_step
from onboarding_arbiter.core.field_spec import iter_field_specs
from onboarding_arbiter.core.templating import TEMPLATES_DIR, render_template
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
    onboard(
        fields,
        case.path,
        mapping_step=baseline_step(
            "per_field", ScriptedModel(lambda turn: "no"), config
        ),
        onboarding_config=config,
    )
    single, one_shot = models[1].turns[0], models[2].turns[0]
    found = {tuple(fields_of(t)): t.system_prompt for t in models[0].turns}
    per_field = {("per_field", *fields_of(t)): t.system_prompt for t in models[3].turns}
    assert len(per_field) == len(fields)
    return fields, {
        **found,
        **per_field,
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
    assert "get_column_values" not in texts["one_shot"]  # it has no tools
    for names, text in texts.items():
        if isinstance(names, tuple) and names[:1] == ("per_field",):
            assert "get_column_values" not in text
            names = names[1:]
        decided = (
            names if isinstance(names, tuple) and names else [f.name for f in fields]
        )
        wanted = any(fields[name].value.is_long_text for name in decided)
        assert ("## Long text" in text) == wanted, names


def test_the_per_field_brief_fits_the_per_field_call(prompts):
    for names, text in prompts[1].items():
        if not (isinstance(names, tuple) and names[:1] == ("per_field",)):
            continue
        for heading in re.findall(r"described under (.+?) in the system prompt", text):
            assert f"\n## {heading}\n" in text, (names, heading)
        # It has no tools, so it knows the columns off its shortlist by name only.
        assert "look at these" not in text, names


@pytest.mark.parametrize(
    "name", ["system_prompt", "field_system_prompt", "arbiter_system_prompt"]
)
def test_a_copied_template_still_finds_its_parts(name, tmp_path):
    copy = tmp_path / "mine.md.jinja"
    copy.write_text((TEMPLATES_DIR / f"{name}.md.jinja").read_text())
    specs = list(iter_field_specs(repair_requests.RepairFields))
    text = render_template(
        copy,
        group=None,
        groups={},
        spec=specs[0],
        specs=specs,
        other_specs=[],
        tools=[],
        table_name="raw",
        row_no_column="_row_no",
        context_fields="",
        context_doc="",
        thresholds={spec.field_name: 0.7 for spec in specs},
        review_threshold=0.7,
        max_candidates=7,
        max_tied=8,
        max_partial=3,
        allow_column_reuse=False,
        cross_field_notes=[],
        extra_instructions=[],
    )
    assert "## Long text" in text
