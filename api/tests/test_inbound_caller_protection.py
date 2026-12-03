"""Per-caller inbound spam protection: the counter, blocks, settings and API.

Counting and blocking run against the test Redis (REDIS_URL in .env.test);
each test uses its own organization ids, so nothing collides.
"""

import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.db.models import OrganizationModel
from api.routes.caller_protection import router
from api.routes.telephony import handle_inbound_run
from api.services.telephony import inbound_caller_protection as protection

CALLER = "+919815945670"
ON = {"enabled": True, "max_calls": 5, "window_sec": 300, "block_sec": 3600}


@pytest.fixture
def org_id():
    return random.randint(10_000_000, 99_999_999)


@pytest.fixture
async def redis(org_id):
    client = await protection._get_redis()
    yield client
    async for key in client.scan_iter(match=f"inbound_protection:*:{org_id}*"):
        await client.delete(key)


def _settings(**overrides):
    return patch.object(
        protection, "get_settings", AsyncMock(return_value={**ON, **overrides})
    )


async def test_off_by_default_nothing_is_counted(org_id, redis):
    with patch.object(
        protection.db_client, "get_configuration_value", AsyncMock(return_value={})
    ):
        results = [await protection.should_reject(org_id, CALLER) for _ in range(10)]

    assert results == [False] * 10
    assert (
        await redis.exists(protection._RATE_KEY.format(org_id=org_id, caller=CALLER))
        == 0
    )


async def test_calls_up_to_the_limit_pass_and_the_next_one_blocks_the_caller(
    org_id, redis
):
    with _settings():
        results = [await protection.should_reject(org_id, CALLER) for _ in range(7)]

    assert results == [False] * 5 + [True, True]
    [entry] = await protection.list_blocked(org_id)
    assert entry["caller"] == CALLER
    assert entry["reason"] == "Rate limit exceeded: 6 calls in 300s"
    ttl = await redis.ttl(protection._BLOCK_KEY.format(org_id=org_id, caller=CALLER))
    assert 3590 < ttl <= 3600


async def test_old_calls_slide_out_of_the_window(org_id, redis):
    key = protection._RATE_KEY.format(org_id=org_id, caller=CALLER)
    long_ago = time.time() - 1000
    await redis.zadd(key, {f"old-{i}": long_ago for i in range(10)})

    with _settings(max_calls=1):
        assert await protection.should_reject(org_id, CALLER) is False


async def test_each_organization_counts_and_blocks_its_own_callers(org_id, redis):
    other = org_id + 1
    await protection.block(org_id, CALLER, 60, "by hand")

    with _settings():
        assert await protection.should_reject(org_id, CALLER) is True
        assert await protection.should_reject(other, CALLER) is False
    await protection.unblock(other, CALLER)
    async for key in redis.scan_iter(match=f"inbound_protection:*:{other}*"):
        await redis.delete(key)


async def test_a_manual_or_ai_reported_block_and_unblock(org_id, redis):
    entry = await protection.block(org_id, CALLER, 600, "AI detected: abusive language")

    assert entry["until"] - entry["blocked_at"] == 600
    with _settings():
        assert await protection.should_reject(org_id, CALLER) is True
    assert await protection.unblock(org_id, CALLER) is True
    assert await protection.unblock(org_id, CALLER) is False
    with _settings():
        assert await protection.should_reject(org_id, CALLER) is False

    events = [e["event"] for e in await protection.recent_events(org_id)]
    assert events[:3] == ["unblocked", "rejected", "blocked"]


async def test_switching_it_off_lets_even_a_blocked_caller_through(org_id, redis):
    await protection.block(org_id, CALLER, 600, "by hand")

    with _settings(enabled=False):
        assert await protection.should_reject(org_id, CALLER) is False


async def test_a_call_without_a_caller_number_is_never_rejected(org_id):
    with _settings():
        assert await protection.should_reject(org_id, None) is False
        assert await protection.should_reject(org_id, "") is False


async def test_it_fails_open_when_redis_is_down(org_id):
    with (
        _settings(),
        patch.object(
            protection, "_get_redis", AsyncMock(side_effect=ConnectionError("down"))
        ),
    ):
        assert await protection.should_reject(org_id, CALLER) is False


async def test_settings_are_stored_durably_per_organization(db_session, async_session):
    organization = OrganizationModel(provider_id=f"protection-{random.random()}")
    async_session.add(organization)
    await async_session.flush()

    assert await protection.get_settings(organization.id) == protection.DEFAULT_SETTINGS

    saved = await protection.save_settings(
        organization.id, {"enabled": True, "max_calls": 3}
    )
    assert saved == {**protection.DEFAULT_SETTINGS, "enabled": True, "max_calls": 3}
    assert await protection.get_settings(organization.id) == saved


# ------------------------------------------------------------------- API


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _key(valid=True):
    return patch(
        "api.routes.caller_protection.db_client.validate_api_key",
        AsyncMock(return_value=SimpleNamespace(organization_id=11) if valid else None),
    )


