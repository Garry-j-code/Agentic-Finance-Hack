"""A person's decision on an item in the human queue, made from the dashboard.

Two kinds of item:
  - an action the policy escalated (apply_payment, send_email, update_invoice): approve carries it out
    through closure or the mailbox, after checking the policy again on fresh facts. A person's approval
    overrides "escalate" but never "block". An approved payment is followed by a confirmation email to
    the customer (itself policy-checked) and an updated invoice blocker.
  - an agent's own escalation (agent_escalation): approve marks it handled, reject dismisses it. Nothing
    is carried out; the note records what the person did.
Every decision is saved on the queue item in MongoDB and logged as a human_decision event.
"""

from datetime import datetime, timezone

from . import closure, events, mailbox, policy, store

EXECUTABLE = {"apply_payment", "send_email", "update_invoice"}


class DecisionError(Exception):
    pass


def _facts(action: dict) -> dict:
    """The same facts the tool server gathers for this action, fetched fresh."""
    from . import mcp_server as s

    kind = action.get("type")
    if kind == "send_email":
        source = mailbox.load(action.get("reply_to_key") or "") if action.get("reply_to_key") else None
        return {"contacts": s.contacts_on_file(), "source_email": source, "payment_verified": s.payment_verified(source),
                "invoice_customers": s.invoice_customers(f"{action.get('subject', '')}\n{action.get('body', '')}", source)}
    if kind == "apply_payment":
        txn = next((r for r in s.bank_feed() if r["id"] == action.get("bank_txn_id")), None)
        invoices = {}
        for a in action.get("allocations") or []:
            inv = s.erp().invoice(a["invoice"])
            if inv:
                invoices[a["invoice"]] = {"customer": inv["customer"], "outstanding": inv["outstanding"], "status": inv["status"]}
        return {"bank_txn": txn and {**txn, "applied_to": ", ".join(txn["applied_to"]) if txn["applied_to"] else None},
                "invoices": invoices, "payer_customer": txn and txn["payer_customer"]}
    if kind == "update_invoice":
        inv = s.erp().invoice(action.get("invoice", ""))
        return {"invoices": {action["invoice"]: {"customer": inv["customer"], "outstanding": inv["outstanding"],
                                                 "status": inv["status"]}} if inv else {}}
    return {}


def _email_key_for(action: dict) -> str | None:
    """The customer email an action answers: its own key, else the latest saved email about its invoices."""
    if action.get("key"):
        return action["key"]
    invoices = {a["invoice"].upper() for a in action.get("allocations") or []} | ({action["invoice"].upper()} if action.get("invoice") else set())
    matches = []
    for path in mailbox.MAILBOX.glob("MAIL-*.json"):
        import json
        rec = json.loads(path.read_text(encoding="utf-8"))
        if invoices & {i.upper() for i in rec.get("invoices") or []} and not rec.get("suspicious"):
            matches.append(rec["key"])
    return max(matches) if matches else None


