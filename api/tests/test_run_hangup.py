"""Ending a run's phone call: the service and POST /public/agent/runs/{id}/hangup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.public_agent import router
from api.services.telephony.base import TelephonyProvider
from api.services.telephony.run_hangup import (
    HangupFailedError,
    HangupOutcome,
    HangupUnsupportedError,
    NoCallToEndError,
    RunNotFoundError,
    hangup_workflow_run,
)

SERVICE = "api.services.telephony.run_hangup"


def _run(*, completed: bool = False, call_id: str | None = "uuid-1"):
    return SimpleNamespace(
        id=5,
        is_completed=completed,
        gathered_context={"call_id": call_id} if call_id else {},
    )


def _provider(result=True):
    hangup = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    return SimpleNamespace(PROVIDER_NAME="plivo", hangup_call=hangup)


async def _hangup(run, provider=None):
    db = SimpleNamespace(
        get_workflow_run=AsyncMock(return_value=run),
        update_workflow_run=AsyncMock(),
    )
    resolver = AsyncMock(return_value=provider or _provider())
    with (
        patch(f"{SERVICE}.db_client", db),
        patch(f"{SERVICE}.get_telephony_provider_for_run", resolver),
    ):
        try:
            return await hangup_workflow_run(5, organization_id=11), db, resolver
        except Exception as exc:  # noqa: BLE001 — returned for assertions
            return exc, db, resolver


# ---------------------------------------------------------------- service


@pytest.mark.asyncio
async def test_a_live_call_is_ended_through_the_runs_own_provider():
    provider = _provider()
    outcome, db, resolver = await _hangup(_run(), provider)

    assert outcome is HangupOutcome.ENDED
    db.get_workflow_run.assert_awaited_once_with(5, organization_id=11)
    resolver.assert_awaited_once()
    assert resolver.await_args.args[1] == 11
    provider.hangup_call.assert_awaited_once_with("uuid-1")
    db.update_workflow_run.assert_awaited_once_with(
        run_id=5, gathered_context={"hangup_requested_via": "api"}
    )


@pytest.mark.asyncio
async def test_another_organizations_run_is_not_found():
    outcome, _db, resolver = await _hangup(None)

    assert isinstance(outcome, RunNotFoundError)
    resolver.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_finished_call_reports_already_ended_without_calling_the_provider():
    provider = _provider()
    outcome, _db, _resolver = await _hangup(_run(completed=True), provider)

    assert outcome is HangupOutcome.ALREADY_ENDED
    provider.hangup_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_without_a_phone_call_has_nothing_to_end():
    outcome, _db, _resolver = await _hangup(_run(call_id=None))

    assert isinstance(outcome, NoCallToEndError)


@pytest.mark.asyncio
async def test_a_provider_that_cannot_hang_up_by_id_is_reported_as_unsupported():
    outcome, _db, _resolver = await _hangup(
        _run(), _provider(NotImplementedError("twilio cannot"))
    )

    assert isinstance(outcome, HangupUnsupportedError)


@pytest.mark.asyncio
async def test_a_provider_refusal_is_a_failure_and_nothing_is_recorded():
    outcome, db, _resolver = await _hangup(_run(), _provider(False))

    assert isinstance(outcome, HangupFailedError)
    db.update_workflow_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_providers_cannot_hang_up_by_id_unless_they_say_so():
    with pytest.raises(NotImplementedError, match="twilio"):
        await TelephonyProvider.hangup_call(
            SimpleNamespace(PROVIDER_NAME="twilio"), "x"
        )


# ------------------------------------------------------------------ route


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _post(client, *, key="dgr_ok", outcome=HangupOutcome.ENDED):
    validate = AsyncMock(
        return_value=SimpleNamespace(id=1, organization_id=11, created_by=2)
        if key == "dgr_ok"
        else None
    )
    service = (
        AsyncMock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else AsyncMock(return_value=outcome)
    )
    with (
        patch("api.routes.public_agent.db_client.validate_api_key", validate),
        patch("api.routes.public_agent.hangup_workflow_run", service),
    ):
        headers = {"X-API-Key": key} if key else {}
        return client.post("/public/agent/runs/5/hangup", headers=headers), service


def test_route_ends_the_call_for_the_keys_organization(client):
    response, service = _post(client)

    assert response.status_code == 200
    assert response.json() == {"workflow_run_id": 5, "status": "ended"}
    service.assert_awaited_once_with(5, 11)


def test_route_reports_an_already_finished_call(client):
    response, _ = _post(client, outcome=HangupOutcome.ALREADY_ENDED)

    assert response.status_code == 200
    assert response.json()["status"] == "already_ended"


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RunNotFoundError(5), 404),
        (NoCallToEndError("no call"), 409),
        (HangupUnsupportedError("twilio cannot"), 501),
        (HangupFailedError("refused"), 502),
    ],
)
def test_route_maps_each_failure_to_a_clear_status(client, error, status):
    response, _ = _post(client, outcome=error)

    assert response.status_code == status


def test_route_rejects_a_bad_key(client):
    response, service = _post(client, key="dgr_bad")

    assert response.status_code == 401
    service.assert_not_awaited()


def test_route_requires_a_key(client):
    response, _ = _post(client, key=None)

    assert response.status_code == 422
