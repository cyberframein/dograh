"""Organization call limits, managed with an organization API key.

Lets the system that bills an organization pause its inbound calls (out of
minutes, plan lapsed) and set how many calls it may run at once. Everything is
scoped to the API key's organization.
"""

from typing import Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from api.db import db_client
from api.services.telephony import org_call_limits

router = APIRouter(prefix="/call-limits", tags=["call-limits"])


class CallLimits(BaseModel):
    inbound_paused: bool
    concurrent_call_limit: int


class CallLimitsUpdate(BaseModel):
    inbound_paused: Optional[bool] = None
    concurrent_call_limit: Optional[int] = Field(
        None, ge=1, le=1000, description="Calls the organization may run at once"
    )


async def _organization_id(x_api_key: str) -> int:
    api_key = await db_client.validate_api_key(x_api_key)
    if not api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return api_key.organization_id


@router.get("", response_model=CallLimits)
async def get_limits(x_api_key: str = Header(..., alias="X-API-Key")):
    org_id = await _organization_id(x_api_key)
    return await org_call_limits.get_limits(org_id)


@router.put("", response_model=CallLimits)
async def save_limits(
    changes: CallLimitsUpdate, x_api_key: str = Header(..., alias="X-API-Key")
):
    org_id = await _organization_id(x_api_key)
    return await org_call_limits.save_limits(org_id, changes.model_dump())
