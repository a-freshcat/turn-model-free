"""Check whether a real signature survives a model switch and an account switch.

The gateway cache is keyed by (credential, native model, call id, name, args); a
round-robin account or a model switch therefore misses and the call degrades to
text. Relaxing that key is only safe if upstream accepts a signature minted under
another model/account for the same call.

Replay keeps the *same* call id and args and only changes the target model, which
is exactly what a model switch does to a live history.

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
    detail = str(err.get("message", "")).replace("\n", " ")[:120]
    return f"HTTP {response.status_code} {status} {note}; cand={len(cands)} | {detail}", parts


class Client:
    def __init__(self, auth, account, index):
        self.auth, self.account, self.index = auth, account, index
        self.credential = None

    async def connect(self):
        proxy = self.auth.resolve_proxy(self.account.proxy)
        try:
            self.credential = await self.auth.credential(self.account.credential_id, proxy=proxy)
        except (OAuthFailure, httpx.HTTPError) as exc:
            return f"credential unavailable ({type(exc).__name__})"
        if not self.credential.get("project_id"):
            return "credential has no project"
        self.proxy = proxy
        return None

    async def send(self, label, native_model, wire, session):
        env = {"model": native_model, "project": self.credential["project_id"],
               "userAgent": "antigravity", "requestType": "agent",
               "requestId": "agent-" + str(uuid4()), "request": {**wire, "sessionId": session}}
        try:
            r = await self.auth.http(self.proxy).post(
                API_BASE + "/v1internal:generateContent", json=env,
                headers={"Authorization": "Bearer " + self.credential["access_token"],
                         "User-Agent": self.auth.user_agent, "Accept": "application/json",
                         "Accept-Encoding": "identity"})
        except httpx.HTTPError as exc:
            print(f"  {label}: transport {type(exc).__name__}", flush=True)
            return []
        out, parts = classify(r)
        print(f"  {label}: {out}", flush=True)
        return parts


async def run(auth, config, args):
    src_index = args.source_account
    src = config.accounts[src_index]
    src_model = args.source_model
    native_src = src.models.get(src_model)
    if not native_src:
        print(f"source model {src_model} not configured on account {src_index}")
        return

    client = Client(auth, src, src_index)
    problem = await client.connect()
    if problem:
        print(f"account[{src_index}]: {problem}")
        return

    session = "-" + str(uuid4().int & ((1 << 63) - 1))
    print(f"=== mint on account[{src_index}] {src_model}", flush=True)
    parts = await client.send("seed", native_src, seed("alpha", native_src), session)
    signed = [p for p in parts if "functionCall" in p and p.get("thoughtSignature")]
    if len(signed) != 1:
        print("no single signed call; inconclusive")
        return
    call = signed[0]["functionCall"]

    base = seed("alpha", native_src)
    # 只复用一个签名，其余保持被移植模型自己的形状
    def replay_wire(with_signature):
        wire = copy.deepcopy(base)
        wire.pop("toolConfig", None)
        part = copy.deepcopy(signed[0])
        if not with_signature:
            part.pop("thoughtSignature", None)
        resp = {"name": call["name"], "response": {"result": "synthetic result"}}
        if call.get("id"):
            resp["id"] = call["id"]
        wire["contents"] += [
            {"role": "model", "parts": [part]},
            {"role": "user", "parts": [{"functionResponse": resp}]},
        ]
        return wire

    print("=== same account, cross model", flush=True)
    for target in args.target_model:
        native_t = src.models.get(target)
        if not native_t:
            print(f"  {target}: not configured")
            continue
        await client.send(f"{target} / real-sig", native_t, replay_wire(True), session)
        await client.send(f"{target} / no-sig", native_t, replay_wire(False), session)

    if args.target_account is not None and args.target_account != src_index:
        other = config.accounts[args.target_account]
        other_client = Client(auth, other, args.target_account)
        problem = await other_client.connect()
        print(f"=== cross account -> account[{args.target_account}]", flush=True)
        if problem:
            print(f"  {problem}")
            return
        for target in args.target_model:
            native_t = other.models.get(target)
            if not native_t:
                print(f"  {target}: not configured")
                continue
            await other_client.send(f"{target} / foreign-sig", native_t, replay_wire(True), session)


async def main(args):
    config = Settings.model_validate_json((ROOT / "accounts.json").read_text(encoding="utf-8-sig"))
    auth = AntigravityAuth(ROOT / ".gateway-auth")
    auth.store.save = lambda *_: None
    try:
        await run(auth, config, args)
    finally:
        await auth.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-account", type=int, default=0)
    parser.add_argument("--source-model", default=MODELS[0], choices=MODELS)
    parser.add_argument("--target-model", action="append", default=None, choices=MODELS)
    parser.add_argument("--target-account", type=int, default=None)
    asyncio.run(main(parser.parse_args()))
