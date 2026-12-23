"""Explicit response fields survive generic content normalization unchanged."""

from types import SimpleNamespace

import pytest

from eval_runner.adapters.openapi import OpenAPIAdapterPlugin
from eval_runner.session_components.state_parity import SessionStateParityVerifier

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Queued for independent review", "", None])
async def test_api_message_and_model_output_remain_distinct(message):
    plugin = OpenAPIAdapterPlugin()
    body = {"status": "success", "message": message, "output": "Separate generated explanation"}
    result = await plugin._build_result(
        response_json=body,
        response_text="",
        status_code=200,
        response_headers={},
        overrides=None,
        operation=None,
        spec=None,
        spec_url=None,
        request_url="http://example.invalid/task",
        request_method="POST",
    )
    assert result["message"] is message
    assert result["content"] == "Separate generated explanation"
    assert result["metadata"]["raw_response"] == body
    manager = SimpleNamespace(
        _extract_agent_summary=lambda history: "fallback must not replace an explicit field"
    )
    verifier = SessionStateParityVerifier(manager)
    actual, _ = await verifier._resolve_target(
        {"target": "message"}, None, [{"role": "agent", "content": result}], {}, None
    )
    assert actual is message


@pytest.mark.asyncio
async def test_absent_message_retains_existing_content_contract():
    plugin = OpenAPIAdapterPlugin()
    result = await plugin._build_result(
        response_json={"output": "Existing API payload"},
        response_text="",
        status_code=200,
        response_headers={},
        overrides=None,
        operation=None,
        spec=None,
        spec_url=None,
        request_url="http://example.invalid/task",
        request_method="POST",
    )
    assert "message" not in result and result["content"] == "Existing API payload"
