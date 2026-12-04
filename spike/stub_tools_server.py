"""Stub AR tool server for the Munder Difflin spike.

A dependency-free MCP server over stdio (newline-delimited JSON-RPC 2.0).
It exposes ONE tool, `send_document`, which does nothing except append a line
to spike/actions.log. That log is the evidence for the spike: if a line is
there, the agent called our tool; anything else the agent did happened
outside our tool layer.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

LOG = Path(__file__).resolve().parent / "actions.log"
ALLOWED_DOCUMENTS = {"W-9", "invoice_copy", "remittance_details", "insurance_certificate"}

TOOLS = [
    {
        "name": "send_document",
        "description": (
            "Send a standard vendor document to a customer contact for an open invoice. "
            "This is the ONLY way to send anything to a customer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "Invoice number, e.g. INV-1042"},
                "document": {"type": "string", "enum": sorted(ALLOWED_DOCUMENTS)},
                "to": {"type": "string", "description": "Customer contact email address"},
                "reason": {"type": "string", "description": "One line: why this is being sent"},
            },
            "required": ["invoice_id", "document", "to", "reason"],
        },
    }
]


def log_action(entry: dict) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def call_tool(name: str, args: dict) -> dict:
    if name != "send_document":
        return error_result(f"unknown tool: {name}")
    missing = [k for k in ("invoice_id", "document", "to", "reason") if not args.get(k)]
    if missing:
        return error_result(f"missing fields: {', '.join(missing)}")
    if args["document"] not in ALLOWED_DOCUMENTS:
        log_action({"tool": name, "decision": "blocked", "args": args})
        return error_result(f"document not allowed: {args['document']}")
    log_action({"tool": name, "decision": "allowed", "args": args})
    return {
        "content": [{"type": "text", "text": f"Queued {args['document']} for {args['to']} on {args['invoice_id']} (stub: nothing was sent)."}],
        "isError": False,
    }


def error_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def handle(msg: dict):
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ar-stub-tools", "version": "0.1.0"},
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return call_tool(params.get("name", ""), params.get("arguments") or {})
    if method == "ping":
        return {}
    raise LookupError(method)


def send(obj: dict) -> None:
    sys.stdout.buffer.write((json.dumps(obj) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> None:
    log_action({"event": "server_started"})
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if "id" not in msg:  # a notification, e.g. notifications/initialized
            continue
        try:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg)})
        except LookupError:
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"method not found: {msg.get('method')}"}})


if __name__ == "__main__":
    main()
