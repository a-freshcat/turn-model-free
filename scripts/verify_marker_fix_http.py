"""End-to-end verification through a live gateway HTTP endpoint.

Sends a polluted history (containing the old `Historical assistant tool call` markers)
plus a normal multi-step tool turn to `/v1/chat/completions`, then asserts that the
gateway neither emits marker text nor drops the native tool pair.

Uses the local gateway API key from `.gateway-api-key`. Synthetic conversation only.
"""

import argparse
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
MODEL = "antigravity/gemini-4-argon-medium"
OLD_MARKER = ('Historical assistant tool call (already executed): '
              '{"tool": "read", "arguments": {"file_path": "old.py"}}')
TOOL = {"type": "function", "function": {
    "name": "read", "description": "Read a file",
    "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}},
                   "required": ["file_path"]}}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8199")
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()

    key = (ROOT / ".gateway-api-key").read_text(encoding="utf-8").strip()
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}

    cases = {
        "polluted history": [
            {"role": "user", "content": "读一下 old.py"},
            {"role": "assistant", "content": OLD_MARKER},
            {"role": "user", "content": "现在读一下 config.py，只调用工具不要解释。"},
        ],
        "clean history": [
            {"role": "user", "content": "读一下 config.py，只调用工具不要解释。"},
        ],
    }

    ok = True
    # trust_env=False: the system proxy would otherwise route loopback traffic through
    # the upstream proxy and produce a 502 that has nothing to do with the gateway.
    with httpx.Client(timeout=180, trust_env=False) as client:
        for label, messages in cases.items():
            body = {"model": args.model, "messages": messages,
                    "tools": [TOOL], "tool_choice": "required"}
            r = client.post(args.url + "/v1/chat/completions", json=body, headers=headers)
            print(f"--- {label}: HTTP {r.status_code}")
            if r.status_code != 200:
                print("   body:", r.text[:400])
                ok = False
                continue
            msg = r.json()["choices"][0]["message"]
            content = msg.get("content") or ""
            calls = msg.get("tool_calls") or []
            marker = "Historical" in content
            print("   marker in reply:", marker)
            print("   real tool_calls:", len(calls))
            signed = 0
            for call in calls:
                sig = (call.get("extra_content") or {}).get("google", {}).get("thought_signature")
                if sig:
                    signed += 1
                print("   call:", call["function"]["name"],
                      call["function"]["arguments"][:70],
                      "signed" if sig else "unsigned")
            print("   signed calls:", signed)
            if marker:
                ok = False
            if not calls:
                ok = False

    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
