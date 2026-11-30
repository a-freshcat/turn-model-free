"""Probe signature validation against the gateway's native generation endpoint.

Uses only synthetic conversation data; never executes a tool, retries a request,
prints credentials/signatures, or writes refreshed credentials to disk.
"""

import argparse
import asyncio
import base64
import copy
import json
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / ".vendor")]

import httpx

from antigravity_auth import API_BASE, AntigravityAuth, OAuthFailure
from antigravity_driver import native_request
from config import Settings

MODELS = ("antigravity/gemini-3.8-flash-high", "antigravity/gemini-4-argon-medium")
TOOL = {"type": "function", "function": {"name": "diagnostic_echo", "parameters": {
    "type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}}}


def seed(label, model):
    return native_request(
        [{"role": "user", "content": f"Call diagnostic_echo with label {label}."}],
        {"tools": [TOOL], "tool_choice": "required", "max_tokens": 1024}, native_model=model,
    )


def classify(response):
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    err = data.get("error", {})
    if isinstance(err, list):
        err = next((value for value in err if isinstance(value, dict)), {})
    if not isinstance(err, dict):
        err = {}
    msg = str(err.get("message", "")).lower()
    status = err.get("status")
    status = status if status in {"INVALID_ARGUMENT", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
                                  "PERMISSION_DENIED", "UNAVAILABLE", "NOT_FOUND"} else "-"
    note = ("base64" if "base64" in msg else "signature" if "signature" in msg else "-")
    result = data.get("response", data)
    candidates = result.get("candidates", []) if isinstance(result, dict) else []
    parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
    return f"HTTP {response.status_code} {status} {note}; candidates={len(candidates)}", parts


async def probe(auth, account, model, account_index):
    native_model = account.models.get(model)
    prefix = f"account[{account_index}] {model}"
    if account.driver != "antigravity" or not native_model:
        print(f"{prefix}: not configured", flush=True)
        return
    proxy = auth.resolve_proxy(account.proxy)
    try:
        credential = await auth.credential(account.credential_id, proxy=proxy)
    except (OAuthFailure, httpx.HTTPError) as exc:
        print(f"{prefix}: credential unavailable ({type(exc).__name__})", flush=True)
        return
    if not credential.get("project_id"):
        print(f"{prefix}: credential has no project; skipped", flush=True)
        return

    async def request(label, wire, session):
        envelope = {"model": native_model, "project": credential["project_id"],
                    "userAgent": "antigravity", "requestType": "agent",
                    "requestId": "agent-" + str(uuid4()), "request": {**wire, "sessionId": session}}
        try:
            response = await auth.http(proxy).post(
                API_BASE + "/v1internal:generateContent", json=envelope,
                headers={"Authorization": "Bearer " + credential["access_token"],
                         "User-Agent": auth.user_agent, "Accept": "application/json",
                         "Accept-Encoding": "identity"},
            )
        except httpx.HTTPError as exc:
            print(f"{prefix} {label}: transport {type(exc).__name__}", flush=True)
            return []
        result, parts = classify(response)
        print(f"{prefix} {label}: {result}", flush=True)
        return parts

    def session_id():
        return "-" + str(uuid4().int & ((1 << 63) - 1))

    def signed_call(parts):
        calls = [part for part in parts if "functionCall" in part]
        if len(calls) == 1 and calls[0].get("thoughtSignature"):
            return calls[0]
        return None

    session = session_id()
    initial = seed("alpha", native_model)
    parts = await request("seed", initial, session)
    target = signed_call(parts)
    if target is None:
        print(f"{prefix}: no same-call signed control; matrix inconclusive", flush=True)
        return

    # Preserve the call's original model content, order, session and matching response.
    replay = seed("alpha", native_model)
    replay.pop("toolConfig", None)
    call = target["functionCall"]
    tool_response = {"name": call["name"], "response": {"result": "synthetic result"}}
    if call.get("id"):
        tool_response["id"] = call["id"]
    replay["contents"] += [
        {"role": "model", "parts": parts},
        {"role": "user", "parts": [{"functionResponse": tool_response}]},
    ]
    if not await request("current/real", replay, session):
        print(f"{prefix}: positive control did not produce content; matrix inconclusive", flush=True)
        return

    other = signed_call(await request("other-seed", seed("beta", native_model), session_id()))
    variants = {
        "none": None,
        "b64_garbage": base64.b64encode(b"not an upstream signature").decode("ascii"),
    }
    if other and other["functionCall"] != call and other["thoughtSignature"] != target["thoughtSignature"]:
        variants["b64_other"] = other["thoughtSignature"]
    else:
        print(f"{prefix} b64_other: no distinct signed call; skipped", flush=True)

    for scope in ("current", "closed"):
        scoped = copy.deepcopy(replay)
        if scope == "closed":
            scoped["contents"] += [
                {"role": "model", "parts": [{"text": "The diagnostic tool returned a result."}]},
                {"role": "user", "parts": [{"text": "Reply with one word: OK."}]},
            ]
            if not await request("closed/real", scoped, session):
                print(f"{prefix}: closed-turn control failed; variants skipped", flush=True)
                continue
        call_index = parts.index(target)
        for name, signature in variants.items():
            wire = copy.deepcopy(scoped)
            part = wire["contents"][1]["parts"][call_index]
            if signature is None:
                part.pop("thoughtSignature", None)
            else:
                part["thoughtSignature"] = signature
            await request(f"{scope}/{name}", wire, session)


async def main(args):
    config = Settings.model_validate_json((ROOT / "accounts.json").read_text(encoding="utf-8-sig"))
    auth = AntigravityAuth(ROOT / ".gateway-auth")
    auth.store.save = lambda *_: None  # A probe may refresh in memory only.
    try:
        for index in args.account:
            if not 0 <= index < len(config.accounts):
                raise SystemExit(f"Invalid account index: {index}")
            for model in args.model or MODELS:
                await probe(auth, config.accounts[index], model, index)
    finally:
        await auth.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=int, action="append", required=True, help="Index in accounts.json")
    parser.add_argument("--model", action="append", choices=MODELS)
    asyncio.run(main(parser.parse_args()))
