"""
Templating: render the Jinja2 Markdown templates shipped in ``templates/`` (the
agent's prompts and the onboarding report), and describe a pydantic model in a
prompt from its own docstring and field descriptions.

Entry point: :func:`render_template`. :func:`describe_model` is how a model an
LLM reads explains itself: its field descriptions are the single source of
truth, never copied into a template by hand.
"""

from __future__ import annotations

import inspect
import re
import typing as T
from pathlib import Path

import jinja2
from pydantic import BaseModel

#: Folder of the templates shipped with the framework.
TEMPLATES_DIR = Path(__file__).absolute().parent / "templates"


def tidy_markdown(text: str) -> str:
    """
    Collapse runs of blank lines into one and end with exactly one newline, so
    templates can stay readable without fighting Jinja2 whitespace control.
    """
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n") + "\n"


def render_template(
    template_path: str | Path,
    filters: dict[str, T.Callable[..., T.Any]] | None = None,
    **variables: T.Any,
) -> str:
    """
    Render a Jinja2 Markdown template file, then :func:`tidy_markdown` it.
    Undefined variables raise an error instead of rendering as empty.

    :param filters: extra Jinja2 filters, by name.
    """
    template_path = Path(template_path)
    env = jinja2.Environment(
        # A template copied from here still finds the parts that it includes.
        loader=jinja2.FileSystemLoader([str(template_path.parent), str(TEMPLATES_DIR)]),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        undefined=jinja2.StrictUndefined,
        autoescape=False,
    )
    if filters:
        env.filters.update(filters)
    text = env.get_template(template_path.name).render(**variables)
    return tidy_markdown(text)


def docstring_paragraph(obj: T.Any) -> str:
    """
    The docstring of a class or function as one paragraph.
    """
    return " ".join(inspect.cleandoc(obj.__doc__ or "").split())


def _nested_model(annotation: T.Any) -> type[BaseModel] | None:
    """
    The pydantic model inside a field annotation such as ``X``, ``list[X]``,
    ``X | None``, or ``dict[str, list[X]]``, if any.
    """
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        return annotation
    for arg in T.get_args(annotation):
        nested = _nested_model(arg)
        if nested is not None:
            return nested
    return None


def describe_model(model: type[BaseModel], depth: int = 0) -> str:
    """
    A nested Markdown list of a model's fields and their descriptions,
    recursing into nested models.
    """
    indent = "  " * depth
    lines = []
    for name, info in model.model_fields.items():
        if info.exclude:
            continue  # it is not in the JSON either
        lines.append(f"{indent}- `{name}`: {info.description}")
        nested = _nested_model(info.annotation)
        if nested is not None:
            lines.append(f"{indent}  Each one has:")
            lines.append(describe_model(nested, depth + 1))
    return "\n".join(lines)
