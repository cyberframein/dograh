"""Per-caller inbound spam protection, managed with an organization API key.

Lets the system that owns an organization's agents (e.g. a CRM) switch the
protection on, tune it, show who is blocked, block a caller by hand — or on its
AI agent's report of an abusive call — and unblock one. Everything is scoped to
the API key's organization.
"""

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from api.db import db_client
from api.services.telephony import inbound_caller_protection

router = APIRouter(prefix="/caller-protection", tags=["caller-protection"])

YEAR = 365 * 24 * 3600


class CallerProtectionSettings(BaseModel):
    enabled: bool = False
    max_calls: int = Field(5, ge=1, le=1000, description="Calls allowed per window")
    window_sec: int = Field(
        300, ge=10, le=24 * 3600, description="Window length, seconds"
    )
    block_sec: int = Field(
        3600, ge=60, le=YEAR, description="How long a caller over the limit is blocked"
    )


class BlockCallerRequest(BaseModel):
    caller: str = Field(
        ..., min_length=3, description="The caller's number as the carrier sends it"
    )
    reason: str = Field("Blocked by request", max_length=500)
    duration_sec: int = Field(3600, ge=60, le=YEAR)


class BlockedCaller(BaseModel):
    caller: str
    reason: str
    blocked_at: int
    until: int


class UnblockResponse(BaseModel):
    caller: str
    unblocked: bool


async def _organization_id(x_api_key: str) -> int:
    api_key = await db_client.validate_api_key(x_api_key)
    if not api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return api_key.organization_id


@router.get("/settings", response_model=CallerProtectionSettings)
async def get_settings(x_api_key: str = Header(..., alias="X-API-Key")):
    org_id = await _organization_id(x_api_key)
    return await inbound_caller_protection.get_settings(org_id)


@router.put("/settings", response_model=CallerProtectionSettings)
async def save_settings(
    settings: CallerProtectionSettings, x_api_key: str = Header(..., alias="X-API-Key")
):
    org_id = await _organization_id(x_api_key)
    return await inbound_caller_protection.save_settings(org_id, settings.model_dump())


@router.get("/blocked", response_model=list[BlockedCaller])
async def list_blocked(x_api_key: str = Header(..., alias="X-API-Key")):
    org_id = await _organization_id(x_api_key)
    return await inbound_caller_protection.list_blocked(org_id)


@router.post("/blocked", response_model=BlockedCaller)
async def block_caller(
    request: BlockCallerRequest, x_api_key: str = Header(..., alias="X-API-Key")
):
    org_id = await _organization_id(x_api_key)
    return await inbound_caller_protection.block(
        org_id, request.caller, request.duration_sec, request.reason
    )


@router.delete("/blocked/{caller}", response_model=UnblockResponse)
async def unblock_caller(caller: str, x_api_key: str = Header(..., alias="X-API-Key")):
    org_id = await _organization_id(x_api_key)
    return UnblockResponse(
        caller=caller, unblocked=await inbound_caller_protection.unblock(org_id, caller)
    )


@router.get("/events")
async def recent_events(
    limit: int = 50, x_api_key: str = Header(..., alias="X-API-Key")
):
    org_id = await _organization_id(x_api_key)
    return await inbound_caller_protection.recent_events(
        org_id, max(1, min(limit, 500))
    )
