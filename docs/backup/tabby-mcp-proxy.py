#!/usr/bin/env python3
"""Bridge an MCP stdio client (Qoder) to Tabby's repo-scoped Streamable-HTTP endpoint.

Keeps the bearer token out of the client's config: it is read from a file at spawn.
stdlib only, Python 3.9+.
"""
import json
import os
import sys
import urllib.error
import urllib.request

# argv[1] pins the repository for this spawn so a client entry can select it through
# `args` alone; TABBY_MCP_URL stays as the env override for callers that pass no arg.
URL = (
    sys.argv[1]
    if len(sys.argv) > 1
    else os.environ.get("TABBY_MCP_URL", "http://127.0.0.1:9080/mcp/leisure")
)
TOKEN_FILE = os.environ.get(
    "TABBY_MCP_TOKEN_FILE",
    os.path.join(os.path.expanduser("~"), "data", "tabby", "mcp-token.txt"),
)
TIMEOUT_SEC = float(os.environ.get("TABBY_MCP_TIMEOUT_SEC", "120"))

session_id = None
protocol_version = None


def log(msg):
    sys.stderr.write("tabby-mcp-proxy: %s\n" % msg)
    sys.stderr.flush()


def read_token():
    with open(TOKEN_FILE) as handle:
        return handle.read().strip()


def emit(text):
    sys.stdout.write(text.rstrip("\n") + "\n")
    sys.stdout.flush()


def rpc_error(msg_id, code, message):
    if msg_id is None:
        return
    emit(json.dumps({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}))


def post(payload):
    """Forward one JSON-RPC message. Returns (status, body_text)."""
    global session_id
    headers = {
        "Authorization": "Bearer " + read_token(),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["MCP-Session-Id"] = session_id
    if protocol_version:
        headers["MCP-Protocol-Version"] = protocol_version
    request = urllib.request.Request(
        URL, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    try:
        response = urllib.request.urlopen(request, timeout=TIMEOUT_SEC)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        return exc.code, body
    except Exception as exc:  # connection refused, DNS, timeout
        return 0, "%s: %s" % (type(exc).__name__, exc)
    with response:
        sid = response.headers.get("mcp-session-id")
        if sid:
            session_id = sid
        status = response.status
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" not in content_type:
            return status, response.read().decode("utf-8", "replace")
        # SSE: take the first data event that answers *this* request id; anything
        # without an id is a server-initiated notification and is dropped.
        wanted = payload.get("id")
        stray = None
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                stray = data
                continue
            if not isinstance(obj, dict):
                stray = data
                continue
            if obj.get("id") == wanted or (wanted is None and ("result" in obj or "error" in obj)):
                return status, data
            log("dropped server notification: %s" % obj.get("method"))
        return status, stray or ""


def main():
    global protocol_version, session_id
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            log("ignoring non-JSON stdin line: %.120s" % line)
            continue
        if not isinstance(msg, dict) or "method" not in msg:
            continue

        method = msg.get("method")
        msg_id = msg.get("id")
        status, body = post(msg)

        if method == "initialize" and 200 <= status < 300:
            note_protocol(body)

        # Tabby invalidates its session when the server restarts, and every request
        # after that dies with 400 "Session not found" — re-handshake once instead of
        # staying bricked until the client respawned this bridge.
        if status == 400 and method != "initialize" and "Session not found" in body:
            log("session lost, re-initializing")
            session_id = None
            reset = {
                "jsonrpc": "2.0",
                "id": -1,
                "method": "initialize",
                "params": {
                    "protocolVersion": protocol_version or "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "qoder-stdio-bridge", "version": "1"},
                },
            }
            rs, rb = post(reset)
            if 200 <= rs < 300:
                note_protocol(rb)
                post({"jsonrpc": "2.0", "method": "notifications/initialized"})
                status, body = post(msg)

        if status in (202, 204) or not body:
            if msg_id is not None:
                rpc_error(msg_id, -32000, "tabby returned HTTP %s with an empty body" % status)
            continue
        if status == 401:
            rpc_error(msg_id, -32002, "tabby rejected the bearer token (401): %s" % body[:200])
            continue
        if status == 0:
            rpc_error(msg_id, -32000, "cannot reach tabby at %s: %s" % (URL, body[:200]))
            continue
        if not (200 <= status < 300):
            rpc_error(msg_id, -32000, "tabby HTTP %s: %s" % (status, body[:200]))
            continue
        emit(body)


def note_protocol(body):
    global protocol_version
    try:
        protocol_version = json.loads(body)["result"]["protocolVersion"]
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
