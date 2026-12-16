import jinja2
import pytest

from onboarding_arbiter.core.candidates import MappingContext
from onboarding_arbiter.core.templating import (
    describe_model,
    docstring_paragraph,
    render_template,
    tidy_markdown,
)


def test_tidy_markdown():
    assert tidy_markdown("\n\n# a\n\n\n\nb\n\n\n") == "# a\n\nb\n"


def test_render_template(tmp_path):
    template = tmp_path / "t.jinja"
    template.write_text("{{ name | shout }}\n\n\n\nend", encoding="utf-8")
    assert (
        render_template(template, filters={"shout": str.upper}, name="hi")
        == "HI\n\nend\n"
    )
    template.write_text("{{ name }}", encoding="utf-8")
    with pytest.raises(jinja2.UndefinedError):
        render_template(template)


def test_docstring_paragraph():
    text = docstring_paragraph(MappingContext)
    assert text.startswith("What deterministic code worked out")
    assert "\n" not in text
    assert docstring_paragraph(lambda: None) == ""


def test_describe_model():
    text = describe_model(MappingContext)
    assert text.startswith("- `n_rows`: Number of data rows")
    assert "  Each one has:\n  - `field_name`:" in text
    assert "    - `parse_rate`: Share of the column's non-empty values" in text
    assert "  - `samples`: Raw values of sampled rows" in text
