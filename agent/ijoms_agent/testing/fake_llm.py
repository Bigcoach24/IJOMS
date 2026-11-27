"""A deterministic fake model for offline tests: no network, no API key.

Each call to the model pops the next scripted step::

    fake = FakeLlm([
        call("search_products", query="oily skin"),        # the model calls a tool
        final(reply="Try this serum.", pick_skus=["GR-SERUM-30"]),   # then answers
    ])
    result = await engine.run_turn(business, repo, state, "what for oily skin?", llm=fake)

A step is an ``LlmResponse``, an exception (raised as if the API failed), a ``Hang`` (sleeps, to
test timeouts), or a callable ``(LlmRequest) -> step`` for answers that depend on the request.
``fake.requests`` keeps every request, so tests can check what the model was shown.

``final(...)`` answers through ADK's ``set_model_response`` tool, exactly as Gemini does when an
agent has both tools and an output schema.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Iterable, Union

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import errors, types
from pydantic import PrivateAttr


@dataclass
class Hang:
    seconds: float


Step = Union[LlmResponse, BaseException, Hang, Callable[[LlmRequest], Any]]

_USAGE = types.GenerateContentResponseUsageMetadata(prompt_token_count=100, candidates_token_count=20)


def _response(part: types.Part) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[part]), usage_metadata=_USAGE)


def call(tool_name: str, /, **args: Any) -> LlmResponse:
    """The model calls tool ``tool_name`` with ``args``."""
    return _response(types.Part(function_call=types.FunctionCall(name=tool_name, args=args)))


def final(reply: str = "Happy to help with your skin.", **fields: Any) -> LlmResponse:
    """The model's structured answer (AgentReply fields)."""
    return call("set_model_response", reply=reply, **fields)


def text(value: str) -> LlmResponse:
    """A plain text answer (for testing malformed output)."""
    return _response(types.Part(text=value))


def rate_limited() -> errors.ClientError:
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


def overloaded() -> errors.ServerError:
    return errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})


class FakeLlm(BaseLlm):
    model: str = "fake-llm"
    _script: list[Step] = PrivateAttr(default_factory=list)
    _requests: list[LlmRequest] = PrivateAttr(default_factory=list)

    def __init__(self, script: Iterable[Step] = (), **kw: Any) -> None:
        super().__init__(**kw)
        self._script = list(script)

    @property
    def requests(self) -> list[LlmRequest]:
        return self._requests

    @property
    def remaining(self) -> int:
        return len(self._script)

    def add(self, *steps: Step) -> "FakeLlm":
        self._script.extend(steps)
        return self

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self._requests.append(llm_request)
        if not self._script:
            raise AssertionError("FakeLlm: script exhausted (the engine called the model more than scripted)")
        step: Any = self._script.pop(0)
        if callable(step) and not isinstance(step, (LlmResponse, BaseException, Hang)):
            step = step(llm_request)
        if isinstance(step, Hang):
            await asyncio.sleep(step.seconds)
            raise AssertionError("FakeLlm: Hang step outlived the timeout")
        if isinstance(step, BaseException):
            raise step
        yield step


# --------------------------------------------------------------------------- request helpers

def user_text(req: LlmRequest) -> str:
    """All user-role text the model was sent in this request."""
    out = []
    for c in req.contents or []:
        if c.role == "user":
            out += [p.text for p in c.parts or [] if p.text]
    return "\n".join(out)


def system_text(req: LlmRequest) -> str:
    si = req.config.system_instruction if req.config else None
    if si is None:
        return ""
    if isinstance(si, str):
        return si
    parts = getattr(si, "parts", None) or []
    return "\n".join(p.text or "" for p in parts)


def tool_names(req: LlmRequest) -> list[str]:
    names: list[str] = []
    for t in (req.config.tools or []) if req.config else []:
        for fd in getattr(t, "function_declarations", None) or []:
            names.append(fd.name)
    return names
