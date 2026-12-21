"""Copy the platform organization's provider connections into another organization.

A superuser keeps the provider accounts in their own (platform) organization and
hands them to tenant organizations. Credentials move inside the server only; the
response carries connection ids, never secrets.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.db import db_client
from api.db.models import UserModel
from api.services.auth.depends import get_superuser

router = APIRouter(prefix="/superuser", tags=["superuser"])

COPY_PREFIX = "LeadX model "


class CopyConnectionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_organization_id: int
    connection_uuids: list[UUID] = Field(min_length=1, max_length=16)


class CopyConnectionsResponse(BaseModel):
    connections: dict[str, str]  # source uuid -> uuid in the target organization


@router.post("/copy-connections", response_model=CopyConnectionsResponse)
async def copy_connections(
    request: CopyConnectionsRequest, user: UserModel = Depends(get_superuser)
) -> CopyConnectionsResponse:
    source_org = user.selected_organization_id
    target_org = request.target_organization_id
    if not source_org:
        raise HTTPException(status_code=400, detail="No organization selected")
    if target_org == source_org:
        raise HTTPException(status_code=400, detail="Choose another organization")
    if await db_client.get_organization_by_id(target_org) is None:
        raise HTTPException(status_code=404, detail="Organization not found")

    # Look up every source first, so a wrong id copies nothing.
    sources = []
    for uuid in dict.fromkeys(str(u) for u in request.connection_uuids):
        row = await db_client.get_provider_connection(source_org, uuid)
        if row is None:
            raise HTTPException(status_code=404, detail="Provider connection not found")
        sources.append(row)

    existing = {
        row.name: row for row in await db_client.list_provider_connections(target_org)
    }
    copied = {}
    for source in sources:
        name = f"{COPY_PREFIX}{source.uuid}"
        row = existing.get(name)
        if row is None:
            row = await db_client.create_provider_connection(
                target_org,
                name=name,
                provider=source.provider,
                credentials=source.credentials,
                connection_settings=source.connection_settings,
            )
        else:
            # An explicit None removes a key the source no longer has.
            removed = dict.fromkeys(set(row.credentials) - set(source.credentials))
            row = await db_client.update_provider_connection(
                target_org,
                row.uuid,
                changes={
                    "credentials": {**removed, **source.credentials},
                    "connection_settings": source.connection_settings,
                },
            )
        copied[source.uuid] = row.uuid
    return CopyConnectionsResponse(connections=copied)
