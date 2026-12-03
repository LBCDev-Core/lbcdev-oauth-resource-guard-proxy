import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, dict(connect=5, write=30, pool=5, read=None)),
        (
            {
                "UPSTREAM_CONNECT_TIMEOUT": "1.5",
                "UPSTREAM_WRITE_TIMEOUT": "2",
                "UPSTREAM_POOL_TIMEOUT": "3",
                "UPSTREAM_READ_TIMEOUT": "4",
            },
            dict(connect=1.5, write=2, pool=3, read=4),
        ),
    ],
)
def test_upstream_request_timeouts(load_app, token, env, expected):
    main, seen = load_app(env=env)
    response = TestClient(main.app).get("/mcp", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert seen[0].extensions["timeout"] == expected


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("UPSTREAM_CONNECT_TIMEOUT", "0"),
        ("UPSTREAM_WRITE_TIMEOUT", "nan"),
        ("UPSTREAM_POOL_TIMEOUT", "inf"),
        ("UPSTREAM_READ_TIMEOUT", "-1"),
        ("MAX_REQUEST_BODY_BYTES", "0"),
        ("MAX_REQUEST_BODY_BYTES", "1.5"),
    ],
)
def test_invalid_limits_fail_at_startup(load_app, name, value):
    with pytest.raises(ValueError, match=f"^invalid {name}$"):
        load_app(env={name: value})


@pytest.mark.parametrize(
    "error", [httpx.ConnectTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.ReadTimeout]
)
def test_upstream_timeout_before_response_returns_504(load_app, token, monkeypatch, error):
    main, _ = load_app()

    async def send(request, *, stream):
        raise error("simulated upstream timeout")

    monkeypatch.setattr(main._client, "send", send)
    response = TestClient(main.app).get("/mcp", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 504


def test_read_timeout_during_stream_closes_upstream(load_app, token, monkeypatch):
    main, _ = load_app(env={"UPSTREAM_READ_TIMEOUT": "1"})

    class TimedOutStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"data: first\n\n"
            raise httpx.ReadTimeout("simulated upstream timeout")

        async def aclose(self):
            self.closed = True

    body = TimedOutStream()

    async def send(request, *, stream):
        return httpx.Response(200, stream=body, request=request)

    monkeypatch.setattr(main._client, "send", send)
    with pytest.raises(httpx.ReadTimeout):
        TestClient(main.app).get("/mcp", headers={"Authorization": f"Bearer {token}"})
    assert body.closed


def test_default_request_body_limit(load_app):
    main, _ = load_app()
    assert main.MAX_REQUEST_BODY_BYTES == 10 * 1024 * 1024


@pytest.mark.parametrize(
    ("content_length", "chunks", "status", "reads"),
    [
        ("4", [b"ab", b"cd"], 200, 2),
        ("5", [b"abcde"], 413, 0),
        (None, [b"ab", b"cd"], 200, 2),
        (None, [b"abc", b"de", b"f"], 413, 2),
        ("3", [b"abc", b"de"], 413, 2),
        ("invalid", [b"abc"], 400, 0),
    ],
)
def test_request_body_limit(load_app, token, content_length, chunks, status, reads):
    main, seen = load_app(env={"MAX_REQUEST_BODY_BYTES": "4"})
    received = []

    async def app(scope, receive, send):
        if content_length is None:
            scope["headers"] = [
                (key, value) for key, value in scope["headers"] if key != b"content-length"
            ]
        # Feed separate ASGI messages because TestClient buffers request content.
        async def receive_chunk():
            index = len(received)
            if index == len(chunks):
                return await receive()
            chunk = chunks[index]
            received.append(chunk)
            return {"type": "http.request", "body": chunk, "more_body": index + 1 < len(chunks)}

        await main.app(scope, receive_chunk, send)

    headers = {"Authorization": f"Bearer {token}"}
    if content_length is not None:
        headers["Content-Length"] = content_length
    response = TestClient(app).post("/mcp", headers=headers)
    assert response.status_code == status
    assert len(received) == reads
    if status == 200:
        assert len(seen) == 1
        assert seen[0].content == b"abcd"
    else:
        assert seen == []
