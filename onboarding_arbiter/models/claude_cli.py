"""
A Strands model that runs on the local Claude Code CLI (``claude -p``), so the
project runs on a developer's machine with the login it already has: no API
key and no cloud account to set up.

The CLI has no way to hand it foreign tool definitions, so tool use is done in
plain text: the prompt lists the tools as "actions", and the model answers with
one JSON object naming the actions to run. Strands then runs them as usual. The
CLI's own tools, settings, and MCP servers are all switched off.

It starts one process per model call, which suits a demo and evaluations. In
production, pass a Strands model that talks to an API instead.

Entry point: :class:`ClaudeCliModel`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import typing as T

from pydantic import ValidationError
from strands.models.model import Model
from strands.types.exceptions import ModelThrottledException

from .streaming import Reply, ToolCall, reply_events

#: CLI model alias used when none is given.
DEFAULT_MODEL_ID = "haiku"
#: Seconds one model call may take.
DEFAULT_TIMEOUT = 300.0
#: Times a reply that is not in the required format is asked for again.
MAX_FORMAT_RETRIES = 2

PROTOCOL = """
# How to reply

A host program runs this conversation and carries out actions for you. The
actions are listed below. They are not native tools: never try to call them
natively. To use them, reply with exactly one JSON object and nothing else:

{"text": "<short remark, may be empty>", "actions": [{"name": "<action>", "input": {<arguments>}}]}

- List every action you want now; independent ones run together.
- The host replies with the result of each action, and you continue.
- Escape double quotes and line breaks inside JSON strings.
- Use only these action names, with input that fits their JSON schema.

# Actions

