"""Decide whether earlier steps of the *current* turn still require a signature.

`probe_antigravity_signature_matrix.py` proved the coarse rule: a round already
followed by a model turn and a newer user turn accepts an unsigned functionCall,
while the last call of the request does not.

Agent traffic is finer than that. A single turn replays like:

    user   : original request
    model  : functionCall A  (signed)
    user   : functionResponse A
    model  : functionCall B  (signed)   <- latest call
    user   : functionResponse B          <- request ends here

A is a previous step of the *same* turn: already answered, but with no newer user
turn after it. If A may drop its signature, the gateway can stop degrading every
replayed step except the last, which is where the `Historical assistant tool call`
text actually comes from.

Synthetic data only. No tool runs, no credential or signature is printed.
"""

import argparse
import asyncio
import copy
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / ".vendor")]

import httpx

from antigravity_auth import API_BASE, AntigravityAuth, OAuthFailure
from antigravity_driver import native_request
from config import Settings

MODELS = ("antigravity/gemini-4-argon-medium", "antigravity/gemini-3.8-flash-high")
TOOL = {"type": "function", "function": {"name": "diagnostic_echo", "parameters": {
    "type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}}}


def seed(label, native_model):
    return native_request(
        [{"role": "user", "content": f"Call diagnostic_echo with label {label}."}],
        {"tools": [TOOL], "tool_choice": "required", "max_tokens": 1024}, native_model=native_model,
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
        err = next((v for v in err if isinstance(v, dict)), {})
    if not isinstance(err, dict):
        err = {}
    msg = str(err.get("message", "")).lower()
    status = err.get("status")
    status = status if status in {"INVALID_ARGUMENT", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
                                  "PERMISSION_DENIED", "UNAVAILABLE", "NOT_FOUND"} else "-"
    note = "base64" if "base64" in msg else "signature" if "signature" in msg else "-"
    result = data.get("response", data)
    cands = result.get("candidates", []) if isinstance(result, dict) else []
    parts = cands[0].get("content", {}).get("parts", []) if cands else []
    detail = str(err.get("message", "")).replace("\n", " ")[:160]
    return f"HTTP {response.status_code} {status} {note}; candidates={len(cands)} | {detail}", parts


async def probe(auth, account, model, index):
    native_model = account.models.get(model)
    prefix = f"account[{index}] {model}"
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
        env = {"model": native_model, "project": credential["project_id"],
               "userAgent": "antigravity", "requestType": "agent",
               "requestId": "agent-" + str(uuid4()), "request": {**wire, "sessionId": session}}
        try:
            r = await auth.http(proxy).post(
                API_BASE + "/v1internal:generateContent", json=env,
                headers={"Authorization": "Bearer " + credential["access_token"],
                         "User-Agent": auth.user_agent, "Accept": "application/json",
                         "Accept-Encoding": "identity"})
        except httpx.HTTPError as exc:
            print(f"{prefix} {label}: transport {type(exc).__name__}", flush=True)
            return []
        out, parts = classify(r)
        print(f"{prefix} {label}: {out}", flush=True)
        return parts

    session = "-" + str(uuid4().int & ((1 << 63) - 1))
    parts_a = await request("seed/A", seed("alpha", native_model), session)
    calls_a = [p for p in parts_a if "functionCall" in p]
    if len(calls_a) != 1 or not calls_a[0].get("thoughtSignature"):
        print(f"{prefix}: no single signed A; inconclusive", flush=True)
        return
    parts_b = await request("seed/B", seed("beta", native_model), session)
    calls_b = [p for p in parts_b if "functionCall" in p]
    if len(calls_b) != 1 or not calls_b[0].get("thoughtSignature"):
        print(f"{prefix}: no single signed B; inconclusive", flush=True)
        return

    def respond(part):
        call = part["functionCall"]
        resp = {"name": call["name"], "response": {"result": "synthetic result"}}
        if call.get("id"):
            resp["id"] = call["id"]
        return {"role": "user", "parts": [{"functionResponse": resp}]}

    # 两步同 turn，请求以 B 的 functionResponse 结尾：A 是"上一步"，B 是"最新调用"。
    two_step = seed("alpha", native_model)
    two_step.pop("toolConfig", None)
    two_step["contents"] += [
        {"role": "model", "parts": copy.deepcopy(parts_a)},
        respond(calls_a[0]),
        {"role": "model", "parts": copy.deepcopy(parts_b)},
        respond(calls_b[0]),
    ]

    def index_of(contents, role_wanted, pos):
        return [i for i, c in enumerate(contents) if c["role"] == role_wanted][pos]

    model_idx = [i for i, c in enumerate(two_step["contents"]) if c["role"] == "model"]

    cases = {}
    for drop_a in (False, True):
        for drop_b in (False, True):
            wire = copy.deepcopy(two_step)
            if drop_a:
                wire["contents"][model_idx[0]]["parts"][0].pop("thoughtSignature", None)
            if drop_b:
                wire["contents"][model_idx[1]]["parts"][0].pop("thoughtSignature", None)
            label = f"dropA={'Y' if drop_a else 'N'}/dropB={'Y' if drop_b else 'N'}"
            cases[label] = wire

    for label, wire in cases.items():
        await request(label, wire, session)

    # 已结束轮对照：三步同 turn 之后再加一个新 user 轮，A 与 B 都成为历史。
    closed = copy.deepcopy(two_step)
    closed["contents"] += [
        {"role": "model", "parts": [{"text": "Both diagnostics returned results."}]},
        {"role": "user", "parts": [{"text": "Reply with one word: OK."}]},
    ]
    closed_model_idx = [i for i, c in enumerate(closed["contents"]) if c["role"] == "model"]
    wire = copy.deepcopy(closed)
    for idx in closed_model_idx[:2]:
        wire["contents"][idx]["parts"][0].pop("thoughtSignature", None)
    await request("closed/dropAll", wire, session)


async def main(args):
    config = Settings.model_validate_json((ROOT / "accounts.json").read_text(encoding="utf-8-sig"))
    auth = AntigravityAuth(ROOT / ".gateway-auth")
    auth.store.save = lambda *_: None
    try:
        for i in args.account:
            if not 0 <= i < len(config.accounts):
                raise SystemExit(f"Invalid account index: {i}")
            for model in args.model or MODELS:
                await probe(auth, config.accounts[i], model, i)
    finally:
        await auth.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=int, action="append", required=True)
    parser.add_argument("--model", action="append", choices=MODELS)
    asyncio.run(main(parser.parse_args()))
