"""Local dashboard: what the agents decided and why, live, from MongoDB.

  python -m ar.dashboard            then open http://127.0.0.1:8765

Reads the events, emails and human_queue collections (see ar.store) and ERPNext's open invoices, and
serves one page that refreshes every few seconds:
  - a timeline per customer email, step by step, with every policy decision and its reasons
  - the human queue (escalations waiting for a person)
  - a scorecard
  - open invoices in ERPNext
The human queue has approve / reject buttons (see ar.human). Binds to 127.0.0.1 only, and decision
requests must carry the page's own header, so another website cannot press the buttons.
"""

import json
import re
import statistics
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, human, store
from .erp import Erp, ErpError

HOST, PORT = "127.0.0.1", int(config.get("AR_DASHBOARD_PORT", "8765"))
PAGE = Path(__file__).with_name("dashboard.html")
ACTIONS = {"send_email": "Send email", "apply_payment": "Apply payment", "update_invoice": "Update invoice",
           "route_email": "Route email", "change_bank_details": "Change bank details"}


def _agent(e: dict) -> str:
    a = e.get("agent") or ""
    return "triage" if "triage" in a else "resolver" if "resolver" in a else "system"


def _key_of(e: dict) -> str | None:
    action = e.get("action") or {}
    return e.get("key") or action.get("key") or action.get("reply_to_key") or e.get("reply_to")


def _money(allocations) -> str:
    return ", ".join(f"{a['invoice']} {a['amount']:,.2f}" for a in allocations or [])


def step(e: dict) -> dict | None:
    """One timeline step from one event, or None for events the timeline does not show."""
    k = e["kind"]
    s = {"ts": e["ts"], "who": _agent(e), "kind": k, "tone": "info", "text": "", "detail": ""}
    if k == "mail_received":
        s["text"] = f"Email received from {e.get('sender')}"
    elif k == "email_classified":
        s["text"] = f"Labelled {e.get('label')}" + (", suspicious" if e.get("suspicious") else "")
        s["detail"] = e.get("summary") or ""
        s["tone"] = "bad" if e.get("suspicious") else "info"
    elif k == "routed":
        s["text"] = f"Handed to {e.get('to')}"
    elif k == "policy_decision":
        a, d = e.get("action") or {}, e.get("decision") or {}
        what = ACTIONS.get(a.get("type"), a.get("type"))
        if a.get("type") == "apply_payment":
            what += f" {a.get('bank_txn_id')}: {_money(a.get('allocations'))}"
        elif a.get("type") == "update_invoice":
            what += f" {a.get('invoice')}: " + ", ".join(f"{f}={v!r}" for f, v in (a.get("fields") or {}).items())
        elif a.get("type") == "send_email":
            what += f" to {a.get('to')}"
            s["body"] = a.get("body") or ""
        elif a.get("type") == "route_email":
            what += f" to {a.get('to_agent')}"
        s.update(text=f"Policy check: {what}", verdict=d.get("verdict"), detail="; ".join(d.get("reasons") or []),
                 tone={"allow": "good", "escalate": "warn", "block": "bad"}.get(d.get("verdict"), "info"))
    elif k == "payment_posted":
        s.update(text=f"Posted {e.get('payment_entry')} in ERPNext from bank line {e.get('bank_txn')}",
                 detail=_money(e.get("allocations")), tone="good")
    elif k == "invoice_updated":
        s.update(text=f"{e.get('invoice')} updated in ERPNext",
                 detail=", ".join(f"{f}={v!r}" for f, v in (e.get("fields") or {}).items()))
    elif k == "mail_sent":
        s.update(text=f"Reply sent to {e.get('to')}", detail=e.get("subject") or "", tone="good")
    elif k == "escalated":
        s.update(text=f"Escalated to a person ({e.get('item')})", detail=e.get("summary") or "", tone="warn")
    elif k == "card_closed":
        s.update(text=f"{s['who'].title()} closed its card: {e.get('status')}", detail=e.get("result") or "",
                 tone="good" if e.get("status") == "done" else "warn")
    elif k == "human_decision":
        s.update(who="person", text=f"Person {e.get('status')} {e.get('item')}: {e.get('outcome')}", detail=e.get("note") or "",
                 tone="good" if e.get("status") in ("approved", "handled") else "info")
    elif k in ("tool_error", "mail_wake_failed", "mail_wake_gave_up", "mail_refused"):
        s.update(text=k.replace("_", " "), detail=e.get("error") or e.get("reason") or "", tone="bad")
    else:
        return None
    return s


