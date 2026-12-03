"""Live call monitoring — hear a call while it is happening.

Every second of a call's audio already passes through this process: the
telephony provider streams it over a websocket and the pipeline's audio buffer
sees both directions merged. Monitoring taps that existing stream and relays it
over Redis, so a supervisor's browser can listen to a call in progress *without
touching the call itself* — no conference, no second leg, no provider API, and
nothing that can drop the AI mid-sentence.

(Moving a live call into a conference, which is how transfer works, replaces
the provider's stream and takes the AI off the call. That is right for a
transfer and fatal for listening in.)

Redis is the fan-out because the API runs several independent workers: a
browser's monitor socket almost never lands on the worker holding the call.

Nothing is published unless somebody is actually listening — a call with no
listener costs one *cached* Redis lookup per audio chunk, and the publish path
never raises into the pipeline.

The audio buffer emits a chunk every ``AudioConfig.buffer_size_seconds`` (5 s),
so a listener hears the call that far behind live.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import AsyncIterator, Dict, Optional, Tuple

import redis.asyncio as aioredis
from loguru import logger

from api.constants import REDIS_URL

# How long a listener's presence marker survives without a refresh. The socket
# refreshes every LISTENER_REFRESH_SECONDS, so a browser that vanishes stops
# the publishing within this window.
LISTENER_TTL_SECONDS = 30
LISTENER_REFRESH_SECONDS = 10

# A monitor token is minted for one call and redeemed immediately by the
# browser, so it only has to outlive the round trip.
TOKEN_TTL_SECONDS = 120

# Presence lookups are cached this long, so a busy call does not ask Redis
# "is anyone listening?" for every chunk of audio.
PRESENCE_CACHE_SECONDS = 1.0

_redis_client: Optional[aioredis.Redis] = None

# run_id -> (answer, cached_at)
_presence_cache: Dict[str, Tuple[bool, float]] = {}


async def _redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        # Audio is raw bytes; do not let redis-py try to decode it.
        _redis_client = await aioredis.from_url(REDIS_URL, decode_responses=False)
    return _redis_client


def audio_channel(run_id: str | int) -> str:
    return f"monitor:audio:{run_id}"


def listeners_key(run_id: str | int) -> str:
    return f"monitor:listeners:{run_id}"


def meta_key(run_id: str | int) -> str:
    return f"monitor:meta:{run_id}"


def token_key(token: str) -> str:
    return f"monitor:token:{token}"


# --------------------------------------------------------------------------
# Publishing side (runs inside the call's pipeline)
# --------------------------------------------------------------------------


def _prune_presence_cache(now: float) -> None:
    """Keep the cache from growing by one dead entry per call, forever."""
    if len(_presence_cache) < 256:
        return
    stale = [k for k, (_, at) in _presence_cache.items() if (now - at) > 60]
    for k in stale:
        _presence_cache.pop(k, None)


async def has_listener(run_id: str | int) -> bool:
    """Is a supervisor listening to this call right now? Cached briefly."""
    key = str(run_id)
    now = time.monotonic()
    cached = _presence_cache.get(key)
    if cached and (now - cached[1]) < PRESENCE_CACHE_SECONDS:
        return cached[0]

    _prune_presence_cache(now)

    try:
        redis = await _redis()
        present = bool(await redis.exists(listeners_key(run_id)))
    except Exception as e:  # Redis down: monitoring is off, the call goes on.
        logger.debug(f"live monitor presence check failed for {run_id}: {e}")
        present = False

    _presence_cache[key] = (present, now)
    return present


async def publish_audio(
    run_id: str | int,
    audio: bytes,
    sample_rate: int,
    num_channels: int,
) -> None:
    """Relay one chunk of call audio to whoever is listening.

    Called from the pipeline's audio handler. It must never raise and must
    never block the call: with no listener it does nothing but a cached lookup.
    """
    if not audio:
        return
    if not await has_listener(run_id):
        return

    try:
        redis = await _redis()
        # The listener needs to know how to play what it is about to receive.
        await redis.setex(
            meta_key(run_id),
            LISTENER_TTL_SECONDS,
            json.dumps({"sample_rate": sample_rate, "num_channels": num_channels}),
        )
        await redis.publish(audio_channel(run_id), audio)
    except Exception as e:
        logger.debug(f"live monitor publish failed for {run_id}: {e}")


# --------------------------------------------------------------------------
# Listening side (runs inside the monitor websocket)
# --------------------------------------------------------------------------


async def mark_listening(run_id: str | int) -> None:
    """Announce (or renew) that somebody is listening to this call."""
    redis = await _redis()
    await redis.setex(listeners_key(run_id), LISTENER_TTL_SECONDS, b"1")


async def stop_listening(run_id: str | int) -> None:
    """Best-effort: stop the audio flowing as soon as the listener leaves."""
    try:
        redis = await _redis()
        await redis.delete(listeners_key(run_id))
    except Exception as e:
        logger.debug(f"live monitor listener cleanup failed for {run_id}: {e}")


async def get_audio_format(run_id: str | int) -> Optional[dict]:
    """The sample rate / channel count of the audio being published, if known."""
    try:
        redis = await _redis()
        raw = await redis.get(meta_key(run_id))
        return json.loads(raw) if raw else None
    except Exception:
        return None


class AudioStream:
    """A live subscription to one call's audio.

    Subscribing is deliberately separate from consuming: the caller must
    ``open()`` (which completes the Redis SUBSCRIBE) *before* announcing itself
    as a listener. An async generator would only subscribe on its first
    iteration, leaving a window where the pipeline sees a listener and
    publishes into a channel nobody is on yet — the opening moment of the call
    is exactly what a supervisor wants to hear.
    """

    def __init__(self, run_id: str | int):
        self._run_id = run_id
        self._pubsub = None

    async def open(self) -> "AudioStream":
        redis = await _redis()
        self._pubsub = redis.pubsub(ignore_subscribe_messages=True)
        await self._pubsub.subscribe(audio_channel(self._run_id))
        return self

    async def chunks(self) -> AsyncIterator[bytes]:
        if self._pubsub is None:
            raise RuntimeError("AudioStream.open() must be awaited before chunks()")
        async for message in self._pubsub.listen():
            if message and message.get("type") == "message":
                data = message.get("data")
                if data:
                    yield data

    async def close(self) -> None:
        if self._pubsub is None:
            return
        try:
            await self._pubsub.unsubscribe(audio_channel(self._run_id))
            await self._pubsub.aclose()
        except Exception:
            pass
        finally:
            self._pubsub = None


# --------------------------------------------------------------------------
# Tokens — the browser never sees the organization's API key
# --------------------------------------------------------------------------


async def mint_token(organization_id: int, run_id: str | int) -> Tuple[str, int]:
    """Create a short-lived token that grants listening to exactly one call."""
    token = secrets.token_urlsafe(32)
    redis = await _redis()
    await redis.setex(
        token_key(token),
        TOKEN_TTL_SECONDS,
        json.dumps(
            {"organization_id": organization_id, "run_id": str(run_id)}
        ).encode(),
    )
    return token, TOKEN_TTL_SECONDS


async def resolve_token(token: str) -> Optional[dict]:
    """Look up a monitor token. Single use: redeeming it burns it."""
    if not token:
        return None
    try:
        redis = await _redis()
        key = token_key(token)
        raw = await redis.get(key)
        if not raw:
            return None
        await redis.delete(key)
        return json.loads(raw)
    except Exception as e:
        logger.warning(f"live monitor token lookup failed: {e}")
        return None
