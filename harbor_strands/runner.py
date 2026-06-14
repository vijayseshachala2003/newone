"""Runs inside the Harbor task container. Invoked by StrandsInstalledAgent."""

from __future__ import annotations

import argparse
import copy
import os
import sys
from collections.abc import AsyncGenerator
from typing import Any

from strands import Agent
from strands.hooks import (
    AfterModelCallEvent,
    BeforeModelCallEvent,
    BeforeToolCallEvent,
    HookProvider,
    HookRegistry,
)
from strands.models.litellm import LiteLLMModel
from strands.types.content import ContentBlock, Messages
from strands.types.exceptions import MaxTokensReachedException
from strands.types.streaming import StreamEvent
from strands_tools import shell
from typing_extensions import override

# Keep model responses bounded; Harbor tasks need tool calls, not long essays.
_DEFAULT_MAX_TOKENS = 8192
# Qwen via OpenRouter often hits 8192 on hard tasks; bump when Harbor passes the default.
_QWEN_MIN_MAX_TOKENS = 16384

_SYSTEM_PROMPT = """\
You are a terminal agent solving Harbor benchmark tasks inside a Linux container.

Rules:
- Use the shell tool on every turn. Your first turn MUST run a shell command (e.g. `pwd` and `ls -la`).
- Do not write long plans or tutorials; keep reasoning short and execute commands.
- Inspect command output, then run the next command. Iterate until required files exist.
- Commands run non-interactively (no prompts). Pass flags like `-y` when needed.
- Work in the task working directory (often /app). Create outputs exactly as specified.
"""

_NUDGE_NO_SHELL = (
    "You must invoke the shell tool now. Run `pwd && ls -la` in the task directory, "
    "then continue solving the task with further shell commands."
)


def _uses_openai_chat_completions(model_id: str) -> bool:
    """Models that use OpenAI-style chat completions (no reasoning replay)."""
    mid = model_id.lower()
    if mid.startswith("anthropic/"):
        return False
    if mid.startswith("openrouter/") or "/qwen" in mid or "qwen" in mid.split("/")[-1]:
        return True
    return mid.startswith("openai/") or mid.startswith("gpt-")


def _resolve_max_tokens(model_id: str, max_tokens: int) -> int:
    if _uses_openai_chat_completions(model_id) and "qwen" in model_id.lower():
        return max(max_tokens, _QWEN_MIN_MAX_TOKENS)
    return max_tokens


def _strip_reasoning_blocks(messages: Messages) -> bool:
    """Remove reasoningContent blocks OpenAI chat APIs cannot replay on later turns."""
    changed = False
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        kept: list[ContentBlock] = []
        for block in content:
            if "reasoningContent" in block:
                changed = True
                continue
            if "toolUse" in block:
                tool_use = block["toolUse"]
                if "reasoningSignature" in tool_use:
                    block = copy.deepcopy(block)
                    del block["toolUse"]["reasoningSignature"]
                    changed = True
            kept.append(block)
        if kept != content:
            message["content"] = kept
    return changed


class HarborLiteLLMModel(LiteLLMModel):
    """LiteLLM wrapper that drops provider reasoning streams for chat-completions models."""

    def __init__(self, *, drop_reasoning: bool = True, **model_config: Any) -> None:
        self._drop_reasoning = drop_reasoning
        super().__init__(**model_config)

    @override
    @classmethod
    def format_request_message_content(cls, content: ContentBlock, **kwargs: Any) -> dict[str, Any]:
        if "reasoningContent" in content:
            text = (
                content.get("reasoningContent", {})
                .get("reasoningText", {})
                .get("text", "")
            )
            return {"type": "text", "text": text}
        return super().format_request_message_content(content, **kwargs)

    @override
    async def _process_choice_content(
        self,
        choice: Any,
        data_type: str | None,
        tool_calls: dict[int, list[Any]],
        is_streaming: bool = True,
    ) -> AsyncGenerator[tuple[str | None, StreamEvent], None]:
        if not self._drop_reasoning:
            async for item in super()._process_choice_content(
                choice, data_type, tool_calls, is_streaming=is_streaming
            ):
                yield item
            return

        content_source = choice.delta if is_streaming else choice.message

        if hasattr(content_source, "content") and content_source.content:
            chunks, data_type = self._stream_switch_content("text", data_type)
            for chunk in chunks:
                yield data_type, chunk
            chunk = self.format_chunk(
                {
                    "chunk_type": "content_delta",
                    "data_type": "text",
                    "data": content_source.content,
                }
            )
            yield data_type, chunk

        if hasattr(content_source, "tool_calls") and content_source.tool_calls:
            if is_streaming:
                for tool_call in content_source.tool_calls:
                    tool_calls.setdefault(tool_call.index, []).append(tool_call)
            else:
                for i, tool_call in enumerate(content_source.tool_calls):
                    tool_calls.setdefault(i, []).append(tool_call)


