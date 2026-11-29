"""Tests for API-layer request protection middleware."""

from contextlib import contextmanager

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from tako_vm.config import TakoVMConfig
from tako_vm.server.limits import ApiProtectionMiddleware


def create_client(
    *,
    api_max_payload_bytes: int = 1024,
    api_rate_limit_enabled: bool = True,
    api_rate_limit_requests: int = 2,
    api_rate_limit_window_seconds: int = 60,
) -> TestClient:
    """Create a minimal app client with API protection middleware."""
    config = TakoVMConfig(
        api_max_payload_bytes=api_max_payload_bytes,
        api_rate_limit_enabled=api_rate_limit_enabled,
        api_rate_limit_requests=api_rate_limit_requests,
        api_rate_limit_window_seconds=api_rate_limit_window_seconds,
    )

    app = FastAPI()
    app.add_middleware(ApiProtectionMiddleware, config_getter=lambda: config)

    @app.get("/limited")
    async def limited_endpoint():
        return {"ok": True}

    @app.post("/echo")
    async def echo_endpoint(request: Request):
        body = await request.body()
        return {"size": len(body)}

    @app.get("/ignore-body")
    async def ignore_body_endpoint():
        return {"ok": True}

    return TestClient(app)


@contextmanager
def create_server_app_client(config: TakoVMConfig):
    """Create client against the real server app with injected config."""
    from tako_vm.server.app import app as server_app
    from tako_vm.server.app import state as server_state

    had_config = hasattr(server_state, "config")
    previous_config = getattr(server_state, "config", None)
    server_state.config = config
    client = TestClient(server_app)
    try:
        yield client
    finally:
        client.close()
        if had_config:
            assert previous_config is not None
            server_state.config = previous_config
        else:
            delattr(server_state, "config")


class TestApiRateLimiting:
    """Rate limiting behavior."""

    def test_rate_limit_enforced(self):
        """Requests over the configured threshold return 429."""
        with create_client(api_rate_limit_requests=2, api_rate_limit_window_seconds=60) as client:
            assert client.get("/limited").status_code == 200
            assert client.get("/limited").status_code == 200

            blocked = client.get("/limited")
            assert blocked.status_code == 429
            assert "Retry-After" in blocked.headers
            assert int(blocked.headers["Retry-After"]) >= 1

            payload = blocked.json()
            assert "rate limit" in payload["detail"].lower()
            assert isinstance(payload.get("correlation_id"), str)
            assert payload["correlation_id"]

    def test_docs_endpoints_are_exempt(self):
        """Docs and schema endpoints bypass rate limiting."""
        with create_client(api_rate_limit_requests=1, api_rate_limit_window_seconds=60) as client:
            for _ in range(3):
                assert client.get("/docs").status_code == 200
                assert client.get("/openapi.json").status_code == 200

            # Exempt endpoints do not consume the normal quota.
            assert client.get("/limited").status_code == 200
            assert client.get("/limited").status_code == 429

    def test_rate_limit_can_be_disabled(self):
        """Disabling rate limiting allows repeated requests."""
        with create_client(api_rate_limit_enabled=False, api_rate_limit_requests=1) as client:
            for _ in range(5):
                assert client.get("/limited").status_code == 200


class TestApiPayloadLimit:
    """Payload size enforcement behavior."""

    def test_oversized_payload_rejected(self):
        """Payloads above configured max bytes return 413."""
        with create_client(api_max_payload_bytes=1024) as client:
            response = client.post(
                "/echo",
                content=b"x" * 1025,
                headers={"Content-Type": "application/octet-stream"},
            )

            assert response.status_code == 413
            payload = response.json()
            assert "payload too large" in payload["detail"].lower()
            assert "1024" in payload["detail"]
            assert isinstance(payload.get("correlation_id"), str)
            assert payload["correlation_id"]

    def test_payload_at_limit_allowed(self):
        """Payloads at configured max bytes are accepted."""
        with create_client(api_max_payload_bytes=1024) as client:
            response = client.post(
                "/echo",
                content=b"x" * 1024,
                headers={"Content-Type": "application/octet-stream"},
            )

            assert response.status_code == 200
            assert response.json()["size"] == 1024

    def test_oversized_chunked_payload_rejected_when_body_ignored(self):
        """Chunked oversized payloads are rejected even if route does not read body."""
        with create_client(api_max_payload_bytes=1024) as client:
            response = client.request(
                "GET", "/ignore-body", content=(b"x" * 1500 for _ in range(1))
            )

            assert response.status_code == 413
            payload = response.json()
            assert "payload too large" in payload["detail"].lower()
            assert isinstance(payload.get("correlation_id"), str)
            assert payload["correlation_id"]