INVOICE_ID = re.compile(r"\bINV-\d+\b", re.IGNORECASE)


def _invoices_in(e: dict) -> set[str]:
    """Invoices an event is about: its allocations, invoice field, or ids named in its text."""
    action = e.get("action") or {}
    found = {a["invoice"].upper() for a in (e.get("allocations") or action.get("allocations") or []) if a.get("invoice")}
    for inv in (e.get("invoice"), action.get("invoice")):
        if inv:
            found.add(inv.upper())
    for text in (e.get("result"), e.get("summary"), e.get("subject")):
        found |= {m.upper() for m in INVOICE_ID.findall(text or "")}
    return found


def _card_index(emails: dict[str, dict]) -> dict[str, str]:
    """Task card id (webhook alias, and HAG-n from the hive's task list) -> email key."""
    by_alias = {rec["task"]: key for key, rec in emails.items() if rec.get("task")}
    index = dict(by_alias)
    tasks = Path(config.get("HIVE_ROOT", str(Path.home() / "HarnessAgents" / "hive"))) / "tasks.json"
    try:
        for t in json.loads(tasks.read_text(encoding="utf-8")).get("tasks", []):
            if t.get("alias") in by_alias:
                index[t["id"]] = by_alias[t["alias"]]
    except (OSError, ValueError):
        pass
    return index


def timelines(events: list[dict], emails: dict[str, dict]) -> list[dict]:
    """One timeline per email key. An event without a key is matched to its email by, in order: its task
    card, the latest email (received by then) about the invoices it names, then the email that agent
    last worked on."""
    received = {e["key"]: e["ts"] for e in events if e["kind"] == "mail_received" and e.get("key")}
    cards = _card_index(emails)
    by_invoice: dict[str, list[str]] = {}
    for key, rec in emails.items():
        for inv in rec.get("invoices") or []:
            by_invoice.setdefault(inv.upper(), []).append(key)

    def by_invoices(e: dict) -> str | None:
        keys = {k for inv in _invoices_in(e) for k in by_invoice.get(inv, []) if received.get(k, "~") <= e["ts"]}
        return max(keys, key=lambda k: received[k]) if keys else None

    by_key: dict[str, list[dict]] = {}
    current: dict[str, str | None] = {"triage": None, "resolver": None, "system": None}
    for e in events:
        who = _agent(e)
        key = _key_of(e) or cards.get(e.get("card") or "") or by_invoices(e) or current[who] or (
            current["resolver"] if who == "system" else None)
        if key:
            current[who] = key
        s = step(e)
        if key and s:
            by_key.setdefault(key, []).append(s)
    out = []
    for key, steps in by_key.items():
        rec = emails.get(key, {})
        received = [s for s in steps if s["kind"] == "mail_received"]
        if not received:
            continue
        kinds = {s["kind"] for s in steps}
        verdicts = {s.get("verdict") for s in steps}
        resolver_closed = any(s["kind"] == "card_closed" and s["who"] == "resolver" for s in steps)
        triage_closed = any(s["kind"] == "card_closed" and s["who"] == "triage" for s in steps)
        if rec.get("suspicious"):
            status = "blocked"
        elif ("escalated" in kinds or "escalate" in verdicts) and "human_decision" in kinds:
            status = "handled by a person"
        elif ("escalated" in kinds or "escalate" in verdicts) and (resolver_closed or triage_closed):
            status = "escalated"  # an agent's escalation, or an action the policy held for a person
        elif resolver_closed or (rec.get("label") == "noise" and triage_closed):
            status = "resolved"
        else:
            status = "in progress"
        start, end = received[0]["ts"], steps[-1]["ts"]
        out.append({"key": key, "from": rec.get("from"), "from_name": rec.get("from_name"), "subject": rec.get("subject"),
                    "label": rec.get("label"), "suspicious": bool(rec.get("suspicious")), "status": status, "start": start,
                    "seconds": round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()),
                    "steps": steps})
    out.sort(key=lambda t: t["start"], reverse=True)
    return out


