"""Bound total network time and response size for Agent service calls."""

import asyncio
from time import monotonic

import httpx


def exchange(method, url, *, deadline, max_bytes, **kwargs):
    # Closing without shutting down the default executor avoids waiting for a cancelled DNS lookup.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_exchange(method, url, deadline, max_bytes, kwargs))
    finally:
        loop.close()


async def _exchange(method, url, deadline, max_bytes, kwargs):
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise TimeoutError
    # HTTPX's operation timeouts alone permit a peer to keep a request alive by dripping bytes.
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        async with client.stream(method, url, **kwargs) as response:
            payload = bytearray()
            async for chunk in response.aiter_bytes():
                if len(payload) + len(chunk) > max_bytes:
                    raise httpx.DecodingError("Response exceeds the configured size limit.")
                payload.extend(chunk)
            return httpx.Response(response.status_code, content=bytes(payload))