class TestApiProtectionAppIntegration:
    """Integration checks against the real server app wiring."""

    def test_real_app_docs_exempt_and_non_exempt_limited(self):
        """Docs routes stay exempt while normal routes are rate-limited."""
        config = TakoVMConfig(
            api_rate_limit_enabled=True,
            api_rate_limit_requests=1,
            api_rate_limit_window_seconds=137,
        )

        with create_server_app_client(config) as client:
            for _ in range(3):
                assert client.get("/docs").status_code == 200
                assert client.get("/openapi.json").status_code == 200

            first = client.get("/does-not-exist")
            second = client.get("/does-not-exist")

            assert first.status_code == 404
            assert second.status_code == 429


class TestReceiveAfterBufferedBody:
    """The middleware buffers the request body and replays it downstream.

    Once the replay is exhausted, ``receive()`` must behave like the server's
    own: block until the client disconnects. A response can wait for a
    disconnect in a ``while True: await receive()`` loop, so a receive that
    never blocks is a busy loop that starves the event loop. With a Starlette
    whose ``FileResponse`` listens for disconnects, one artifact download
    then hangs the whole server.
    """

    @staticmethod
    def _run_through_middleware(downstream):
        import asyncio

        async def scenario():
            disconnected = asyncio.Event()
            pending = [{"type": "http.request", "body": b"{}", "more_body": False}]

            async def receive():
                if pending:
                    return pending.pop(0)
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                return None

            async def app(scope, app_receive, app_send):
                await downstream(app_receive, disconnected)

            scope = {
                "type": "http",
                "method": "GET",
                "path": "/anything",
                "headers": [],
                "client": ("127.0.0.1", 1234),
            }
            config = TakoVMConfig(api_rate_limit_enabled=False)
            middleware = ApiProtectionMiddleware(app, config_getter=lambda: config)
            await asyncio.wait_for(middleware(scope, receive, send), timeout=5)

        asyncio.run(scenario())

    def test_receive_blocks_until_disconnect_after_body_is_replayed(self):
        import asyncio

        seen = []

        async def downstream(receive, disconnected):
            seen.append(await receive())
            # No disconnect yet: this call must wait, not return at once.
            try:
                extra = await asyncio.wait_for(receive(), timeout=0.1)
            except asyncio.TimeoutError:
                extra = None
            seen.append(extra)
            disconnected.set()
            seen.append(await asyncio.wait_for(receive(), timeout=1))

        self._run_through_middleware(downstream)

        assert seen[0] == {"type": "http.request", "body": b"{}", "more_body": False}
        assert seen[1] is None, f"receive() returned {seen[1]!r} instead of waiting"
        assert seen[2] == {"type": "http.disconnect"}

    def test_disconnect_listener_does_not_starve_a_concurrent_sender(self):
        """The shape of a response that listens for a disconnect while it sends."""
        import asyncio

        sent = []

        async def downstream(receive, disconnected):
            await receive()

            async def stream():
                for chunk in (b"a", b"b", b"c"):
                    await asyncio.sleep(0)
                    sent.append(chunk)
                disconnected.set()

            task = asyncio.ensure_future(stream())
            spins = 0
            while (await receive())["type"] != "http.disconnect":
                # Fail here: a loop that never yields keeps wait_for from firing.
                spins += 1
                assert spins < 1000, "receive() returns without blocking"
            await task

        self._run_through_middleware(downstream)

        assert sent == [b"a", b"b", b"c"]

    def test_file_response_is_served_through_the_middleware(self, tmp_path):
        """End to end with a real FileResponse; needs no Docker or database."""
        from starlette.responses import FileResponse

        target = tmp_path / "report.txt"
        target.write_text("hello artifact")

        app = FastAPI()
        config = TakoVMConfig(api_rate_limit_enabled=False)
        app.add_middleware(ApiProtectionMiddleware, config_getter=lambda: config)

        @app.get("/file")
        async def file_endpoint():
            return FileResponse(target)

        with TestClient(app) as client:
            response = client.get("/file")

        assert response.status_code == 200
        assert response.text == "hello artifact"
