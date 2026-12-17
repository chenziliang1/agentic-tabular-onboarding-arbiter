"""
Claude through the Claude API, billed to the caller's Claude Console account.

Credentials come from the environment, as the Anthropic SDK finds them: an
``ant auth login`` sign-in or ``ANTHROPIC_API_KEY``. They are never an argument
here, so they cannot end up in a run folder or a shell history.
"""

import typing as T

from strands.models import CacheConfig
from strands.models.anthropic import AnthropicModel

#: Model used when none is named.
DEFAULT_MODEL_ID = "claude-sonnet-5-5"
#: Most tokens one reply may have, thinking included.
MAX_TOKENS = 64_000

#: How much the model thinks before it acts; more costs more.
Effort = T.Literal["low", "medium", "high", "xhigh", "max"]
DEFAULT_EFFORT: Effort = "medium"


def claude_api_model(
    model_id: str = DEFAULT_MODEL_ID,
    *,
    effort: Effort = DEFAULT_EFFORT,
    client_args: dict[str, T.Any] | None = None,
) -> AnthropicModel:
    """
    A Strands model that calls the Claude API.

    Give agents a function that calls this, such as
    ``lambda: claude_api_model()``, not one shared model: its client belongs to
    one event loop, and every agent runs in its own.

    An agent resends its whole conversation every turn, so prompt caching is
    on: what was sent before costs a fraction of the normal price.

    :param model_id: a Claude model ID that takes an effort level.
    :param effort: how much the model thinks.
    :param client_args: settings of the Anthropic client, such as ``timeout``.
    """
    return AnthropicModel(
        client_args=client_args,
        model_id=model_id,
        max_tokens=MAX_TOKENS,
        cache_config=CacheConfig(),
        params={"output_config": {"effort": effort}},
    )
