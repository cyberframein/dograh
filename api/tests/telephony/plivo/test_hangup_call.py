"""PlivoProvider.hangup_call — ending a run's call from outside its pipeline."""

from unittest.mock import patch

import aiohttp
import pytest

from api.services.telephony.providers.plivo.provider import PlivoProvider

BASE = "https://api.plivo.com/v1/Account/MAAUTHID"


class _Response:
    def __init__(self, status: int, body: str = ""):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def text(self):
        return self._body


class _Session:
    """Answers DELETEs with the given statuses, in order."""

    def __init__(self, *statuses: int):
        self.statuses = list(statuses)
        self.deleted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def delete(self, endpoint, *, auth):
        self.deleted.append(endpoint)
        return _Response(self.statuses.pop(0), body="nope")


def _provider(**overrides) -> PlivoProvider:
    config = {
        "auth_id": "MAAUTHID",
        "auth_token": "secret",
        "from_numbers": ["+911234"],
    }
    return PlivoProvider({**config, **overrides})


async def _hangup(session: _Session, provider: PlivoProvider | None = None) -> bool:
    with patch(
        "api.services.telephony.providers.plivo.provider.aiohttp.ClientSession",
        return_value=session,
    ):
        return await (provider or _provider()).hangup_call("uuid-1")


@pytest.mark.asyncio
async def test_a_live_call_is_hung_up():
    session = _Session(204)

    assert await _hangup(session) is True
    assert session.deleted == [f"{BASE}/Call/uuid-1/"]


@pytest.mark.asyncio
async def test_a_call_still_ringing_is_cancelled_as_a_request():
    session = _Session(404, 204)

    assert await _hangup(session) is True
    assert session.deleted == [f"{BASE}/Call/uuid-1/", f"{BASE}/Request/uuid-1/"]


@pytest.mark.asyncio
async def test_a_call_already_over_counts_as_ended():
    assert await _hangup(_Session(404, 404)) is True


@pytest.mark.asyncio
async def test_a_provider_error_is_reported_and_not_retried_as_a_request():
    session = _Session(500)

    assert await _hangup(session) is False
    assert session.deleted == [f"{BASE}/Call/uuid-1/"]


@pytest.mark.asyncio
async def test_hanging_up_needs_only_the_account_not_a_caller_id():
    assert await _hangup(_Session(204), _provider(from_numbers=[])) is True


@pytest.mark.asyncio
async def test_missing_credentials_send_nothing():
    session = _Session()

    assert await _hangup(session, _provider(auth_token="")) is False
    assert session.deleted == []


@pytest.mark.asyncio
async def test_a_network_failure_is_reported_as_not_ended():
    class _Broken(_Session):
        def delete(self, endpoint, *, auth):
            raise aiohttp.ClientError("down")

    assert await _hangup(_Broken()) is False
