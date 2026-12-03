"""A transfer resolver may decline a transfer and say what the caller is told.

The system behind a dynamic transfer often knows more than "no destination":
nobody is on the desk until tomorrow morning, and a callback has been booked.
It answers ``{"status": "declined", "message": ...}`` and the agent is handed
those words instead of the generic "couldn't find a valid destination".
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from api.enums import ToolCategory, WorkflowRunMode
from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager
from api.services.workflow.tools.transfer_resolver import (
    TransferResolutionError,
    resolve_transfer_config,
)
from api.tests.test_transfer_message_playback import RecordingEngine

DECLINED = "Our team is not in right now. Someone will call you back tomorrow morning."

CONFIG = {
    "destination_source": "dynamic",
    "destination": "",
    "timeout": 30,
    "resolver": {
        "type": "http",
        "url": "https://crm.example.com/resolve-transfer",
        "timeout_ms": 3000,
    },
}


def _tool():
    return SimpleNamespace(
        tool_uuid="transfer-tool-uuid",
        name="Transfer Call",
        description="Transfer the caller",
        category=ToolCategory.TRANSFER_CALL.value,
        definition={
            "schema_version": 1,
            "type": "transfer_call",
            "messages": [],
            "config": CONFIG,
        },
    )


async def _resolve(answer: dict):
    response = Mock()
    response.status_code = 200
    response.json.return_value = answer
    with (
        patch(
            "api.services.workflow.tools.transfer_resolver.validate_user_configured_service_url"
        ),
        patch(
            "api.services.workflow.tools.transfer_resolver.httpx.AsyncClient"
        ) as client_class,
    ):
        client = AsyncMock()
        client.request.return_value = response
        client_class.return_value.__aenter__.return_value = client
        return await resolve_transfer_config(
            tool=_tool(),
            config=CONFIG,
            arguments={},
            call_context_vars={},
            gathered_context_vars={},
            organization_id=1,
            workflow_run_id=1,
        )


@pytest.mark.asyncio
async def test_a_declined_transfer_carries_the_resolvers_words():
    with pytest.raises(TransferResolutionError) as exc_info:
        await _resolve({"status": "declined", "message": f"  {DECLINED}  "})

    assert exc_info.value.reason == "declined"
    assert exc_info.value.caller_message == DECLINED


@pytest.mark.asyncio
async def test_a_declined_transfer_must_say_why():
    with pytest.raises(TransferResolutionError) as exc_info:
        await _resolve({"status": "declined", "message": "  "})

    assert exc_info.value.reason == "invalid_resolver_response"
    assert exc_info.value.caller_message is None


@pytest.mark.asyncio
async def test_other_failures_keep_no_caller_words():
    with pytest.raises(TransferResolutionError) as exc_info:
        await _resolve({"transfer_context": {}})

    assert exc_info.value.reason == "no_destination"
    assert exc_info.value.caller_message is None


async def _run_handler(error: TransferResolutionError) -> dict:
    engine = RecordingEngine()
    handler = CustomToolManager(engine)._create_transfer_call_handler(
        _tool(), "transfer_call"
    )
    result_callback = AsyncMock()
    params = SimpleNamespace(arguments={}, result_callback=result_callback)
    workflow_run = SimpleNamespace(
        mode=WorkflowRunMode.PLIVO.value, initial_context={}, gathered_context={}
    )

    with (
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
            AsyncMock(return_value=workflow_run),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
            AsyncMock(side_effect=error),
        ),
    ):
        await handler(params)

    result_callback.assert_awaited_once()
    return result_callback.await_args.args[0]


@pytest.mark.asyncio
async def test_the_agent_is_handed_the_declined_words():
    result = await _run_handler(
        TransferResolutionError(
            "declined",
            "Transfer resolver declined the transfer",
            caller_message=DECLINED,
        )
    )

    assert result == {
        "status": "transfer_failed",
        "reason": "declined",
        "message": DECLINED,
    }


@pytest.mark.asyncio
async def test_a_technical_failure_keeps_the_generic_line():
    result = await _run_handler(
        TransferResolutionError("resolver_timeout", "Transfer resolver timed out")
    )

    assert result["reason"] == "resolver_timeout"
    assert (
        result["message"]
        == "I'm sorry, but I couldn't find a valid destination for this transfer."
    )