def test_api_reads_and_saves_settings_for_the_keys_organization(client):
    service = "api.routes.caller_protection.inbound_caller_protection"
    with (
        _key(),
        patch(f"{service}.get_settings", AsyncMock(return_value=ON)) as get,
        patch(f"{service}.save_settings", AsyncMock(return_value=ON)) as save,
    ):
        assert (
            client.get("/caller-protection/settings", headers={"X-API-Key": "k"}).json()
            == ON
        )
        response = client.put(
            "/caller-protection/settings", headers={"X-API-Key": "k"}, json=ON
        )

    assert response.status_code == 200
    get.assert_awaited_once_with(11)
    save.assert_awaited_once_with(11, ON)


def test_api_rejects_out_of_range_settings_instead_of_guessing(client):
    with _key():
        response = client.put(
            "/caller-protection/settings",
            headers={"X-API-Key": "k"},
            json={**ON, "max_calls": 0},
        )

    assert response.status_code == 422


def test_api_blocks_lists_and_unblocks(client):
    service = "api.routes.caller_protection.inbound_caller_protection"
    entry = {
        "caller": CALLER,
        "reason": "AI detected: abuse",
        "blocked_at": 1,
        "until": 3601,
    }
    with (
        _key(),
        patch(f"{service}.block", AsyncMock(return_value=entry)) as block,
        patch(f"{service}.list_blocked", AsyncMock(return_value=[entry])),
        patch(f"{service}.unblock", AsyncMock(return_value=True)) as unblock,
    ):
        created = client.post(
            "/caller-protection/blocked",
            headers={"X-API-Key": "k"},
            json={"caller": CALLER, "reason": "AI detected: abuse"},
        )
        listed = client.get("/caller-protection/blocked", headers={"X-API-Key": "k"})
        removed = client.delete(
            f"/caller-protection/blocked/{CALLER}", headers={"X-API-Key": "k"}
        )

    assert created.json() == entry
    block.assert_awaited_once_with(11, CALLER, 3600, "AI detected: abuse")
    assert listed.json() == [entry]
    assert removed.json() == {"caller": CALLER, "unblocked": True}
    unblock.assert_awaited_once_with(11, CALLER)


async def _inbound_call(*, reject: bool, signature_ok: bool = True):
    """Drive /inbound/run with everything external mocked; return what happened."""
    request = SimpleNamespace(headers={}, url="https://api.example.com/inbound/run")
    provider_class = SimpleNamespace(
        PROVIDER_NAME="plivo",
        generate_validation_error_response=Mock(return_value="validation-error"),
    )
    normalized = SimpleNamespace(
        provider="plivo",
        direction="inbound",
        to_number="+918031000000",
        from_number=CALLER,
        to_country="IN",
        from_country="IN",
        account_id="MA1",
        call_id="c-1",
        raw_data={},
    )
    config = SimpleNamespace(
        id=55, organization_id=11, name="Plivo", credentials={"auth_id": "MA1"}
    )
    phone_row = SimpleNamespace(id=77, address="+918031000000", inbound_workflow_id=33)
    provider_instance = SimpleNamespace(
        verify_inbound_signature=AsyncMock(return_value=signature_ok)
    )
    should_reject = AsyncMock(return_value=reject)

    with (
        patch(
            "api.routes.telephony.parse_webhook_request",
            new=AsyncMock(return_value=({}, "raw")),
        ),
        patch(
            "api.routes.telephony._detect_provider",
            new=AsyncMock(return_value=provider_class),
        ),
        patch("api.routes.telephony.normalize_webhook_data", return_value=normalized),
        patch("api.routes.telephony.db_client") as db,
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider_instance),
        ),
        patch("api.routes.telephony.call_concurrency") as concurrency,
        patch("api.routes.telephony.generic_hangup_response", return_value="hangup"),
        patch(
            "api.routes.telephony.inbound_caller_protection.should_reject",
            should_reject,
        ),
    ):
        db.find_inbound_route_by_account = AsyncMock(return_value=(config, phone_row))
        db.get_workflow = AsyncMock(return_value=SimpleNamespace(id=33, user_id=99))
        concurrency.acquire_org_slot = AsyncMock(side_effect=RuntimeError("stop here"))
        try:
            response = await handle_inbound_run(request)
        except RuntimeError:
            response = "went on to take a concurrency slot"

    return response, should_reject, concurrency


async def test_inbound_a_rejected_caller_is_hung_up_before_any_slot_or_run():
    response, should_reject, concurrency = await _inbound_call(reject=True)

    assert response == "hangup"
    should_reject.assert_awaited_once_with(11, CALLER)
    concurrency.acquire_org_slot.assert_not_awaited()


async def test_inbound_an_allowed_caller_goes_on_as_before():
    response, should_reject, concurrency = await _inbound_call(reject=False)

    should_reject.assert_awaited_once()
    concurrency.acquire_org_slot.assert_awaited_once()


async def test_inbound_calls_with_a_bad_signature_are_never_counted():
    response, should_reject, _ = await _inbound_call(reject=True, signature_ok=False)

    assert response == "validation-error"
    should_reject.assert_not_awaited()


def test_api_refuses_a_bad_key(client):
    with _key(valid=False):
        assert (
            client.get(
                "/caller-protection/blocked", headers={"X-API-Key": "bad"}
            ).status_code
            == 401
        )
