"""Cancellable I/O and response parsing for one bounded model dispatch."""

import asyncio
from threading import Event, Thread
from time import monotonic

import httpx


DEADLINE_EXTENSION = "solverscout_dispatch_deadline"
USAGE_EXTENSION = "solverscout_dispatch_usage"
CALLER_DEADLINE_EXTENSION = "solverscout_caller_deadline"


class DispatchDeadline:
    def __init__(self, expires_at, *, clock=monotonic, reason="P3_REQUEST_DEADLINE", on_expired=None):
        self.expires_at = expires_at
        self.clock = clock
        self.reason = reason
        self.on_expired = on_expired

    def expire(self):
        if self.on_expired is not None:
            self.on_expired(self.reason)
        raise httpx.ReadTimeout(self.reason)

    def remaining(self):
        remaining = self.expires_at - self.clock()
        if remaining <= 0:
            self.expire()
        return remaining

    def check(self):
        self.remaining()

    def run(self, parser):
        """Stop waiting for bounded-body validation at the same dispatch deadline."""
        self.check()
        done = Event()
        outcome = []

        def parse():
            try:
                outcome.append((parser(), None))
            except BaseException as error:
                outcome.append((None, error))
            finally:
                done.set()

        Thread(target=parse, name="provider-response-parser", daemon=True).start()
        if not done.wait(self.remaining()):
            self.expire()
        self.check()
        result, error = outcome[0]
        if error is not None:
            raise error
        return result


async def _receive(request, deadline, transport, body_limit):
    remaining = deadline.remaining()
    options = request.extensions.get("timeout", {})
    timeouts = {name: min(remaining, options[name]) if options.get(name) is not None else remaining
                for name in ("connect", "read", "write", "pool")}
    asynchronous = httpx.Request(request.method, request.url, headers=request.headers, content=request.read(),
                                 extensions={**request.extensions, "timeout": timeouts})
    client = httpx.AsyncClient(transport=transport if transport is not None else httpx.AsyncHTTPTransport(
        retries=0, verify=True, trust_env=False), follow_redirects=False, trust_env=False)
    response = None
    try:
        async with asyncio.timeout(deadline.remaining()):
            response = await client.send(asynchronous, stream=True)
            deadline.check()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                deadline.check()
                if len(body) + len(chunk) > body_limit:
                    raise httpx.DecodingError("Provider response body exceeds the allowed size")
                body.extend(chunk)
            deadline.check()
    except TimeoutError:
        deadline.expire()
    finally:
        async def close():
            try:
                if response is not None:
                    await response.aclose()
            finally:
                await client.aclose()

        cleanup = asyncio.create_task(close())
        finished, _ = await asyncio.wait({cleanup}, timeout=0.1)
        if not finished:
            cleanup.cancel()
            await asyncio.sleep(0)
        elif not cleanup.cancelled() and cleanup.exception() is not None:
            raise cleanup.exception()
    deadline.check()
    # iter_bytes already decoded this payload. The synchronous consumer must
    # not reapply the transfer or compression declared by the upstream response.
    headers = response.headers.copy()
    for name in ("content-encoding", "transfer-encoding", "content-length"):
        headers.pop(name, None)
    return httpx.Response(response.status_code, headers=headers, content=bytes(body),
                          extensions={**response.extensions, DEADLINE_EXTENSION: deadline})


def exchange(request, deadline, *, transport=None, body_limit=2 * 1024 * 1024):
    """Bridge the synchronous caller to one cancellable asynchronous HTTP exchange."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_receive(request, deadline, transport, body_limit))
    finally:
        # A platform DNS lookup already in progress may complete in the OS;
        # closing the loop does not wait for its default executor.
        loop.close()
