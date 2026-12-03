"""End a workflow run's phone call from outside its pipeline.

Backs ``POST /public/agent/runs/{run_id}/hangup``: an external system (a CRM's
"Hang up" button) ends a call it started through the public agent API — while it
is still ringing or once it is live.

Ending the call at the carrier closes its media stream, so the pipeline finishes
on its own on whichever worker hosts it; nothing here has to reach that worker.
"""

from enum import Enum

from loguru import logger

from api.db import db_client
from api.services.telephony.factory import get_telephony_provider_for_run


class HangupOutcome(str, Enum):
    ENDED = "ended"
    ALREADY_ENDED = "already_ended"


class RunNotFoundError(Exception):
    """No run with that id in this organization."""


class HangupUnsupportedError(Exception):
    """The run's telephony provider cannot end a call by id."""


class NoCallToEndError(Exception):
    """The run has no phone call (e.g. a web call, or it never dialled)."""


class HangupFailedError(Exception):
    """The telephony provider refused to end the call."""


async def hangup_workflow_run(run_id: int, organization_id: int) -> HangupOutcome:
    # Org-scoped lookup: another organization's run reads as "not found".
    run = await db_client.get_workflow_run(run_id, organization_id=organization_id)
    if run is None:
        raise RunNotFoundError(run_id)

    if run.is_completed:
        return HangupOutcome.ALREADY_ENDED

    call_id = (run.gathered_context or {}).get("call_id")
    if not call_id:
        raise NoCallToEndError("This run has no phone call to end.")

    provider = await get_telephony_provider_for_run(run, organization_id)
    try:
        ended = await provider.hangup_call(call_id)
    except NotImplementedError as exc:
        raise HangupUnsupportedError(str(exc)) from exc

    if not ended:
        raise HangupFailedError("The telephony provider did not end the call.")

    # Say who ended it, for the run's record; the call's own completion (status
    # callback / stream close) still finalises the run as usual.
    await db_client.update_workflow_run(
        run_id=run.id, gathered_context={"hangup_requested_via": "api"}
    )
    logger.info(f"Run {run.id}: call {call_id} ended via the hang-up API")

    return HangupOutcome.ENDED
