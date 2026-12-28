import asyncio
import gzip
import json
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest

from p_mc_optimizer.llm import provider
from p_mc_optimizer.llm.agent_provider import send_once
from p_mc_optimizer.llm.dispatch_deadline import (
    CALLER_DEADLINE_EXTENSION, DEADLINE_EXTENSION, USAGE_EXTENSION, DispatchDeadline, exchange,
)
from scripts.p3_live_acceptance import DispatchBudget, MODEL as CAMPAIGN_MODEL, PROFILE_URL


URL = "https://provider.example.invalid/v1"
MODEL = "deadline-fixture"
USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
BODY = json.dumps({
    "model": MODEL, "usage": USAGE,
    "choices": [{"message": {"role": "assistant", "content": "valid response"}, "finish_reason": "stop"}],
}).encode()


class Clock:
    def __init__(self, value=0):
        self.value = value

    def __call__(self):
        return self.value


class TimedStream(httpx.AsyncByteStream):
    def __init__(self, clock, steps, body=BODY):
        self.clock = clock
        self.steps = steps
        self.body = body
        self.closed = False

    async def __aiter__(self):
        for index, timestamp in enumerate(self.steps, 1):
            self.clock.value = timestamp
            yield self.body[(index - 1) * len(self.body) // len(self.steps):index * len(self.body) // len(self.steps)]

    async def aclose(self):
        self.closed = True


def _catalog(transport, *, campaign=False):
    body = {"model": CAMPAIGN_MODEL, "max_completion_tokens": 64,
            "response_format": {"json_schema": {"name": "advisor_v2"}}} if campaign else {}
    return provider.call_provider(
        SimpleNamespace(request_timeout_seconds=180, base_url=PROFILE_URL if campaign else URL,
                        model=CAMPAIGN_MODEL if campaign else MODEL),
        "fake-unissued-key", "advisor.v2", None, transport=transport, sanitize=lambda data: data,
        prepared=SimpleNamespace(provenance={}, body_bytes=json.dumps(body).encode()),
    )


def _native(transport, sanitize=lambda data: data):
    return send_once(
        SimpleNamespace(base_url=URL, model=MODEL, token_limit_field="max_completion_tokens", max_output_tokens=4096),
        "fake-unissued-key", [], [], 4096, 90, transport=transport, sanitize=sanitize, before_send=lambda value: None,
        execution_mode="offline_fixture",
    )


@pytest.mark.parametrize(("start", "end", "steps", "reason"), [
    (0, 90, [49, 91], "P3_REQUEST_DEADLINE"),
    (850, 900, [880, 899, 940], "P3_CAMPAIGN_DEADLINE"),
])
def test_catalog_response_delivered_after_request_or_campaign_deadline_never_reaches_parser(
    tmp_path, monkeypatch, start, end, steps, reason,
):
    clock = Clock()
    budget = DispatchBudget(tmp_path, clock=clock)
    clock.value = start
    stream = TimedStream(clock, steps)

    def fake_exchange(request, deadline):
        assert CALLER_DEADLINE_EXTENSION in request.extensions
        assert deadline.expires_at == end and deadline.reason == reason
        return exchange(request, deadline, transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream)))

    def send(request):
        return budget.send(fake_exchange, request)

    monkeypatch.setattr(provider, "_parse_response", lambda *args: pytest.fail("A late response reached the parser"))
    result = _catalog(httpx.MockTransport(send), campaign=True)
    assert result["status"] == "outcome_unknown"
    assert result["error"]["error_code"] == "PROVIDER_TIMEOUT"
    assert result["metadata"]["usage"] is None
    assert budget.blocked == reason and budget.counts == {"A": 1, "B": 0}
    journal = [json.loads(line) for line in budget.ledger.read_text().splitlines()]
    assert [row["event"] for row in journal] == ["reserved", "outcome_unknown"]
    assert journal[1]["reason"] == reason and journal[1]["usage_status"] == "unknown"
    assert stream.closed


class StalledStream(httpx.AsyncByteStream):
    closed = False
    cancelled = False

    async def __aiter__(self):
        try:
            yield b"{"
            await asyncio.Event().wait()
        finally:
            self.cancelled = True

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("stage", ["headers", "body"])
def test_deadline_cancels_stalled_io_and_releases_transport(stage):
    stream = StalledStream()
    waiting = False
    cancelled = False

    async def handler(_):
        nonlocal waiting, cancelled
        if stage == "headers":
            waiting = True
            try:
                await asyncio.Event().wait()
            finally:
                cancelled = True
        return httpx.Response(200, stream=stream)

    start = monotonic()
    with pytest.raises(httpx.ReadTimeout, match="P3_REQUEST_DEADLINE"):
        exchange(httpx.Request("POST", URL), DispatchDeadline(start + 0.05), transport=httpx.MockTransport(handler))
    assert monotonic() - start < 1
    if stage == "headers":
        assert waiting and cancelled
    else:
        assert stream.cancelled and stream.closed


def test_native_complete_compressed_response_inside_deadline_preserves_body_and_usage():
    clock = Clock()
    deadline = DispatchDeadline(90, clock=clock, on_expired=lambda why: pytest.fail(why))
    stream = TimedStream(clock, [10, 20], gzip.compress(BODY))

    def send(request):
        def responder(_):
            return httpx.Response(200, headers={"Content-Encoding": "gzip", "x-request-id": "fake"}, stream=stream)

        response = exchange(request, deadline, transport=httpx.MockTransport(responder))
        assert response.headers["x-request-id"] == "fake"
        assert response.extensions[DEADLINE_EXTENSION] is deadline
        return response

    result = _native(httpx.MockTransport(send))
    assert result["status"] == "received"
    assert result["raw"] == json.loads(BODY)
    assert result["metadata"]["usage"] == USAGE
    assert stream.closed


@pytest.mark.parametrize("kind", ["catalog", "native"])
def test_response_processing_overrun_is_rejected_with_reported_usage(monkeypatch, kind):
    clock = Clock()
    stopped = []
    deadline = DispatchDeadline(90, clock=clock, on_expired=stopped.append)
    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, content=BODY, extensions={DEADLINE_EXTENSION: deadline, USAGE_EXTENSION: USAGE},
    ))

    def overrun(value):
        clock.value = 91
        return value

    if kind == "catalog":
        def parse(*_):
            return overrun({"status": "succeeded", "output": {}})

        monkeypatch.setattr(provider, "_parse_response", parse)
        result = _catalog(transport)
    else:
        result = _native(transport, sanitize=overrun)
        assert result["raw"] is None
        assert result["metadata"]["dispatch_started"] and result["metadata"]["response_received"]
    assert result["status"] == "outcome_unknown"
    assert result["error"]["error_code"] == "PROVIDER_TIMEOUT"
    assert result["metadata"]["usage"] == USAGE
    assert stopped == ["P3_REQUEST_DEADLINE"]
