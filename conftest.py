"""Shared test fixtures.

Living at the repo root, this also puts the root on sys.path so `agui_server`
imports cleanly from tests/.
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

# Must be set before agui_server is imported — it checks for the key at import
# time and raises if it's missing. A dummy is fine; no test calls the real API.
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test-dummy")

import agui_server
import orders


def sse_events(body: str) -> list[dict]:
    """Parse an SSE response body into the list of JSON payloads it carried."""
    return [
        json.loads(line[len("data: ") :])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


# --- fake Claude stream -----------------------------------------------------
#
# The server consumes the SDK's raw event stream (so it can route tool-argument
# deltas separately from text) and then calls get_final_message(). These
# helpers mimic both halves.


def _text_delta(text: str, index: int = 0):
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(type="text_delta", text=text),
    )


def _tool_start(tool_id: str, name: str, index: int):
    return SimpleNamespace(
        type="content_block_start",
        index=index,
        content_block=SimpleNamespace(type="tool_use", id=tool_id, name=name),
    )


def _tool_args(partial_json: str, index: int):
    return SimpleNamespace(
        type="content_block_delta",
        index=index,
        delta=SimpleNamespace(type="input_json_delta", partial_json=partial_json),
    )


def _tool_stop(index: int):
    return SimpleNamespace(type="content_block_stop", index=index)


class Turn:
    """One model turn: some streamed text, optionally some tool calls.

    `tools` entries are (tool_call_id, tool_name, arguments dict).
    """

    def __init__(self, text=(), tools=()):
        self.text = list(text)
        self.tools = list(tools)

    def events(self):
        events = [_text_delta(chunk) for chunk in self.text]
        for index, (tool_id, name, arguments) in enumerate(self.tools, start=1):
            events.append(_tool_start(tool_id, name, index))
            events.append(_tool_args(json.dumps(arguments), index))
            events.append(_tool_stop(index))
        return events

    def final(self):
        content = []
        if self.text:
            content.append(SimpleNamespace(type="text", text="".join(self.text)))
        for tool_id, name, arguments in self.tools:
            content.append(
                SimpleNamespace(type="tool_use", id=tool_id, name=name, input=arguments)
            )
        return SimpleNamespace(
            content=content,
            stop_reason="tool_use" if self.tools else "end_turn",
            stop_details=None,
        )


class _FakeStream:
    def __init__(self, turn: Turn, delay: float):
        self._turn = turn
        self._delay = delay

    def __aiter__(self):
        async def generate():
            for event in self._turn.events():
                if self._delay:
                    await asyncio.sleep(self._delay)
                yield event

        return generate()

    @property
    async def text_stream(self):
        """The SDK stream exposes both raw events and a text-only view; the
        order agent iterates events, the expense agent uses this one."""
        for chunk in self._turn.text:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield chunk

    async def get_final_message(self):
        return self._turn.final()


def make_stream(chunks=(), delay: float = 0.0, turns=None):
    """Stand-in for client.messages.stream().

    Successive calls replay successive turns, so a tool round-trip can be
    scripted. Once the turns run out the last one repeats.
    """
    sequence = list(turns) if turns is not None else [Turn(text=chunks)]
    state = {"index": 0}

    @asynccontextmanager
    async def stream(**kwargs):
        stream.calls.append(kwargs)
        turn = sequence[min(state["index"], len(sequence) - 1)]
        state["index"] += 1
        yield _FakeStream(turn, delay)

    stream.calls = []
    return stream


def failing_stream(exc: Exception):
    """A stand-in that raises instead of streaming."""

    @asynccontextmanager
    async def stream(**kwargs):
        raise exc
        yield  # pragma: no cover — unreachable, keeps this a generator

    return stream


# --- fixtures ---------------------------------------------------------------


@pytest.fixture
def app():
    return agui_server.app


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


@pytest.fixture
def patch_claude(monkeypatch):
    """Swap the Claude stream for a stand-in. Returns the installer."""

    def install(stream):
        monkeypatch.setattr(agui_server.client.messages, "stream", stream)
        return stream

    return install


@pytest.fixture(autouse=True)
def clean_state():
    """Orders and the discount log are module state, and a discount mutates the
    stored order — reset both so tests cannot leak into one another."""
    orders.reset()
    agui_server.applied_discounts.clear()
    agui_server.raised_escalations.clear()
    yield
    orders.reset()
    agui_server.applied_discounts.clear()
    agui_server.raised_escalations.clear()


@pytest.fixture
def run_input():
    """A minimal RunAgentInput body, camelCase as it arrives over the wire."""
    return {
        "threadId": "thread-1",
        "runId": "run-1",
        "state": {},
        "messages": [{"id": "m1", "role": "user", "content": "Hi there"}],
        "tools": [],
        "context": [],
        "forwardedProps": {},
    }
