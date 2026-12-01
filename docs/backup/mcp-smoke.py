#!/usr/bin/env python3
"""Minimal MCP Streamable-HTTP client to smoke-test Tabby's /mcp/{repo} endpoints."""
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:9080"
TOKEN = open("/Users/vincent/data/tabby/mcp-token.txt").read().strip()


def post(path, payload, session_id=None, accept="application/json, text/event-stream"):
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": accept,
    }
    if session_id:
        headers["MCP-Session-Id"] = session_id
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req) as res:
            body = res.read().decode()
            sid = res.headers.get("mcp-session-id")
            ctype = res.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:400], None
    if "text/event-stream" in ctype:
        for line in body.splitlines():
            if line.startswith("data:"):
                body = line[5:].strip()
                break
    return res_status(res), body, sid


def res_status(res):
    return res.status


def rpc(path, method, params=None, msg_id=1, session_id=None):
    payload = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    if msg_id is not None:
        payload["id"] = msg_id
    return post(path, payload, session_id)


def main():
    repo = sys.argv[1] if len(sys.argv) > 1 else "tabby"
    path = f"/mcp/{repo}"

    status, body, sid = rpc(
        path,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "smoke", "version": "1"},
        },
    )
    print(f"[{repo}] initialize -> {status} session={sid}")
    print("   " + body[:220])
    if status != 200 or not sid:
        return 1

    status, body, _ = rpc(
        path, "notifications/initialized", msg_id=None, session_id=sid
    )
    print(f"[{repo}] initialized -> {status} {body[:120]!r}")

    status, body, _ = rpc(path, "tools/list", {}, msg_id=2, session_id=sid)
    print(f"[{repo}] tools/list -> {status}")
    try:
        tools = json.loads(body)["result"]["tools"]
        print("   tools:", [t["name"] for t in tools])
    except Exception:
        print("   raw:", body[:300])

    for name, args in [
        ("search_files", {"pattern": "tabbysrv", "limit": 3}),
        ("grep", {"query": "distributed_tabby_layer lang:rust"}),
        ("read_file", {"path": "crates/tabby-mcp-server/Cargo.toml"}),
    ]:
        status, body, _ = rpc(
            path, "tools/call", {"name": name, "arguments": args}, msg_id=3, session_id=sid
        )
        try:
            text = json.loads(body)["result"]["content"][0]["text"]
        except Exception:
            text = body[:200]
        print(f"[{repo}] {name} -> {status} :: {text[:180]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