class StripReasoningContentHook(HookProvider):
    """Strip reasoning blocks from history before each model call (avoids OpenAI warnings)."""

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeModelCallEvent, self._before_model)
        registry.add_callback(AfterModelCallEvent, self._after_model)

    def _before_model(self, event: BeforeModelCallEvent) -> None:
        _strip_reasoning_blocks(event.agent.messages)

    def _after_model(self, event: AfterModelCallEvent) -> None:
        if event.exception is not None:
            return
        _strip_reasoning_blocks(event.agent.messages)


def _message_has_tool_use(message: dict[str, Any] | None) -> bool:
    if not message:
        return False
    for block in message.get("content") or []:
        if isinstance(block, dict) and "toolUse" in block:
            return True
    return False


class MaxTurnsHook(HookProvider):
    """Stop the agent loop after a fixed number of model turns (Terminus-like cap)."""

    def __init__(self, max_turns: int) -> None:
        self._max_turns = max_turns
        self._model_turns = 0

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(AfterModelCallEvent, self._after_model)
        registry.add_callback(BeforeModelCallEvent, self._before_model)
        registry.add_callback(BeforeToolCallEvent, self._before_tool)

    def _request_state(self, invocation_state: dict[str, Any]) -> dict[str, Any]:
        return invocation_state.setdefault("request_state", {})

    def _after_model(self, event: AfterModelCallEvent) -> None:
        if event.stop_response is None:
            return
        self._model_turns += 1
        if self._model_turns >= self._max_turns:
            self._request_state(event.invocation_state)["stop_event_loop"] = True

    def _before_model(self, event: BeforeModelCallEvent) -> None:
        if self._model_turns >= self._max_turns:
            self._request_state(event.invocation_state)["stop_event_loop"] = True

    def _before_tool(self, event: BeforeToolCallEvent) -> None:
        if self._model_turns >= self._max_turns:
            event.cancel_tool = (
                f"Maximum model turns ({self._max_turns}) reached. "
                "Do not run more shell commands; finish with your current results."
            )


class RequireShellFirstTurnHook(HookProvider):
    """Retry once if the model's first turn does not call the shell tool."""

    def __init__(self) -> None:
        self._saw_first_turn = False
        self._nudged = False

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(AfterModelCallEvent, self._after_model)

    def _after_model(self, event: AfterModelCallEvent) -> None:
        if self._saw_first_turn or event.exception is not None:
            return
        if event.stop_response is None:
            return
        self._saw_first_turn = True
        if _message_has_tool_use(event.stop_response.message):
            return
        if self._nudged:
            return
        self._nudged = True
        event.agent.messages.append(
            {"role": "user", "content": [{"text": _NUDGE_NO_SHELL}]},
        )
        event.retry = True


def _configure_litellm() -> None:
    os.environ.setdefault("LITELLM_LOG", "ERROR")
    try:
        import litellm

        litellm.suppress_debug_info = True
    except ImportError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Strands agent runner for Harbor")
    parser.add_argument(
        "--model",
        required=True,
        help="LiteLLM model id (e.g. anthropic/claude-sonnet-4-6)",
    )
    parser.add_argument("--instruction", required=True, help="Task instruction text")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=_DEFAULT_MAX_TOKENS,
        help=f"Max tokens per model response (default: {_DEFAULT_MAX_TOKENS})",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=80,
        help="Max model turns before stopping (default: 80)",
    )
    args = parser.parse_args()

    os.environ.setdefault("STRANDS_NON_INTERACTIVE", "true")
    if "SHELL_DEFAULT_TIMEOUT" not in os.environ:
        os.environ["SHELL_DEFAULT_TIMEOUT"] = "60"

    _configure_litellm()

    max_tokens = _resolve_max_tokens(args.model, args.max_tokens)
    drop_reasoning = _uses_openai_chat_completions(args.model)
    model = HarborLiteLLMModel(
        model_id=args.model,
        params={"max_tokens": max_tokens},
        drop_reasoning=drop_reasoning,
    )
    hooks: list[HookProvider] = [RequireShellFirstTurnHook()]
    if drop_reasoning:
        hooks.append(StripReasoningContentHook())
    if args.max_turns > 0:
        hooks.append(MaxTurnsHook(max_turns=args.max_turns))
    agent = Agent(
        model=model,
        tools=[shell],
        system_prompt=_SYSTEM_PROMPT,
        hooks=hooks,
    )
    try:
        agent(args.instruction)
    except MaxTokensReachedException as exc:
        print(
            "strands_runner: model hit max_tokens without finishing. "
            "Try a stronger model (e.g. anthropic/claude-sonnet-4-6) or pass --max-tokens.",
            file=sys.stderr,
        )
        print(f"strands_runner: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"strands_runner: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
