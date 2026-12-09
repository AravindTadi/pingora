"""Offline LLM stand-ins for tests and for running the stack without AWS credentials."""

from __future__ import annotations

import copy
import itertools
from collections.abc import Callable
from typing import Any

from app.ai.llm import LLMResponse

_ids = itertools.count(1)


def text_response(text: str) -> LLMResponse:
    return LLMResponse(content=[{"type": "text", "text": text}], stop_reason="end_turn")


def tool_call(name: str, args: dict[str, Any] | None = None, *, preface: str | None = None) -> LLMResponse:
    blocks: list[dict[str, Any]] = []
    if preface:
        blocks.append({"type": "text", "text": preface})
    blocks.append({"type": "tool_use", "id": f"toolu_fake_{next(_ids)}", "name": name, "input": args or {}})
    return LLMResponse(content=blocks, stop_reason="tool_use")


def tool_calls(*calls: tuple[str, dict[str, Any]]) -> LLMResponse:
    return LLMResponse(
        content=[
            {"type": "tool_use", "id": f"toolu_fake_{next(_ids)}", "name": name, "input": args} for name, args in calls
        ],
        stop_reason="tool_use",
    )


class ScriptedLLM:
    """Returns queued responses in order and records every request it receives."""

    def __init__(self, responses: list[LLMResponse | Callable[[dict[str, Any]], LLMResponse]] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[dict[str, Any]] = []

    def queue(self, *responses: LLMResponse | Callable[[dict[str, Any]], LLMResponse]) -> None:
        self.responses.extend(responses)

    async def create(self, **kwargs: Any) -> LLMResponse:
        self.requests.append(copy.deepcopy(kwargs))
        if not self.responses:
            return text_response("(no scripted response)")
        nxt = self.responses.pop(0)
        return nxt(kwargs) if callable(nxt) else nxt


class EchoLLM:
    """LLM_PROVIDER=fake: answers without calling AWS, useful for wiring checks."""

    async def create(self, **kwargs: Any) -> LLMResponse:
        last = kwargs["messages"][-1]["content"]
        text = last[-1]["text"] if isinstance(last, list) else str(last)
        return text_response(f"(offline mode) You said: {text}")
