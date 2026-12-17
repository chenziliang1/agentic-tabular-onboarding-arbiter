"""
Claude through the Claude API, billed to the caller's Claude Console account.

Credentials come from the environment, as the Anthropic SDK finds them: an
``ant auth login`` sign-in or ``ANTHROPIC_API_KEY``. They are never an argument
here, so they cannot end up in a run folder or a shell history.
"""

import copy
import typing as T

import anthropic
from strands.models import CacheConfig
from strands.models.anthropic import AnthropicModel

#: Model used when none is named.
DEFAULT_MODEL_ID = "claude-sonnet-5-5"
#: Most tokens one reply may have, thinking included.
MAX_TOKENS = 64_000

#: How much the model thinks before it acts; more costs more.
Effort = T.Literal["low", "medium", "high", "xhigh", "max"]
DEFAULT_EFFORT: Effort = "medium"


class _ClaudeApiModel(AnthropicModel):
    """
    Strands' model with a client of its own for every call. A client's
    connections belong to one event loop, and Strands runs each agent call in a
    new loop: one client for all of them leaves connections behind that can no
    longer be closed, and fails when agents share the model.
    """

    def __init__(self, client_args: dict[str, T.Any], **model_config: T.Any):
        super().__init__(client_args=client_args, **model_config)
        self._client_args = client_args

    async def stream(self, *args: T.Any, **kwargs: T.Any) -> T.AsyncIterator[T.Any]:
        """
        One model call, as Strands stream events.
        """
        async with anthropic.AsyncAnthropic(**self._client_args) as client:
            call = copy.copy(self)
            call.client = client
            async for event in AnthropicModel.stream(call, *args, **kwargs):
                yield event


def claude_api_model(
    model_id: str = DEFAULT_MODEL_ID,
    *,
    effort: Effort = DEFAULT_EFFORT,
    client_args: dict[str, T.Any] | None = None,
) -> AnthropicModel:
    """
    A Strands model that calls the Claude API. Agents may share it.

    An agent resends its whole conversation every turn, so prompt caching is
    on: what was sent before costs a fraction of the normal price.

    :param model_id: a Claude model ID that takes an effort level.
    :param effort: how much the model thinks.
    :param client_args: settings of the Anthropic client, such as ``timeout``.
        Every call makes a client from them, so ``http_client`` does not work.
    """
    return _ClaudeApiModel(
        client_args=client_args or {},
        model_id=model_id,
        max_tokens=MAX_TOKENS,
        cache_config=CacheConfig(),
        params={"output_config": {"effort": effort}},
    )
