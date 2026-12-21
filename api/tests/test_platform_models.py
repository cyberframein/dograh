"""Copying platform provider connections into a tenant organization."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from api.routes import platform_models as routes
from api.services.auth.depends import get_superuser
from api.tests.test_model_connection_client import create_connection, create_org


def client_for(source_org, superuser=True):
    app = FastAPI()
    app.include_router(routes.router)

    async def user():
        if not superuser:
            raise HTTPException(status_code=403, detail="Access denied")
        return SimpleNamespace(selected_organization_id=source_org)

    app.dependency_overrides[get_superuser] = user
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def body(target, *uuids):
    return {"target_organization_id": target, "connection_uuids": list(uuids)}


@pytest.mark.asyncio
async def test_copy_is_idempotent_and_follows_key_rotation(db_session, monkeypatch):
    monkeypatch.setattr(routes, "db_client", db_session)
    source, target = await create_org(db_session), await create_org(db_session)
    original = await create_connection(db_session, source, "secret-one")

    async with client_for(source) as http:
        url = "/superuser/copy-connections"
        first = await http.post(url, json=body(target, original.uuid))
        assert first.status_code == 200
        assert "secret-one" not in first.text

        await db_session.update_provider_connection(
            source, original.uuid, changes={"credentials": {"api_key": "secret-two"}}
        )
        second = await http.post(url, json=body(target, original.uuid))
        assert second.json() == first.json()

    [copy] = await db_session.list_provider_connections(target)
    assert copy.uuid == first.json()["connections"][original.uuid]
    assert copy.credentials == {"api_key": "secret-two"}


@pytest.mark.asyncio
async def test_copy_is_refused_without_superuser_or_ownership(db_session, monkeypatch):
    monkeypatch.setattr(routes, "db_client", db_session)
    source, target = await create_org(db_session), await create_org(db_session)
    mine = await create_connection(db_session, source)
    url = "/superuser/copy-connections"

    async with client_for(source, superuser=False) as http:
        assert (await http.post(url, json=body(target, mine.uuid))).status_code == 403
    async with client_for(source) as http:
        # One unknown id copies nothing, not even the valid ones.
        refused = await http.post(url, json=body(target, mine.uuid, str(uuid4())))
        assert refused.status_code == 404
    async with client_for(target) as http:
        # Another organization's connection cannot be pulled.
        refused = await http.post(url, json=body(source, mine.uuid))
        assert refused.status_code == 404

    assert await db_session.list_provider_connections(target) == []
