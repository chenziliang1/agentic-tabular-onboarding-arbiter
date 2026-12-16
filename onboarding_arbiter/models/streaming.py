"""
Turn one complete model reply into the event stream Strands expects, for model
backends that do not stream.

Entry point: :func:`reply_events`.
"""

from __future__ import annotations

import json
import typing as T
import uuid

from pydantic import BaseModel, Field


class ToolCall(BaseModel):
    """
    One tool call requested by the model.
    """

    # fmt: off
    name: str = Field()  #: Tool name.
    input: dict[str, T.Any] = Field(default_factory=dict)  #: Tool arguments.
    # fmt: on


class Reply(BaseModel):
    """
    One complete model reply: text, tool calls, or both.
    """

    # fmt: off
    text: str = Field(default="")  #: What the model said.
    tool_calls: list[ToolCall] = Field(default_factory=list)  #: Tools to run before the next turn; empty ends the turn.
    input_tokens: int = Field(default=0)  #: Tokens sent, cached ones included.
    output_tokens: int = Field(default=0)  #: Tokens generated.
    latency_ms: int = Field(default=0)  #: Wall time of the model call.
    # fmt: on


def reply_events(reply: Reply) -> T.Iterator[dict[str, T.Any]]:
    """
    The Strands stream events of one reply.
    """
    yield {"messageStart": {"role": "assistant"}}
    # Strands rejects a message without content, so an empty reply gets a space.
    if reply.text or not reply.tool_calls:
        yield {"contentBlockStart": {"start": {}}}
        yield {"contentBlockDelta": {"delta": {"text": reply.text or " "}}}
        yield {"contentBlockStop": {}}
    for call in reply.tool_calls:
        tool_use = {"name": call.name, "toolUseId": f"tool_{uuid.uuid4().hex[:24]}"}
        arguments = json.dumps(call.input, ensure_ascii=False)
        yield {"contentBlockStart": {"start": {"toolUse": tool_use}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": arguments}}}}
        yield {"contentBlockStop": {}}
    yield {
        "messageStop": {"stopReason": "tool_use" if reply.tool_calls else "end_turn"}
    }
    yield {
        "metadata": {
            "usage": {
                "inputTokens": reply.input_tokens,
                "outputTokens": reply.output_tokens,
                "totalTokens": reply.input_tokens + reply.output_tokens,
            },
            "metrics": {"latencyMs": reply.latency_ms},
        }
    }
