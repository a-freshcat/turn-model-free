import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from types import SimpleNamespace

import httpx
import pytest

from account_manager import InvalidRequest, UpstreamFailure
from antigravity_driver import send_native


MODEL = "antigravity/gemini-4-argon-medium"


def dispatch(response, *, stream=False):
    async def run():
        async def credential(*args, **kwargs):
            return {"project_id": "fixture-project", "access_token": "fixture-token"}

        auth = SimpleNamespace(credential=credential, resolve_proxy=lambda proxy: proxy,
                               user_agent="fixture-agent")
        account = SimpleNamespace(models={MODEL: "gemini-4-argon-medium"}, proxy=None,
                                  credential_id="fixture", user_agent=None, device_headers={})

        def respond(request):
            assert request.url.path == ("/v1internal:streamGenerateContent" if stream
                                        else "/v1internal:generateContent")
            payload = json.loads(request.content)
            assert payload["model"] == "gemini-4-argon-medium"
            assert payload["request"]["systemInstruction"] == {"parts": [{"text": "fixture-system"}]}
            assert payload["request"]["contents"] == [
                {"role": "user", "parts": [{"text": "fixture-prompt"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}},
                                             "thoughtSignature": "fixture-signature"}]},
                {"role": "user", "parts": [{"functionResponse": {
                    "name": "lookup", "response": {"result": "fixture-result"}}}]},
            ]
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async with AsyncExitStack() as lifetime:
                return await send_native(auth, client, account, [
                    {"role": "system", "content": "fixture-system"},
                    {"role": "user", "content": "fixture-prompt"},
                    {"role": "assistant", "tool_calls": [
                        {"id": "call-1", "function": {"name": "lookup", "arguments": "{}"},
                         "extra_content": {"google": {"thought_signature": "fixture-signature"}}}]},
                    {"role": "tool", "tool_call_id": "call-1", "content": "fixture-result"},
                ], stream, model=MODEL, options={}, lifetime=lifetime)

    return asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_resource_limit_records_only_safe_diagnostic_fields(caplog, stream):
    trace = "fixture-upstream-request"
    response = httpx.Response(429, headers={"Retry-After": "3", "X-Goog-Request-Id": trace},
        json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "fixture-private-body",
                        "details": [
                            {"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                             "reason": "QUOTA_EXHAUSTED", "metadata": {"project": "fixture-private-project"}},
                            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "75.25s"},
                        ]}})
    with pytest.raises(UpstreamFailure) as error:
        dispatch(response, stream=stream)
    assert error.value.reason == "antigravity_http_429"
    assert error.value.retry_after == 3
    assert "reason=QUOTA_EXHAUSTED" in caplog.text
    assert "retry_after_seconds=3.0" in caplog.text
    assert "retry_delay_seconds=75.25" in caplog.text
    assert "upstream_id_sha256=" + hashlib.sha256(trace.encode()).hexdigest() in caplog.text
    for secret in (trace, "fixture-private", "fixture-prompt", "fixture-token"):
        assert secret not in caplog.text


def test_resource_limit_without_known_details_stays_unknown(caplog):
    with pytest.raises(UpstreamFailure, match="antigravity_http_429"):
        dispatch(httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED", "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "PRIVATE_IDENTIFIER"},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "-1s"},
        ]}}))
    # Values outside the allowlist stay unknown, but the drop itself is now visible:
    # without that flag a policy/region reason is indistinguishable from no reason.
    assert "reason=unknown reason_filtered=true" in caplog.text
    assert "retry_after_seconds=unknown retry_delay_seconds=unknown upstream_id_sha256=unknown" in caplog.text
    assert "PRIVATE_IDENTIFIER" not in caplog.text


def test_resource_limit_with_no_details_reports_nothing_filtered(caplog):
    with pytest.raises(UpstreamFailure, match="antigravity_http_429"):
        dispatch(httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}}))
    assert "reason=unknown reason_filtered=false" in caplog.text


def test_request_info_can_supply_id_without_logging_serving_data(caplog):
    trace = "fixture-body-request"
    with pytest.raises(UpstreamFailure):
        dispatch(httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED", "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"subject": "fixture-private-subject"}]},
            {"@type": "type.googleapis.com/google.rpc.RequestInfo", "requestId": trace,
             "servingData": "fixture-private-serving-data"},
        ]}}))
    assert "reason=QUOTA_FAILURE" in caplog.text
    assert hashlib.sha256(trace.encode()).hexdigest() in caplog.text
    assert trace not in caplog.text
    assert "fixture-private" not in caplog.text


def test_schema_400_still_is_a_caller_error(caplog):
    with pytest.raises(InvalidRequest, match="INVALID_ARGUMENT"):
        dispatch(httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}}))
    assert "Antigravity resource limit" not in caplog.text