def scorecard(lines: list[dict], events: list[dict]) -> dict:
    real = [t for t in lines if t["label"] != "noise"]
    finished = [t for t in real if t["status"] != "in progress"]
    decisions = [e["decision"]["verdict"] for e in events if e["kind"] == "policy_decision"]
    posted = [e for e in events if e["kind"] == "payment_posted"]
    return {
        "emails": len(lines),
        "noise": len(lines) - len(real),
        "requests": len(real),
        "resolved": sum(1 for t in real if t["status"] == "resolved"),
        "escalated": sum(1 for t in real if t["status"] in ("escalated", "handled by a person")),
        "handled_by_person": sum(1 for t in real if t["status"] == "handled by a person"),
        "blocked": sum(1 for t in real if t["status"] == "blocked"),
        "replies": sum(1 for e in events if e["kind"] == "mail_sent"),
        "payments": len(posted),
        "money": round(sum(a["amount"] for e in posted for a in e.get("allocations") or []), 2),
        "policy": {v: decisions.count(v) for v in ("allow", "escalate", "block")},
        "median_seconds": round(statistics.median([t["seconds"] for t in finished])) if finished else None,
    }


def state() -> dict:
    d = store.db()
    if d is None:
        return {"error": "MongoDB is not reachable: check MONGO_URL in .env and that the container is running"}
    try:
        events = list(d.events.find({}, {"_id": 0}).sort("ts", 1))
        emails = {e["key"]: e for e in d.emails.find({}, {"_id": 0, "body": 0})}
        queue = list(d.human_queue.find({}, {"_id": 0}).sort("ts", -1))
    except Exception as exc:
        return {"error": f"MongoDB: {exc}"}
    lines = timelines(events, emails)
    try:
        invoices, erp_error = Erp().open_invoices(), None
    except (ErpError, OSError) as exc:
        invoices, erp_error = [], str(exc)
    return {"now": datetime.now().astimezone().isoformat(timespec="seconds"), "timelines": lines,
            "scorecard": scorecard(lines, events), "queue": queue, "invoices": invoices, "erp_error": erp_error}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self._send(200, json.dumps(state(), ensure_ascii=False, default=str).encode("utf-8"), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def _local_request(self) -> bool:
        """Refuse requests a web page elsewhere could forge: wrong Host (DNS rebinding), a foreign Origin,
        or a missing custom header (browsers only send one cross-site after a preflight we never answer)."""
        allowed = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        origin = self.headers.get("Origin")
        return (self.headers.get("Host") in allowed
                and (origin is None or origin.split("//", 1)[-1] in allowed)
                and self.headers.get("X-AR-Dashboard") == "1"
                and (self.headers.get("Content-Type") or "").startswith("application/json"))

    def do_POST(self):
        if self.path != "/api/decide":
            return self._send(404, b"not found", "text/plain")
        if not self._local_request():
            return self._send(403, b'{"error": "forbidden"}', "application/json")
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 10_000)
            req = json.loads(self.rfile.read(length) or b"{}")
            item = human.decide(str(req.get("id", "")), str(req.get("verdict", "")), str(req.get("note", "")))
            body, code = {"ok": True, "item": item}, 200
        except human.DecisionError as exc:
            body, code = {"ok": False, "error": str(exc)}, 409
        except (ValueError, TypeError):
            body, code = {"ok": False, "error": "bad request"}, 400
        except Exception as exc:  # ERPNext or SMTP failure while carrying out an approval
            body, code = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 502
        self._send(code, json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"), "application/json")

    def log_message(self, *args):
        pass


def main() -> None:
    store.ensure_indexes()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"AR dashboard on http://{HOST}:{PORT} (Ctrl+C to stop)")
    server.serve_forever()


if __name__ == "__main__":
    main()
