"""Organization call limits set by the system that bills the organization.

Stock Dograh meters usage through its hosted billing; a self-hosted deployment
whose organizations are billed elsewhere (e.g. a CRM that holds each customer's
prepaid minutes and plan dates) needs two levers that system can pull:

- **inbound paused** — while on, an inbound call is refused before it starts,
  with the same spoken message and hangup as stock's own "quota exceeded"
  refusal. The billing system turns it on when the customer runs out of
  minutes or the plan lapses, and off again when they pay.
- **concurrent call limit** — how many calls the organization may run at once.
  Stock already enforces ``CONCURRENT_CALL_LIMIT``; this only lets an API key
  set it (stock offers no endpoint for it).

Both live in the organization's configuration store. Nothing is set by
default, so an organization that never uses this behaves exactly like stock.

Reading the pause fails open: if the database cannot be reached, the call goes
through — losing a paying customer's calls would be worse than one free call.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from api.constants import DEFAULT_ORG_CONCURRENCY_LIMIT
from api.db import db_client
from api.enums import OrganizationConfigurationKey

PAUSED_KEY = OrganizationConfigurationKey.INBOUND_CALLS_PAUSED.value
LIMIT_KEY = OrganizationConfigurationKey.CONCURRENT_CALL_LIMIT.value


async def get_limits(organization_id: int) -> dict[str, Any]:
    paused = await db_client.get_configuration_value(organization_id, PAUSED_KEY, {})
    limit = await db_client.get_configuration_value(organization_id, LIMIT_KEY, {})
    return {
        "inbound_paused": bool((paused or {}).get("value", False)),
        "concurrent_call_limit": int(
            (limit or {}).get("value") or DEFAULT_ORG_CONCURRENCY_LIMIT
        ),
    }


async def save_limits(organization_id: int, changes: dict[str, Any]) -> dict[str, Any]:
    """Store only the levers given; the other one is left as it was."""
    if changes.get("inbound_paused") is not None:
        await db_client.upsert_configuration(
            organization_id, PAUSED_KEY, {"value": bool(changes["inbound_paused"])}
        )
    if changes.get("concurrent_call_limit") is not None:
        await db_client.upsert_configuration(
            organization_id,
            LIMIT_KEY,
            {"value": int(changes["concurrent_call_limit"])},
        )
    return await get_limits(organization_id)


async def inbound_paused(organization_id: int) -> bool:
    try:
        paused = await db_client.get_configuration_value(
            organization_id, PAUSED_KEY, {}
        )
    except Exception as e:  # fail open
        logger.warning(
            f"org_call_limits: could not read the inbound pause for org "
            f"{organization_id}, letting the call through: {e}"
        )
        return False
    return bool((paused or {}).get("value", False))
