"""Organization call limits: the inbound pause, the concurrent limit, and the API.

The pause and the limit are set by the system that bills an organization (a
CRM holding its prepaid minutes); a paused organization's inbound calls are
refused with stock's own quota message before any slot or run is taken.
"""

import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.constants import DEFAULT_ORG_CONCURRENCY_LIMIT
from api.db.models import OrganizationModel
from api.errors.telephony_errors import TelephonyError
from api.routes.call_limits import router
from api.routes.telephony import handle_inbound_run
from api.services.call_concurrency.service import CallConcurrencyService
from api.services.telephony import org_call_limits as limits

CALLER = "+919815945670"


async def _organization(async_session) -> int:
    organization = OrganizationModel(provider_id=f"limits-{random.random()}")
    async_session.add(organization)
    await async_session.flush()
    return organization.id


async def test_nothing_is_set_by_default(db_session, async_session):
    org_id = await _organization(async_session)

    assert await limits.get_limits(org_id) == {
        "inbound_paused": False,
        "concurrent_call_limit": int(DEFAULT_ORG_CONCURRENCY_LIMIT),
    }
    assert await limits.inbound_paused(org_id) is False


async def test_pausing_and_the_limit_are_stored_durably_and_separately(
    db_session, async_session
):
    org_id = await _organization(async_session)
    other = await _organization(async_session)

    await limits.save_limits(org_id, {"inbound_paused": True})
    saved = await limits.save_limits(org_id, {"concurrent_call_limit": 3})

    assert saved == {"inbound_paused": True, "concurrent_call_limit": 3}
    assert await limits.inbound_paused(org_id) is True
    assert await limits.inbound_paused(other) is False, "per organization"
    # Stock's own concurrency enforcement reads the same limit.
    assert await CallConcurrencyService().get_org_concurrent_limit(org_id) == 3

    await limits.save_limits(org_id, {"inbound_paused": False})
    assert await limits.get_limits(org_id) == {
        "inbound_paused": False,
        "concurrent_call_limit": 3,
    }


async def test_the_pause_fails_open_when_the_database_is_down():
    with patch.object(
        limits.db_client,
        "get_configuration_value",
        AsyncMock(side_effect=ConnectionError("db down")),
    ):
        assert await limits.inbound_paused(11) is False


# ------------------------------------------------------------------- API


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _key(valid=True):
    return patch(
        "api.routes.call_limits.db_client.validate_api_key",
        AsyncMock(return_value=SimpleNamespace(organization_id=11) if valid else None),
    )


def test_api_reads_and_saves_only_what_is_sent_for_the_keys_organization(client):
    service = "api.routes.call_limits.org_call_limits"
    state = {"inbound_paused": True, "concurrent_call_limit": 4}
    with (
        _key(),
        patch(f"{service}.get_limits", AsyncMock(return_value=state)) as get,
        patch(f"{service}.save_limits", AsyncMock(return_value=state)) as save,
    ):
        read = client.get("/call-limits", headers={"X-API-Key": "k"})
        saved = client.put(
            "/call-limits", headers={"X-API-Key": "k"}, json={"inbound_paused": True}
        )

    assert read.json() == state
    assert saved.status_code == 200
    get.assert_awaited_once_with(11)
    save.assert_awaited_once_with(
        11, {"inbound_paused": True, "concurrent_call_limit": None}
    )


def test_api_rejects_an_out_of_range_limit(client):
    with _key():
        response = client.put(
            "/call-limits",
            headers={"X-API-Key": "k"},
            json={"concurrent_call_limit": 0},
        )

    assert response.status_code == 422


def test_api_refuses_a_bad_key(client):
    with _key(valid=False):
        assert (
            client.get("/call-limits", headers={"X-API-Key": "bad"}).status_code == 401
        )


# ---------------------------------------------------------- inbound route


async def _inbound_call(*, paused: bool, reject_caller: bool = False):
    """Drive /inbound/run with everything external mocked; return what happened."""
    request = SimpleNamespace(headers={}, url="https://api.example.com/inbound/run")
    provider_class = SimpleNamespace(
        PROVIDER_NAME="plivo",
        generate_validation_error_response=Mock(return_value="refused"),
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
        verify_inbound_signature=AsyncMock(return_value=True)
    )
    is_paused = AsyncMock(return_value=paused)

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
            AsyncMock(return_value=reject_caller),
        ),
        patch("api.routes.telephony.org_call_limits.inbound_paused", is_paused),
    ):
        db.find_inbound_route_by_account = AsyncMock(return_value=(config, phone_row))
        db.get_workflow = AsyncMock(return_value=SimpleNamespace(id=33, user_id=99))
        concurrency.acquire_org_slot = AsyncMock(side_effect=RuntimeError("stop here"))
        try:
            response = await handle_inbound_run(request)
        except RuntimeError:
            response = "went on to take a concurrency slot"

    return response, provider_class, is_paused, concurrency


async def test_inbound_a_paused_organization_is_refused_with_the_quota_message():
    response, provider_class, is_paused, concurrency = await _inbound_call(paused=True)

    assert response == "refused"
    provider_class.generate_validation_error_response.assert_called_once_with(
        TelephonyError.QUOTA_EXCEEDED
    )
    is_paused.assert_awaited_once_with(11)
    concurrency.acquire_org_slot.assert_not_awaited()


async def test_inbound_an_organization_that_is_not_paused_goes_on_as_before():
    _, provider_class, is_paused, concurrency = await _inbound_call(paused=False)

    provider_class.generate_validation_error_response.assert_not_called()
    is_paused.assert_awaited_once_with(11)
    concurrency.acquire_org_slot.assert_awaited_once()


async def test_inbound_a_blocked_caller_is_turned_away_before_the_pause_is_read():
    response, _, is_paused, _ = await _inbound_call(paused=True, reject_caller=True)

    assert response == "hangup"
    is_paused.assert_not_awaited()
