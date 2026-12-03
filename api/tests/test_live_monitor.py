"""Supervisor listen-in: the Redis relay, the pipeline tap, the ticket and the socket.

The relay runs against the test Redis (REDIS_URL in .env.test); each test uses
its own run id, so nothing collides.
"""

import asyncio
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.routes.live_monitor import router
from api.services.pipecat.event_handlers import register_audio_data_handler
from api.services.telephony import live_monitor


@pytest.fixture
async def run_id():
    rid = random.randint(10_000_000, 99_999_999)
    live_monitor._presence_cache.clear()
    yield rid
    redis = await live_monitor._redis()
    for key in (live_monitor.listeners_key(rid), live_monitor.meta_key(rid)):
        await redis.delete(key)
    live_monitor._presence_cache.clear()


# ----------------------------------------------------------------- relay


async def test_nothing_is_published_while_nobody_listens(run_id):
    await live_monitor.publish_audio(run_id, b"\x01\x02", 8000, 1)

    assert await live_monitor.get_audio_format(run_id) is None


async def test_a_listener_receives_the_calls_audio_and_its_format(run_id):
    stream = await live_monitor.AudioStream(run_id).open()
    await live_monitor.mark_listening(run_id)
    try:
        await live_monitor.publish_audio(run_id, b"\x01\x02\x03\x04", 8000, 1)
        chunk = await asyncio.wait_for(stream.chunks().__anext__(), timeout=5)
    finally:
        await stream.close()
        await live_monitor.stop_listening(run_id)

    assert chunk == b"\x01\x02\x03\x04"
    assert await live_monitor.get_audio_format(run_id) == {
        "sample_rate": 8000,
        "num_channels": 1,
    }


async def test_presence_is_cached_briefly_then_rechecked(run_id):
    await live_monitor.mark_listening(run_id)
    assert await live_monitor.has_listener(run_id) is True

    await live_monitor.stop_listening(run_id)
    assert await live_monitor.has_listener(run_id) is True, "still cached"

    live_monitor._presence_cache.clear()
    assert await live_monitor.has_listener(run_id) is False


async def test_a_ticket_works_once_for_one_call():
    token, ttl = await live_monitor.mint_token(11, 5)

    assert ttl == live_monitor.TOKEN_TTL_SECONDS
    assert await live_monitor.resolve_token(token) == {
        "organization_id": 11,
        "run_id": "5",
    }
    assert await live_monitor.resolve_token(token) is None
    assert await live_monitor.resolve_token("not-a-token") is None
    assert await live_monitor.resolve_token("") is None


async def test_the_call_never_notices_when_redis_is_down(run_id):
    broken = AsyncMock(side_effect=ConnectionError("down"))
    with patch.object(live_monitor, "_redis", broken):
        assert await live_monitor.has_listener(run_id) is False
        with patch.object(live_monitor, "has_listener", AsyncMock(return_value=True)):
            await live_monitor.publish_audio(run_id, b"\x01", 8000, 1)  # must not raise


# ------------------------------------------------------------------- tap


class _AudioBuffer:
    def __init__(self):
        self.handlers = {}

    def event_handler(self, name):
        def register(fn):
            self.handlers[name] = fn
            return fn

        return register


async def test_the_pipeline_relays_each_audio_chunk_and_keeps_recording():
    buffer = _AudioBuffer()
    buffers = SimpleNamespace(mixed=SimpleNamespace(append=AsyncMock()))
    register_audio_data_handler(buffer, 77, buffers)

    with patch.object(
        live_monitor, "publish_audio", AsyncMock(side_effect=RuntimeError("x"))
    ) as publish:
        await buffer.handlers["on_audio_data"](buffer, b"\x01\x02", 8000, 1)

    publish.assert_awaited_once_with(77, b"\x01\x02", 8000, 1)
    buffers.mixed.append.assert_awaited_once_with(b"\x01\x02")


# ---------------------------------------------------------------- ticket


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _ticket(client, *, key_ok=True, run=SimpleNamespace(id=5, is_completed=False)):
    get_run = AsyncMock(return_value=run)
    with (
        patch(
            "api.routes.live_monitor.db_client.validate_api_key",
            AsyncMock(
                return_value=SimpleNamespace(organization_id=11) if key_ok else None
            ),
        ),
        patch("api.routes.live_monitor.db_client.get_workflow_run", get_run),
        patch.object(
            live_monitor, "mint_token", AsyncMock(return_value=("tok-1", 120))
        ),
        patch(
            "api.routes.live_monitor.get_backend_endpoints",
            AsyncMock(return_value=("https://api.test", "wss://api.test")),
        ),
    ):
        response = client.post(
            "/public/agent/runs/5/monitor", headers={"X-API-Key": "k"}
        )
    return response, get_run


def test_a_ticket_is_issued_for_a_live_call_in_the_keys_organization(client):
    response, get_run = _ticket(client)

    assert response.status_code == 200
    assert response.json() == {
        "workflow_run_id": 5,
        "token": "tok-1",
        "ws_url": "wss://api.test/api/v1/telephony/monitor/tok-1",
        "expires_in": 120,
    }
    get_run.assert_awaited_once_with(5, organization_id=11)


def test_no_ticket_for_an_ended_unknown_or_unauthorised_call(client):
    assert (
        _ticket(client, run=SimpleNamespace(id=5, is_completed=True))[0].status_code
        == 409
    )
    assert _ticket(client, run=None)[0].status_code == 404
    assert _ticket(client, key_ok=False)[0].status_code == 401


# ---------------------------------------------------------------- socket


def test_the_socket_refuses_a_bad_ticket(client):
    with patch.object(live_monitor, "resolve_token", AsyncMock(return_value=None)):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/telephony/monitor/bad") as ws:
                ws.receive_json()

    assert closed.value.code == 4401


def test_the_socket_plays_the_call_then_says_it_ended(client):
    class _Stream:
        closed = False

        def __init__(self, run_id):
            self.run_id = run_id

        async def open(self):
            return self

        async def chunks(self):
            for chunk in (b"\x01\x02", b"\x03\x04"):
                yield chunk

        async def close(self):
            _Stream.closed = True

    mark, stop = AsyncMock(), AsyncMock()
    with (
        patch.object(
            live_monitor,
            "resolve_token",
            AsyncMock(return_value={"organization_id": 11, "run_id": "5"}),
        ),
        patch.object(live_monitor, "AudioStream", _Stream),
        patch.object(live_monitor, "mark_listening", mark),
        patch.object(live_monitor, "stop_listening", stop),
        patch.object(
            live_monitor,
            "get_audio_format",
            AsyncMock(return_value={"sample_rate": 8000, "num_channels": 1}),
        ),
    ):
        with client.websocket_connect("/telephony/monitor/tok-1") as ws:
            hello = ws.receive_json()
            frames = [ws.receive_bytes(), ws.receive_bytes()]
            ended = ws.receive_json()

    assert hello == {
        "type": "hello",
        "run_id": "5",
        "sample_rate": 8000,
        "num_channels": 1,
    }
    assert frames == [b"\x01\x02", b"\x03\x04"]
    assert ended == {"type": "ended", "run_id": "5"}
    mark.assert_awaited()
    stop.assert_awaited_once_with("5")
    assert _Stream.closed
