"""In-band RESOURCE_EXHAUSTED must be logged and classified as a rate limit.

Regression for the 2026-11-12 18:22 gap: a resource limit delivered in a 200
body produced no diagnostic log and was counted as a generic repeat failure
instead of a rate limit.
"""
import json
from types import SimpleNamespace

import httpx
import pytest

from account_manager import UpstreamFailure
from antigravity_driver import send_native
from contextlib import AsyncExitStack
import asyncio

MODEL = "antigravity/gemini-4-argon-medium"

SECRET_MESSAGE = "private-upstream-message"
SECRET_ID = "REQ-private-trace"
SECRET_SERVING = "private-serving-data"

BODY = {
    "error": {
        "code": 429,
        "message": SECRET_MESSAGE,
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo",
             "reason": "RATE_LIMIT_EXCEEDED", "domain": "cloudcode-pa.googleapis.com"},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"},
            {"@type": "type.googleapis.com/google.rpc.RequestInfo",
             "requestId": SECRET_ID, "servingData": SECRET_SERVING},
        ],
    }
}


def dispatch(handler, *, stream):
    async def run():
        async def credential(*a, **k):
            return {"project_id": "fixture-project", "access_token": "fixture-token"}

        auth = SimpleNamespace(credential=credential, resolve_proxy=lambda p: p,
                               user_agent="fixture-agent")
        account = SimpleNamespace(models={MODEL: "gemini-4-argon-medium"}, proxy=None,
                                  credential_id="fixture", user_agent=None, device_headers={})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with AsyncExitStack() as lifetime:
                result = await send_native(auth, client, account,
                    [{"role": "user", "content": "fixture-prompt"}], stream,
                    model=MODEL, options={}, lifetime=lifetime)
                if hasattr(result, "chunks"):
                    async for _ in result.chunks:
                        pass
                return result

    return asyncio.run(run())


def sse(payload, *, event=False):
    prefix = "event: error\n" if event else ""
    frames = (prefix + "data: " + json.dumps(payload) + "\n\n").encode()
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=frames)


@pytest.mark.parametrize("stream_kind", ["http", "sse_event", "sse_data", "json"])
def test_in_band_resource_limit_is_logged_as_a_rate_limit(caplog, stream_kind):
    if stream_kind == "http":
        handler, stream = (lambda r: httpx.Response(429, json=BODY)), True
    elif stream_kind == "sse_event":
        handler, stream = (lambda r: sse(BODY, event=True)), True
    elif stream_kind == "sse_data":
        handler, stream = (lambda r: sse(BODY)), True
    else:
        handler, stream = (lambda r: httpx.Response(200, json=BODY)), False

    with pytest.raises(UpstreamFailure) as error:
        dispatch(handler, stream=stream)

    assert error.value.reason == "antigravity_http_429"
    assert "reason=RATE_LIMIT_EXCEEDED" in caplog.text
    assert "retry_delay_seconds=37" in caplog.text
    assert "upstream_status=RESOURCE_EXHAUSTED" in caplog.text
    # Nothing from the body may cross into the log.
    for secret in (SECRET_MESSAGE, SECRET_ID, SECRET_SERVING, "fixture-prompt",
                   "fixture-token", "fixture-project"):
        assert secret not in caplog.text


@pytest.mark.parametrize("stream_kind", ["sse_event", "sse_data", "json"])
def test_plain_error_body_keeps_the_generic_reason(caplog, stream_kind):
    """An ordinary in-band error must not be relabelled as a resource limit."""
    body = {"error": {"code": 500, "status": "INTERNAL"}}
    if stream_kind == "sse_event":
        handler, stream = (lambda r: sse(body, event=True)), True
    elif stream_kind == "sse_data":
        handler, stream = (lambda r: sse(body)), True
    else:
        handler, stream = (lambda r: httpx.Response(200, json=body)), False

    with pytest.raises(UpstreamFailure) as error:
        dispatch(handler, stream=stream)

    assert error.value.reason in {"antigravity_error_body", "antigravity_stream_error"}
    assert "Antigravity resource limit" not in caplog.text


RPC = "type.googleapis.com/google.rpc."


@pytest.mark.parametrize("reason_value,extra", [
    ("POLICY_VIOLATION", {"domain": "cloudcode-pa.googleapis.com"}),
    ("REGION_RESTRICTED", {}),
    ("SOME_UNLISTED_REASON", {"metadata": {"private": "x"}}),
])
def test_dropped_upstream_reason_is_flagged_not_silently_unknown(caplog, reason_value, extra):
    """A policy/region block must not look identical to 'upstream sent nothing'.

    `reason=unknown` used to mean both "no details" and "a reason we allowlist
    away", so a sandbox/policy 429 could never be told apart from a quota 429.
    """
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": RPC + "ErrorInfo", "reason": reason_value, **extra}]}}
    with pytest.raises(UpstreamFailure):
        dispatch(lambda r: httpx.Response(429, json=body), stream=True)

    line = caplog.text
    assert "reason=unknown" in line
    assert "reason_filtered=true" in line
    # The dropped value itself must never be written.
    assert reason_value not in line
    assert "private" not in line


def test_absent_reason_is_not_flagged_as_filtered(caplog):
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}
    with pytest.raises(UpstreamFailure):
        dispatch(lambda r: httpx.Response(429, json=body), stream=True)
    assert "reason=unknown" in caplog.text
    assert "reason_filtered=false" in caplog.text


def test_allowlisted_reason_is_not_flagged_as_filtered(caplog):
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": RPC + "ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED"}]}}
    with pytest.raises(UpstreamFailure):
        dispatch(lambda r: httpx.Response(429, json=body), stream=True)
    assert "reason=RATE_LIMIT_EXCEEDED" in caplog.text
    assert "reason_filtered=false" in caplog.text
