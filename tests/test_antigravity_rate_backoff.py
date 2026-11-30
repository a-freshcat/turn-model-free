"""Regression: the 429 backoff change and the rate-window observation.

Context (measured 2026-11-12): the argon bucket still had 16.6% left, the
exhausted-looking account had 99.6%, `details` was empty, and deleting the
region-restricted account did not stop the 429. The old policy treated
`antigravity_http_429` as "pool exhausted" and locked the account for 600s,
which is what the client experienced as a full outage.
"""
import asyncio
import json

import pytest

import antigravity_driver as drv
from account_manager import AccountManager, UpstreamFailure
from config import Account, Settings
from failure_policy import is_transient_failure

RPC = "type.googleapis.com/google.rpc."
ARTIFACT = drv.Path(drv.__file__).resolve().parent / ".gateway-rate-limit.jsonl"


@pytest.fixture(autouse=True)
def clean_artifact():
    ARTIFACT.unlink(missing_ok=True)
    yield
    ARTIFACT.unlink(missing_ok=True)


# ── backoff policy ──────────────────────────────────────────────────────────

def test_antigravity_429_is_now_transient():
    assert is_transient_failure("antigravity_http_429") is True


def test_gemini_429_stays_transient():
    assert is_transient_failure("gemini_http_429") is True


def test_403_is_still_not_transient():
    """A permission failure must keep the long cooldown; it is not a rate window."""
    assert is_transient_failure("antigravity_http_403") is False
    assert is_transient_failure("antigravity_http_401") is False


def test_unknown_reasons_stay_non_transient():
    assert is_transient_failure("antigravity_error_body") is False
    assert is_transient_failure("account_restricted") is False


def _pool():
    account = Account(id="ag-0123456789abcdef01234567", driver="antigravity",
                      channel="antigravity", credential_id="ag-0123456789abcdef01234567",
                      models={"m": "up"}, max_concurrency=1)
    return AccountManager(Settings(accounts=[account], max_retries=0,
                                   cooldown_seconds=600,
                                   network_cooldown_seconds=20,
                                   network_cooldown_max_seconds=120))


def test_429_cooldown_is_short_not_the_full_600s():
    """The measured bug: a rate window locked the account for ten minutes."""
    pool = _pool()

    async def run():
        async def attempt(lease, lifetime):
            raise UpstreamFailure("antigravity_http_429", retry_after=0)

        from contextlib import AsyncExitStack
        async with AsyncExitStack() as lifetime:
            try:
                await pool.failover("m", attempt, lifetime)
            except Exception:  # noqa: BLE001
                pass
        return await pool.snapshot()

    snapshot = asyncio.run(run())
    state = snapshot[0]
    assert state["last_failure_reason"] == "antigravity_http_429"
    # 20s first backoff, far below the 600s legacy cooldown.
    assert state["cooldown_remaining_seconds"] <= 120
    assert state["cooldown_remaining_seconds"] >= 1


def test_repeated_429s_back_off_but_stay_under_the_cap():
    pool = _pool()

    async def run():
        from contextlib import AsyncExitStack
        seen = []
        for _ in range(4):
            async def attempt(lease, lifetime):
                raise UpstreamFailure("antigravity_http_429", retry_after=0)
            async with AsyncExitStack() as lifetime:
                try:
                    await pool.failover("m", attempt, lifetime)
                except Exception:  # noqa: BLE001
                    pass
            snap = await pool.snapshot()
            seen.append(snap[0]["cooldown_remaining_seconds"])
            snap[0]["cooldown_remaining_seconds"]  # read
            # clear cooldown so the next attempt can run
            pool.states[0].cooldown_until = 0
            pool.states[0].status = "active"
        return seen

    seen = asyncio.run(run())
    assert all(value <= 120 for value in seen), seen


# ── rate-window observation ─────────────────────────────────────────────────

def test_rate_window_counts_recent_sends():
    drv._SEND_LOG.clear()
    for _ in range(5):
        drv.note_upstream_send()
    snapshot = drv.rate_window_snapshot()
    assert snapshot["last_60s"] == 5
    assert snapshot["last_300s"] == 5
    assert "median_gap_s" in snapshot


def test_rate_window_is_written_into_the_capture_record():
    drv._SEND_LOG.clear()
    for _ in range(3):
        drv.note_upstream_send()
    drv.native_http_error(
        429, json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}).encode(),
        0.0, headers={})
    record = json.loads(ARTIFACT.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert record["rate_window"]["last_60s"] == 3
    assert record["rate_window"]["last_300s"] == 3


def test_rate_window_has_no_secrets():
    drv._SEND_LOG.clear()
    drv.note_upstream_send()
    body = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                 "message": "private-note-x"}}).encode()
    drv.native_http_error(429, body, 0.0, headers={"x-goog-request-id": "private-req"})
    blob = ARTIFACT.read_text(encoding="utf-8")
    assert "private-req" not in blob
    assert "private-note" not in blob
