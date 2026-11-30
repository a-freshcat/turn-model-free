"""The passive 429 capture must record structure without leaking content.

The two real 429s (18:22 and 21:49) were unrecoverable because the running
build only logged `reason=unknown`. This artifact exists so the next one is
answerable after the fact.
"""
import json

import pytest

import antigravity_driver as drv

ARTIFACT = drv.Path(drv.__file__).resolve().parent / ".gateway-rate-limit.jsonl"


@pytest.fixture(autouse=True)
def clean_artifact():
    ARTIFACT.unlink(missing_ok=True)
    yield
    ARTIFACT.unlink(missing_ok=True)


def capture(body, *, status=429, headers=None, retry_after=0.0):
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    drv.native_http_error(status, json.dumps(body).encode(), retry_after,
                          headers=headers or {})
    return json.loads(ARTIFACT.read_text(encoding="utf-8").strip().splitlines()[-1])


RPC = "type.googleapis.com/google.rpc."


def test_full_google_shape_is_recorded():
    record = capture(
        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                   "message": "Resource has been exhausted (e.g. check quota).",
                   "details": [
                       {"@type": RPC + "ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED",
                        "domain": "cloudcode-pa.googleapis.com"},
                       {"@type": RPC + "RetryInfo", "retryDelay": "37s"},
                       {"@type": RPC + "RequestInfo", "requestId": "abc-123"}]}},
        retry_after=5.0,
        headers={"x-goog-request-id": "abc-123"})

    assert record["http_status"] == 429
    assert record["error_status"] == "RESOURCE_EXHAUSTED"
    assert record["reason"] == "RATE_LIMIT_EXCEEDED"
    assert record["retry_delay_seconds"] == ["37"]
    assert record["retry_after_header"] == 5.0
    assert record["rpc_types"] == ["ErrorInfo", "RequestInfo", "RetryInfo"]
    assert record["request_id_fingerprints"]
    assert "resource_exhausted" in record["message_labels"]


def test_policy_reason_is_flagged_but_the_value_stays_out_of_reason():
    record = capture({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                "message": "This service is not available in your location",
                                "details": [{"@type": RPC + "ErrorInfo",
                                             "reason": "UNSUPPORTED_LOCATION",
                                             "domain": "cloudaicompanion.googleapis.com"}]}})
    assert record["reason"] == "unknown"
    assert record["reason_filtered"] is True
    assert record["reason_values_seen"] == ["UNSUPPORTED_LOCATION"]
    assert "unsupported_location" in record["message_labels"]


def test_bare_429_records_that_nothing_was_sent():
    record = capture({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
    assert record["reason_filtered"] is False
    assert record["rpc_types"] == []
    assert record["detail_keys"] == []
    assert record["message_len"] is None


def test_no_request_content_or_identifier_values_are_written():
    secret_message = "private-quota-note-for-someone@example.test"
    secret_project = "private-project-123"
    secret_request = "private-request-id"
    capture({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                       "message": secret_message,
                       "details": [
                           {"@type": RPC + "ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED",
                            "metadata": {"project": secret_project}},
                           {"@type": RPC + "RequestInfo", "requestId": secret_request,
                            "servingData": "private-serving"}]}},
            headers={"x-goog-request-id": secret_request})

    blob = ARTIFACT.read_text(encoding="utf-8")
    for secret in (secret_message, secret_project, secret_request, "private-serving"):
        assert secret not in blob
    # The structure is still visible.
    assert "requestId" in blob and "metadata" in blob


def test_artifact_write_failure_never_breaks_the_error_path(monkeypatch):
    """An unwritable artifact path must not swallow the UpstreamFailure."""
    class Boom:
        def exists(self):
            return False

        def open(self, *a, **k):
            raise OSError("disk full")

    monkeypatch.setattr(drv, "Path", lambda *a, **k: Boom())
    failure = drv.native_http_error(429, json.dumps(
        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}).encode(), 0.0,
        headers={})
    assert failure.reason == "antigravity_http_429"


def test_rotation_keeps_one_previous_generation():
    ARTIFACT.write_text("x" * (256 * 1024 + 1), encoding="utf-8")
    capture({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
    rotated = ARTIFACT.with_suffix(".jsonl.1")
    try:
        assert rotated.exists()
        assert len(ARTIFACT.read_text(encoding="utf-8")) < 4096
    finally:
        rotated.unlink(missing_ok=True)
