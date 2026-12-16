"""
A Strands model driven by a Python function, so tests run the real agent loop,
tools, files, and structured output included, without any LLM.
"""

from __future__ import annotations

import threading
import typing as T

from strands.models.model import Model

from onboarding_arbiter.models.streaming import Reply, ToolCall, reply_events


class Turn(T.NamedTuple):
    """What the script sees on each model call."""

    system_prompt: str
    messages: list[dict[str, T.Any]]
    tool_names: list[str]

    @property
    def number(self) -> int:
        """1 for the first model call of a conversation."""
        return sum(1 for m in self.messages if m["role"] == "assistant") + 1

    @property
    def user_text(self) -> str:
        """The text of every user message so far."""
        return "\n".join(
            block["text"]
            for m in self.messages
            if m["role"] == "user"
            for block in m["content"]
            if "text" in block
        )


class ScriptedModel(Model):
    """
    ``script(turn)`` returns the reply: a string, a list of :class:`ToolCall`,
    or an exception to raise.
    """

    def __init__(self, script: T.Callable[[Turn], T.Any], model_id: str = "scripted"):
        self.script = script
        self.config = {"model_id": model_id}
        self.turns: list[Turn] = []
        self._lock = threading.Lock()

    def update_config(self, **model_config):
        self.config.update(model_config)

    def get_config(self):
        return self.config

    async def structured_output(self, output_model, prompt, system_prompt=None, **kw):
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        turn = Turn(
            system_prompt or "",
            [dict(m) for m in messages],
            [spec["name"] for spec in tool_specs or []],
        )
        with self._lock:
            self.turns.append(turn)
        answer = self.script(turn)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, str):
            reply = Reply(text=answer, input_tokens=10, output_tokens=1)
        else:
            reply = Reply(tool_calls=answer, input_tokens=10, output_tokens=1)
        for event in reply_events(reply):
            yield event


def call(name: str, **arguments) -> ToolCall:
    """One tool call."""
    return ToolCall(name=name, input=arguments)
