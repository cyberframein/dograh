"""Per-caller inbound spam protection.

Stock Dograh limits how many calls an organization runs at once; it has no
limit on how often ONE caller may ring in. A number that redials an inbound
line over and over ties up the agent and burns minutes. When this is switched
on for an organization, an inbound call is turned away before anything starts
if its caller is blocked, or has called more than ``max_calls`` times within
``window_sec`` — which also blocks them for ``block_sec``.

Settings live in the organization's configuration store (durable); the call
counters and blocks live in Redis (short-lived by nature). Off by default, so
an organization that never configures it behaves exactly like stock.

Fails open: if Redis or the database cannot be reached, the call goes through —
turning every caller away because a counter is unavailable would be worse.
"""

from __future__ import annotations

import json
import time
from typing import Any

import redis.asyncio as aioredis
from loguru import logger

from api.constants import REDIS_URL
from api.db import db_client
from api.enums import OrganizationConfigurationKey

SETTINGS_KEY = OrganizationConfigurationKey.INBOUND_CALLER_PROTECTION.value

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "max_calls": 5,
    "window_sec": 300,
    "block_sec": 3600,
}

_RATE_KEY = "inbound_protection:rate:{org_id}:{caller}"
_BLOCK_KEY = "inbound_protection:block:{org_id}:{caller}"
_LOG_KEY = "inbound_protection:log:{org_id}"
_LOG_SIZE = 500

_redis_client: aioredis.Redis | None = None


async def _get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = await aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis_client


async def get_settings(organization_id: int) -> dict[str, Any]:
    saved = await db_client.get_configuration_value(organization_id, SETTINGS_KEY, {})
    return {**DEFAULT_SETTINGS, **(saved if isinstance(saved, dict) else {})}


async def save_settings(
    organization_id: int, settings: dict[str, Any]
) -> dict[str, Any]:
    clean = {
        **DEFAULT_SETTINGS,
        **{k: settings[k] for k in DEFAULT_SETTINGS if k in settings},
    }
    await db_client.upsert_configuration(organization_id, SETTINGS_KEY, clean)
    return clean


async def should_reject(organization_id: int, caller: str | None) -> bool:
    """Count this inbound call; True when it must be turned away."""
    if not caller:
        return False

    try:
        settings = await get_settings(organization_id)
        if not settings["enabled"]:
            return False

        if await _blocked_entry(organization_id, caller) is not None:
            await _log(organization_id, caller, "rejected", "caller is blocked")
            return True

        count = await _count_call(organization_id, caller, settings["window_sec"])
        if count > settings["max_calls"]:
            await block(
                organization_id,
                caller,
                settings["block_sec"],
                f"Rate limit exceeded: {count} calls in {settings['window_sec']}s",
            )
            return True
    except Exception as exc:  # noqa: BLE001 — fail open, see module docstring
        logger.exception(f"Inbound caller protection unavailable, allowing call: {exc}")
        return False

    return False


async def block(
    organization_id: int, caller: str, seconds: int, reason: str
) -> dict[str, Any]:
    now = int(time.time())
    entry = {
        "caller": caller,
        "reason": reason,
        "blocked_at": now,
        "until": now + seconds,
    }
    redis = await _get_redis()
    await redis.set(
        _BLOCK_KEY.format(org_id=organization_id, caller=caller),
        json.dumps(entry),
        ex=seconds,
    )
    await _log(organization_id, caller, "blocked", reason)
    logger.warning(
        f"Org {organization_id}: blocked caller {caller} for {seconds}s — {reason}"
    )
    return entry


async def unblock(organization_id: int, caller: str) -> bool:
    redis = await _get_redis()
    removed = await redis.delete(
        _BLOCK_KEY.format(org_id=organization_id, caller=caller)
    )
    if removed:
        await _log(organization_id, caller, "unblocked", "")
    return bool(removed)


async def list_blocked(organization_id: int) -> list[dict[str, Any]]:
    redis = await _get_redis()
    pattern = _BLOCK_KEY.format(org_id=organization_id, caller="*")
    entries = []
    async for key in redis.scan_iter(match=pattern):
        raw = await redis.get(key)
        if raw:
            entries.append(json.loads(raw))
    return sorted(entries, key=lambda e: e["blocked_at"], reverse=True)


async def recent_events(organization_id: int, limit: int = 50) -> list[dict[str, Any]]:
    redis = await _get_redis()
    raw = await redis.lrange(
        _LOG_KEY.format(org_id=organization_id), 0, max(0, limit - 1)
    )
    return [json.loads(item) for item in raw]


async def _blocked_entry(organization_id: int, caller: str) -> dict[str, Any] | None:
    redis = await _get_redis()
    raw = await redis.get(_BLOCK_KEY.format(org_id=organization_id, caller=caller))
    return json.loads(raw) if raw else None


async def _count_call(organization_id: int, caller: str, window_sec: int) -> int:
    """Sliding window: record this call, return how many fall inside the window."""
    redis = await _get_redis()
    key = _RATE_KEY.format(org_id=organization_id, caller=caller)
    now = time.time()
    pipe = redis.pipeline()
    pipe.zremrangebyscore(key, 0, now - window_sec)
    pipe.zadd(key, {f"{now:.6f}": now})
    pipe.zcard(key)
    pipe.expire(key, window_sec + 10)
    results = await pipe.execute()
    return int(results[2])


async def _log(organization_id: int, caller: str, event: str, detail: str) -> None:
    redis = await _get_redis()
    key = _LOG_KEY.format(org_id=organization_id)
    item = {"at": int(time.time()), "caller": caller, "event": event, "detail": detail}
    await redis.lpush(key, json.dumps(item))
    await redis.ltrim(key, 0, _LOG_SIZE - 1)