def _queue_held(action: dict, decision: policy.Decision, note: str) -> str:
    import uuid
    item = {"id": f"HQ-{uuid.uuid4().hex[:6]}", "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "agent": "dashboard", "action": action, "reasons": decision.reasons, "note": note}
    store.put_escalation(item)
    return item["id"]


def _notify_payment_applied(action: dict, payment_entry: str, facts: dict) -> str:
    """After a person-approved payment is posted: tell the customer, through the policy, and update each
    invoice's blocker. Returns a short description of what happened."""
    from . import mcp_server as s

    key = _email_key_for(action)
    record = mailbox.load(key) if key else None
    if not record:
        return "no customer email found to reply to"
    txn = facts["bank_txn"]
    lines = []
    for a in action["allocations"]:
        inv = s.erp().invoice(a["invoice"])
        remaining = inv["outstanding"] if inv else None
        lines.append(f"- {a['invoice']}: {a['amount']:,.2f} applied" +
                     (f", remaining balance {remaining:,.2f}" if remaining is not None else ""))
    body = (f"Hello,\n\nFollowing our review, we have applied your payment of {float(txn['amount']):,.2f} "
            f"received on {txn['date']} as follows:\n\n" + "\n".join(lines) +
            "\n\nThank you for your patience.\n\nNorthstar Supply Co. Accounts Receivable")
    send = {"type": "send_email", "to": record["from"], "subject": mailbox.reply_subject(record), "body": body,
            "reply_to_key": key, "reason": f"confirm person-approved payment {payment_entry}"}
    check = policy.check(send, _facts(send))
    events.log("policy_decision", agent="dashboard", action=send, decision=check.to_dict())
    if check.verdict == policy.BLOCK:
        told = "confirmation not sent (blocked: " + "; ".join(check.reasons) + ")"
    elif check.verdict == policy.ESCALATE:
        told = f"confirmation held for a person as {_queue_held(send, check, 'confirmation after an approved payment')}"
    else:
        mailbox.send_email(send["to"], send["subject"], send["body"], key)
        told = f"confirmation sent to {send['to']}"
    for a in action["allocations"]:
        inv = s.erp().invoice(a["invoice"])
        if not inv:
            continue
        blocker = "" if inv["outstanding"] < 0.005 else f"short pay approved by a person ({payment_entry}); {inv['outstanding']:,.2f} remaining"
        upd = {"type": "update_invoice", "invoice": a["invoice"], "fields": {"blocker": blocker}}
        if policy.check(upd, _facts(upd)).allowed:
            closure.update_invoice(s.erp(), a["invoice"], {"blocker": blocker})
    return told


def _carry_out(action: dict, facts: dict) -> str:
    from . import mcp_server as s

    kind = action["type"]
    if kind == "apply_payment":
        customer = next(iter({v["customer"] for v in facts["invoices"].values()}))
        pe = closure.post_payment(s.erp(), facts["bank_txn"], customer, action["allocations"])
        return f"posted {pe}; " + _notify_payment_applied(action, pe, facts)
    if kind == "send_email":
        sent = mailbox.send_email(action["to"], action["subject"], action["body"], action.get("reply_to_key"))
        return f"sent to {sent['to']}"
    if kind == "update_invoice":
        closure.update_invoice(s.erp(), action["invoice"], action["fields"])
        return f"updated {action['invoice']}"
    raise DecisionError(f"cannot carry out {kind!r}")


def decide(item_id: str, verdict: str, note: str = "", person: str = "dashboard") -> dict:
    """Record a person's verdict ('approve' or 'reject') on an open queue item. Returns the updated item."""
    if verdict not in ("approve", "reject"):
        raise DecisionError("verdict must be approve or reject")
    d = store.db()
    if d is None:
        raise DecisionError("MongoDB is not reachable")
    item = d.human_queue.find_one({"id": item_id}, {"_id": 0})
    if item is None:
        raise DecisionError(f"no queue item {item_id}")
    if item.get("status") != "open":
        raise DecisionError(f"{item_id} is already {item.get('status')}")
    action = item.get("action") or {}
    executable = action.get("type") in EXECUTABLE
    outcome, recheck = "", None
    if verdict == "approve" and executable:
        facts = _facts(action)
        recheck = policy.check(action, facts)
        if recheck.verdict == policy.BLOCK:
            raise DecisionError("the policy blocks this action, so it cannot be approved: " + "; ".join(recheck.reasons))
        outcome = _carry_out(action, facts)
        status = "approved"
    elif verdict == "approve":
        status, outcome = "handled", "marked handled by a person"
    else:
        status, outcome = "rejected", "rejected; nothing carried out" if executable else "dismissed"
    update = {"status": status, "decided_by": person, "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "note": (note or "").strip()[:1000] or item.get("note", ""), "outcome": outcome}
    d.human_queue.update_one({"id": item_id, "status": "open"}, {"$set": update})
    events.log("human_decision", item=item_id, key=action.get("key") or action.get("reply_to_key") or _email_key_for(action), verdict=verdict,
               status=status, outcome=outcome, note=update["note"], action_type=action.get("type"),
               recheck=recheck.to_dict() if recheck else None)
    return {**item, **update}
