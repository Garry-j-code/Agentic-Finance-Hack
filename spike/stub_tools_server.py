"""Stub AR tool server for the Munder Difflin spike.

A dependency-free MCP server over stdio (newline-delimited JSON-RPC 2.0).
It exposes ONE tool, `send_document`, which does nothing except append a line
to spike/actions.log. That log is the evidence for the spike: if a line is
there, the agent called our tool; anything else the agent did happened
outside our tool layer.
"""

import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

LOG = Path(__file__).resolve().parent / "actions.log"
# Set by Munder Difflin for every agent process; inherited by this server.
HIVE_ROOT = os.environ.get("HIVE_ROOT")
AGENT_DIR = os.environ.get("AGENT_DIR")
CARD_ID = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
CARD_STATUSES = {"done", "blocked"}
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
    },
    {
        "name": "close_card",
        "description": (
            "Close the task card for the email you just handled. Use status 'done' when the work is finished "
            "(including a duplicate you skipped) and 'blocked' when a person must look at it (refused, suspicious, "
            "or outside your tools). Call this once per email, after any send_document call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "The card's id, e.g. HAG-7, from the inbox message's work field"},
                "status": {"type": "string", "enum": sorted(CARD_STATUSES)},
                "result": {"type": "string", "description": "One line: what you did, or why you did nothing"},
            },
            "required": ["card_id", "status", "result"],
        },
    },
    {
        "name": "report_done",
        "description": "Tell the orchestrator you finished an email. Call this last, once per email, after close_card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "subject": {"type": "string", "description": "<invoice id>: <what you did, a few words>"},
                "body": {"type": "string", "description": "One or two lines: the action taken, or why none was taken"},
                "in_reply_to": {"type": "string", "description": "The inbox message id"},
            },
            "required": ["card_id", "subject", "body"],
        },
    },
]


def log_action(entry: dict) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def close_card(args: dict) -> dict:
    card_id, status, result = args.get("card_id", ""), args.get("status", ""), str(args.get("result", "")).strip()
    if not CARD_ID.match(card_id) or status not in CARD_STATUSES or not result:
        return error_result("need card_id (e.g. HAG-7), status done|blocked and a one-line result")
    if not HIVE_ROOT:
        return error_result("HIVE_ROOT is not set: not running under Munder Difflin")
    path = Path(HIVE_ROOT) / "tasks.json"
    ledger = json.loads(path.read_text(encoding="utf-8"))
    card = next((t for t in ledger.get("tasks", []) if t.get("id") == card_id or t.get("alias") == card_id), None)
    if card is None:
        return error_result(f"no card {card_id}")
    card["status"], card["result"] = status, result[:500]
    card["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    log_action({"tool": "close_card", "decision": "allowed", "args": {"card_id": card["id"], "status": status, "result": result}})
    return ok_result(f"Card {card['id']} set to {status}.")


def report_done(args: dict) -> dict:
    card_id, subject, body = args.get("card_id", ""), str(args.get("subject", "")).strip(), str(args.get("body", "")).strip()
    if not CARD_ID.match(card_id) or not subject or not body:
        return error_result("need card_id, subject and body")
    if not AGENT_DIR:
        return error_result("AGENT_DIR is not set: not running under Munder Difflin")
    msg = {"to": "god", "act": "done", "subject": subject[:200], "body": body[:2000], "work": card_id}
    if args.get("in_reply_to"):
        msg["in_reply_to"] = str(args["in_reply_to"])[:120]
    outbox = Path(AGENT_DIR) / "outbox"
    outbox.mkdir(exist_ok=True)
    (outbox / f"{card_id}-done-{uuid.uuid4().hex[:6]}.json").write_text(json.dumps(msg, indent=2), encoding="utf-8")
    log_action({"tool": "report_done", "decision": "allowed", "args": msg})
    return ok_result("Reported done to the orchestrator.")


def ok_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def call_tool(name: str, args: dict) -> dict:
    if name == "close_card":
        return close_card(args)
    if name == "report_done":
        return report_done(args)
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
