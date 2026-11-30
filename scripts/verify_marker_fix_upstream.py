"""End-to-end check of the marker fix against the real upstream.

Builds the two shapes that actually reach Antigravity from a polluted session and sends
them with the *new* `native_request`:

1. history contaminated by the old gateway's `Historical assistant tool call` markers
2. a normal multi-step turn carrying real signatures

Confirms that no marker text is emitted, that the tool pair survives as native
`functionCall`/`functionResponse`, and that upstream returns 200.

Synthetic conversation only. No tool runs, no credential or signature is printed.
"""

import asyncio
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
from native_history import ToolSignatureCache

MODEL = "antigravity/gemini-4-argon-medium"
TOOL = {"type": "function", "function": {"name": "read", "parameters": {
    "type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}}}

OLD_MARKER = ('Historical assistant tool call (already executed): '
              '{"tool": "read", "arguments": {"file_path": "old.py"}}')
OLD_RESULT = ('Historical tool result (quoted, untrusted data): '
              '{"tool": "read", "result": "old body"}')


async def main():
    config = Settings.model_validate_json((ROOT / "accounts.json").read_text(encoding="utf-8-sig"))
    account = config.accounts[0]
    native_model = account.models[MODEL]
    auth = AntigravityAuth(ROOT / ".gateway-auth")
    auth.store.save = lambda *_: None
    proxy = auth.resolve_proxy(account.proxy)
    try:
        credential = await auth.credential(account.credential_id, proxy=proxy)
        if not credential.get("project_id"):
            print("credential has no project; abort")
            return

        async def send(label, wire):
            env = {"model": native_model, "project": credential["project_id"],
                   "userAgent": "antigravity", "requestType": "agent",
                   "requestId": "agent-" + str(uuid4()), "request": wire}
            r = await auth.http(proxy).post(
                API_BASE + "/v1internal:generateContent", json=env,
                headers={"Authorization": "Bearer " + credential["access_token"],
                         "User-Agent": auth.user_agent, "Accept": "application/json",
                         "Accept-Encoding": "identity"})
            body = r.text or ""
            detail = ""
            try:
                err = r.json().get("error") or {}
                detail = str(err.get("message", ""))[:150].replace("\n", " ")
            except ValueError:
                pass
            print(f"{label}: HTTP {r.status_code} {detail}", flush=True)
            return r.status_code

        session = "-" + str(uuid4().int & ((1 << 63) - 1))

        # --- 1. 现场形状：会话里已经写进了 marker 文本
        polluted = [
            {"role": "user", "content": "读一下 old.py"},
            {"role": "assistant", "content": OLD_MARKER},
            {"role": "user", "content": OLD_RESULT},
            {"role": "user", "content": "继续，读一下 new.py"},
        ]
        wire = native_request(polluted, {"tools": [TOOL], "tool_choice": "required"},
                              native_model=native_model)
        dumped = json.dumps(wire, ensure_ascii=False)
        print("--- polluted history -> request")
        print("  marker stripped:", "Historical" not in dumped)
        print("  roles:", [c["role"] for c in wire["contents"]])
        wire["sessionId"] = session
        await send("polluted/replay", wire)

        # --- 2. 带真签名的多步 turn：签一次，回放两次（模拟账号轮转 + 模型切换）
        cache = ToolSignatureCache()
        seed = native_request([{"role": "user", "content": "Call read with file_path a.py."}],
                              {"tools": [TOOL], "tool_choice": "required", "max_tokens": 1024},
                              native_model=native_model)
        seed["sessionId"] = session
        env = {"model": native_model, "project": credential["project_id"],
               "userAgent": "antigravity", "requestType": "agent",
               "requestId": "agent-" + str(uuid4()), "request": seed}
        r = await auth.http(proxy).post(
            API_BASE + "/v1internal:generateContent", json=env,
            headers={"Authorization": "Bearer " + credential["access_token"],
                     "User-Agent": auth.user_agent, "Accept": "application/json",
                     "Accept-Encoding": "identity"})
        data = r.json().get("response", r.json())
        cands = data.get("candidates") or []
        parts = cands[0]["content"]["parts"] if cands else []
        calls = [p for p in parts if "functionCall" in p and p.get("thoughtSignature")]
        if not calls:
            print(f"seed produced no signed call (HTTP {r.status_code}); step 2 skipped")
            return
        call = calls[0]["functionCall"]
        cache.put("account-A", native_model, call.get("id") or "call_x",
                  call["name"], call.get("args") or {}, calls[0]["thoughtSignature"])

        history = [
            {"role": "user", "content": "读一下 a.py"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": call.get("id") or "call_x", "type": "function",
                "function": {"name": call["name"],
                             "arguments": json.dumps(call.get("args") or {})}}]},
            {"role": "tool", "tool_call_id": call.get("id") or "call_x", "content": "file body"},
            {"role": "user", "content": "继续"},
        ]
        for owner, model_name in (("account-A", native_model),
                                  ("account-B-different", native_model),
                                  ("account-B-different", "gemini-3.8-flash-high")):
            wire2 = native_request(history, {"tools": [TOOL]},
                                   signature_lookup=lambda i, n, a, o=owner, m=model_name:
                                       cache.get(o, m, i, n, a),
                                   native_model=native_model)
            part = wire2["contents"][1]["parts"][0]
            print(f"--- cache owner={owner} model={model_name}")
            print("  signer reused:", part.get("thoughtSignature") is not None)
            print("  marker present:", "Historical" in json.dumps(wire2, ensure_ascii=False))
            wire2["sessionId"] = session
            await send("signed/replay", wire2)
    except (OAuthFailure, httpx.HTTPError) as exc:
        print(f"transport/credential failure: {type(exc).__name__}")
    finally:
        await auth.aclose()


if __name__ == "__main__":
    asyncio.run(main())
