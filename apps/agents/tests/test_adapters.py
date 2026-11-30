import asyncio
from time import monotonic

import httpx
import pytest

from agent_service import adapters, transport
from agent_service.adapters import Evidence


def test_http_adapter_bounds_whole_exchange(monkeypatch):
    started = False
    cancelled = False

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal started, cancelled
            started = True
            try:
                for chunk in (b'{"status":', b'"pending",', b'"jobId":"late-job"}'):
                    await asyncio.sleep(0.15)
                    yield chunk
            except asyncio.CancelledError:
                cancelled = True
                raise

    async def slow_provider(request):
        return httpx.Response(202, stream=SlowBody())

    client = httpx.AsyncClient
    monkeypatch.setattr(transport.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(slow_provider), **kwargs,
    ))
    monkeypatch.setenv("T07_TEST_PROVIDER_URL", "http://provider.invalid")
    adapter = adapters.HttpAdapter({"connection": "T07_TEST_PROVIDER", "model": "test", "outputLimit": 20})
    assert adapter.submit("call", "answer", {}, deadline=monotonic() + 0.3) == Evidence("unknown")
    assert started and cancelled


def test_unresolvable_schema_returns_invalid_output():
    schema = {"type": "object", "$ref": "#/$defs/missing"}
    result = adapters.validated_result(Evidence("completed", result={"reply": "text"}), schema)
    assert result is None

def test_invalid_http_adapter_port_fails_before_submission(monkeypatch):
    monkeypatch.setenv("T07_TEST_PROVIDER_URL", "http://provider.invalid:not-a-port")
    with pytest.raises(adapters.AdapterUnavailable):
        adapters.HttpAdapter({"connection": "T07_TEST_PROVIDER"})


def test_elapsed_absolute_deadline_does_not_open_an_http_client():
    exchange = transport._exchange("POST", "http://provider.invalid", monotonic() - 1, 100, {})
    with pytest.raises(TimeoutError):
        exchange.send(None)