"""


class ClaudeCliError(RuntimeError):
    """
    The CLI is missing, failed, or timed out.
    """


def _tool_result_text(result: dict[str, T.Any]) -> str:
    parts = []
    for item in result.get("content", []):
        if "json" in item:
            parts.append(json.dumps(item["json"], ensure_ascii=False))
        else:
            parts.append(item.get("text", ""))
    return "\n".join(parts)


def render_conversation(messages: list[dict[str, T.Any]]) -> str:
    """
    The conversation as one prompt. Each turn is one JSON line, so text inside
    an action result can never look like a new turn.
    """
    names: dict[str, str] = {}
    lines = []
    for message in messages:
        text = "\n".join(b["text"] for b in message["content"] if "text" in b)
        calls = []
        results = []
        for block in message["content"]:
            if "toolUse" in block:
                use = block["toolUse"]
                names[use["toolUseId"]] = use["name"]
                calls.append({"name": use["name"], "input": use["input"]})
            elif "toolResult" in block:
                result = block["toolResult"]
                results.append(
                    {
                        "action": names.get(result["toolUseId"], "?"),
                        "status": result.get("status", "success"),
                        "result": _tool_result_text(result),
                    }
                )
        turn: dict[str, T.Any] = {"from": "you", "text": text, "actions": calls}
        if message["role"] == "user":
            turn = {"from": "host"}
            if text:
                turn["text"] = text
            if results:
                turn["action_results"] = results
        lines.append(json.dumps(turn, ensure_ascii=False))
    return "\n".join(
        ["The conversation so far, one turn per line:", "", *lines, ""]
        + ["Write your next turn as one JSON object."]
    )


def render_system_prompt(
    system_prompt: str | None,
    tool_specs: list[dict[str, T.Any]] | None,
    tool_choice: dict[str, T.Any] | None = None,
) -> str:
    """
    The agent's system prompt, then the reply format and the actions.
    """
    parts = [system_prompt or ""]
    if tool_specs:
        parts.append(PROTOCOL)
        for spec in tool_specs:
            schema = json.dumps(spec["inputSchema"]["json"], ensure_ascii=False)
            parts.append(
                f"## {spec['name']}\n\n{spec['description']}\n\nInput schema: {schema}\n"
            )
        forced = (tool_choice or {}).get("tool", {}).get("name")
        if forced:
            parts.append(f"Your next turn must use the action `{forced}`.")
    return "\n".join(parts)


def _without_surrogates(value: T.Any) -> T.Any:
    """
    A JSON value whose strings can be encoded. JSON lets a model write half of
    a character pair, such as ``"\\ud83d"``, which no later step could store.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [_without_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {
            _without_surrogates(key): _without_surrogates(item)
            for key, item in value.items()
        }
    return value


def _is_overload(message: str) -> bool:
    """
    Whether waiting a little can help. An account's usage limit also comes as
    a 429, but lasts for hours.
    """
    if re.search(r"usage limit|hit your limit|resets", message, re.I):
        return False
    return re.search(r"\b(429|529)\b|overloaded", message, re.I) is not None


def parse_reply(text: str, tool_names: list[str]) -> tuple[str, list[ToolCall]]:
    """
    Read the model's JSON object, tolerating a code fence or words around it.

    :raises ValueError: saying what is wrong, for the model to fix.
    """
    start = text.find("{")
    if start < 0:
        raise ValueError("the reply holds no JSON object")
    try:
        data, _ = json.JSONDecoder(strict=False).raw_decode(text[start:])
    except json.JSONDecodeError as e:
        raise ValueError(f"the reply is not valid JSON: {e}") from e
    data = _without_surrogates(data)
    actions = data.get("actions") or []
    if not isinstance(actions, list):
        raise ValueError('"actions" must be a list')
    try:
        calls = [ToolCall.model_validate(action) for action in actions]
    except ValidationError as e:
        raise ValueError(
            f'each action needs a "name" and an "input" object: {e}'
        ) from e
    unknown = [c.name for c in calls if c.name not in tool_names]
    if unknown:
        raise ValueError(f"unknown actions {unknown}; use only {tool_names}")
    return str(data.get("text") or ""), calls


class ClaudeCliModel(Model):
    """
    Runs every model call through ``claude -p``.

    :param model_id: a model alias or ID the CLI accepts, such as ``haiku``.
    :param timeout: seconds one model call may take.
    :param executable: the CLI to run; found on PATH by default.
    """

    def __init__(
        self,
        model_id: str = DEFAULT_MODEL_ID,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        executable: str = "claude",
    ):
        self.config: dict[str, T.Any] = {"model_id": model_id}
        self.timeout = timeout
        self.executable = executable

    def update_config(self, **model_config: T.Any) -> None:
        """
        Change the model configuration.
        """
        self.config.update(model_config)

    def get_config(self) -> dict[str, T.Any]:
        """
        The model configuration.
        """
        return self.config

    def command(self, system_prompt_path: str) -> list[str]:
        """
        The command line of one model call; the conversation goes to stdin.
        """
        return [
            shutil.which(self.executable) or self.executable,
            "-p",
            *("--model", self.config["model_id"]),
            *("--output-format", "json"),
            *("--system-prompt-file", system_prompt_path),
            *("--tools", ""),
            *("--setting-sources", ""),
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]

    async def _run(self, system_prompt: str, prompt: str) -> dict[str, T.Any]:
        # An empty folder as the working directory: no project files, and no
        # project instructions, leak into the model's context.
        with tempfile.TemporaryDirectory(prefix="claude-cli-") as folder:
            path = os.path.join(folder, "system_prompt.md")
            with open(path, "w", encoding="utf-8", errors="replace") as f:
                f.write(system_prompt)
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.command(path),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=folder,
                )
            except FileNotFoundError as e:
                raise ClaudeCliError(
                    f"{self.executable!r} not found; install Claude Code and log in, "
                    "or pass another Strands model"
                ) from e
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(prompt.encode("utf-8", "replace")), self.timeout
                )
            except TimeoutError as e:
                raise ClaudeCliError(f"no reply within {self.timeout:g} s") from e
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        try:
            data = json.loads(stdout)
        except ValueError as e:
            detail = (stderr or stdout).decode("utf-8", "replace").strip()[:500]
            raise ClaudeCliError(f"exit code {process.returncode}: {detail}") from e
        if data.get("is_error"):
            message = str(data.get("result") or data.get("subtype"))
            if _is_overload(message):
                raise ModelThrottledException(message)  # Strands waits and retries
            raise ClaudeCliError(message)
        return data

    async def reply(
        self,
        messages: list[dict[str, T.Any]],
        tool_specs: list[dict[str, T.Any]] | None = None,
        system_prompt: str | None = None,
        tool_choice: dict[str, T.Any] | None = None,
    ) -> Reply:
        """
        One model reply. A reply in the wrong format is sent back with the
        reason, at most :data:`MAX_FORMAT_RETRIES` times; after that its text
        is passed on as it is.
        """
        system = render_system_prompt(system_prompt, tool_specs, tool_choice)
        prompt = render_conversation(messages)
        names = [spec["name"] for spec in tool_specs or []]
        reply = Reply()
        for attempt in range(MAX_FORMAT_RETRIES + 1):
            data = await self._run(system, prompt)
            usage = data.get("usage") or {}
            reply.input_tokens += sum(
                usage.get(key) or 0
                for key in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            )
            reply.output_tokens += usage.get("output_tokens") or 0
            reply.latency_ms += data.get("duration_ms") or 0
            reply.text = data.get("result") or ""
            if not names:
                break
            try:
                reply.text, reply.tool_calls = parse_reply(reply.text, names)
                break
            except ValueError as e:
                if attempt == 0:
                    prompt += "\n\nYour last reply could not be read: "
                else:
                    prompt += "\n\nStill not readable: "
                prompt += f"{e}. Reply again with one JSON object."
        return reply

    async def stream(
        self, messages, tool_specs=None, system_prompt=None, **kwargs: T.Any
    ) -> T.AsyncIterator[dict[str, T.Any]]:
        """
        One model call, as Strands stream events.
        """
        reply = await self.reply(
            messages, tool_specs, system_prompt, kwargs.get("tool_choice")
        )
        for event in reply_events(reply):
            yield event

    async def structured_output(self, output_model, prompt, system_prompt=None, **kw):
        """
        Not supported; pass ``structured_output_model`` to the agent instead.
        """
        raise NotImplementedError("pass structured_output_model to the agent call")
        yield  # makes this an async generator, as the interface asks
