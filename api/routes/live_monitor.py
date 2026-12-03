"""Supervisor listen-in: hear a call while it is happening.

1. The system that owns the agent (e.g. a CRM) asks for a one-shot ticket with
   its API key: ``POST /public/agent/runs/{run_id}/monitor``.
2. It hands the returned ``ws_url`` to the supervisor's browser, which opens
   ``/telephony/monitor/{token}`` — the organization's API key never reaches
   the page, and the token works once, for that one call.

See ``api.services.telephony.live_monitor`` for why the audio comes over Redis
rather than from the telephony provider.

Socket wire format: a JSON hello ({"type":"hello","sample_rate":…,
"num_channels":…}), then raw PCM16 binary frames (a {"type":"format",…} message
first if the rate was not known at hello), then {"type":"ended"} when the call
stops producing audio.
"""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, Header, HTTPException, WebSocket
from loguru import logger
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect, WebSocketState

from api.db import db_client
from api.services.telephony import live_monitor
from api.utils.common import get_backend_endpoints

router = APIRouter(tags=["live-monitor"])

# If a call sends no audio for this long the listener is released, so a socket
# never hangs open on a call that has already finished. (Audio arrives in
# 5-second chunks, so this leaves room for several missed ones.)
IDLE_TIMEOUT_SECONDS = 45


class MonitorSessionResponse(BaseModel):
    workflow_run_id: int
    token: str
    ws_url: str
    expires_in: int


@router.post(
    "/public/agent/runs/{run_id}/monitor", response_model=MonitorSessionResponse
)
async def create_monitor_session(
    run_id: int, x_api_key: str = Header(..., alias="X-API-Key")
):
    """Mint a short-lived, single-use ticket to listen to one call in progress."""
    api_key = await db_client.validate_api_key(x_api_key)
    if not api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")

    run = await db_client.get_workflow_run(
        run_id, organization_id=api_key.organization_id
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if run.is_completed:
        raise HTTPException(
            status_code=409, detail="That call has ended — play the recording instead."
        )

    token, ttl = await live_monitor.mint_token(api_key.organization_id, run.id)
    _, wss_endpoint = await get_backend_endpoints()

    return MonitorSessionResponse(
        workflow_run_id=run.id,
        token=token,
        ws_url=f"{wss_endpoint}/api/v1/telephony/monitor/{token}",
        expires_in=ttl,
    )


async def _keep_listening(run_id: str) -> None:
    """Hold the listener marker open for as long as the browser is attached."""
    try:
        while True:
            await live_monitor.mark_listening(run_id)
            await asyncio.sleep(live_monitor.LISTENER_REFRESH_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"live monitor heartbeat stopped for {run_id}: {e}")


async def _watch_for_hangup(websocket: WebSocket) -> None:
    """Finish as soon as the browser closes the socket.

    Without this the server would sit blocked waiting for the next audio chunk
    and only notice the listener had gone when it next tried to send — leaving
    a call publishing audio to nobody.
    """
    with contextlib.suppress(Exception):
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return


async def _pump_audio(
    websocket: WebSocket, stream, run_id: str, format_known: bool
) -> None:
    """Forward call audio to the browser until the call goes quiet.

    ``format_known`` says whether the hello already carried the sample rate. It
    is passed in rather than re-read: a listener who connects while the call is
    still ringing gets a hello with no rate, and by the time audio starts this
    function would happily see the format in Redis and never tell the browser.
    """
    chunks = stream.chunks()
    sent_format = format_known
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(
                    chunks.__anext__(), timeout=IDLE_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                logger.info(f"live monitor idle timeout for run {run_id}")
                break
            except StopAsyncIteration:
                break

            # The first chunk tells us the format when the listener arrived
            # before the call had published any audio.
            if not sent_format:
                fmt = await live_monitor.get_audio_format(run_id) or {}
                if fmt.get("sample_rate"):
                    await websocket.send_json({"type": "format", **fmt})
                    sent_format = True

            await websocket.send_bytes(chunk)

        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.send_json({"type": "ended", "run_id": run_id})
    finally:
        with contextlib.suppress(Exception):
            await chunks.aclose()


@router.websocket("/telephony/monitor/{token}")
async def monitor_call(websocket: WebSocket, token: str):
    session = await live_monitor.resolve_token(token)
    if not session:
        # 4401: the token was wrong, already used, or expired.
        await websocket.close(code=4401, reason="Invalid or expired monitor token")
        return

    run_id = str(session["run_id"])
    await websocket.accept()

    # Order matters: subscribe first, and only then announce the listener. The
    # pipeline starts publishing the moment it sees somebody is there, and
    # anything sent before the subscription completes is lost.
    stream = await live_monitor.AudioStream(run_id).open()
    await live_monitor.mark_listening(run_id)

    fmt = await live_monitor.get_audio_format(run_id) or {}
    await websocket.send_json(
        {
            "type": "hello",
            "run_id": run_id,
            "sample_rate": fmt.get("sample_rate"),
            "num_channels": fmt.get("num_channels", 1),
        }
    )

    tasks = [
        asyncio.create_task(_keep_listening(run_id)),
        asyncio.create_task(
            _pump_audio(websocket, stream, run_id, bool(fmt.get("sample_rate")))
        ),
        asyncio.create_task(_watch_for_hangup(websocket)),
    ]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                logger.warning(f"live monitor stream failed for run {run_id}: {exc}")
    except Exception as e:
        logger.warning(f"live monitor failed for run {run_id}: {e}")
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await stream.close()
        await live_monitor.stop_listening(run_id)
        if websocket.client_state == WebSocketState.CONNECTED:
            with contextlib.suppress(Exception):
                await websocket.close()
        logger.info(f"live monitor listener left run {run_id}")
