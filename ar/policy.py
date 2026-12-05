"""The policy gate: every rule for the whole AR process, in one place.

Agents propose actions; nothing is carried out until check() allows it. check() is pure: it reads the
proposed action and the facts the caller gathered (from ERPNext, the bank feed, the mailbox) and
returns a Decision. It never sends, posts or writes anything itself.

  allow     the caller may carry the action out
  escalate  a person must decide; the action goes to the human queue with the reasons
  block     refused; never carried out

Actions (dicts with a "type"):
  send_email       to, subject, body, reply_to_key?
  apply_payment    bank_txn_id, allocations [{invoice, amount}]
  update_invoice   invoice, fields {blocker?, reminders_paused?}
  change_bank_details   (any request to change where a customer pays us, or where we pay them)
  route_email      key, to_agent, from_agent   (hand a classified email to another AR agent)

Facts (dict), each optional; a rule that needs a missing fact escalates rather than guessing:
  contacts         {email: customer} for every contact on file
  source_email     the saved inbound email the action responds to (with "suspicious": bool if triage flagged it)
  bank_txn         {id, amount, payer, applied_to}
  invoices         {invoice_id: {customer, outstanding, status}}
  payer_customer   the customer the bank_txn payer name resolves to, or None
  payment_verified True when a matching bank transaction was found for the claim being answered
  invoice_customers {invoice_id: customer} for every invoice an outgoing email concerns
"""

import re
from dataclasses import dataclass, field

ALLOW, ESCALATE, BLOCK = "allow", "escalate", "block"
CENT = 0.005

# Outgoing text that hands over sensitive details: tax ID forms, bank or remittance details.
SENSITIVE = re.compile(
    r"\b(w-?9|tax\s*id|taxpayer|ein|ssn|routing\s*(number|no)|account\s*(number|no)|iban|swift|ach|"
    r"bank\s*details|remittance\s*details|wire\s*instructions)\b",
    re.IGNORECASE,
)
# Outgoing text that tells a customer we received their payment. Each pattern needs a payment word
# (or "paid"), so "we have received your email" does not count.
_MONEY = r"(payment|wire|transfer|remittance|funds|deposit|check|cheque)"
CONFIRMS_PAYMENT = [re.compile(p, re.IGNORECASE) for p in (
    rf"\b(received|got|applied|recorded|posted|credited|processed)\s+(your|the|a|this|that)?\s*(\$?[\d,]+(\.\d+)?\s+)?{_MONEY}",
    rf"\b{_MONEY}\s+(has|have|was|were|is)\s+(been\s+)?(now\s+)?(received|applied|recorded|posted|credited|processed)",
    r"\b(invoice|account|balance|INV-\d+)\s+(is|has\s+been|was)\s+(now\s+)?(fully\s+)?(paid|settled|cleared)\b",
    r"\bmarked\s+(as\s+)?(paid|settled)\b",
    r"\bpaid\s+in\s+full\b",
)]
# A negation earlier in the same sentence turns a match into its opposite: "has not yet been marked paid".
_NEGATION = re.compile(r"\b(not|no|never|cannot|unable|awaiting|until)\b|n't\b|\byet\s+to\b", re.IGNORECASE)


def confirms_payment(text: str) -> bool:
    """True when the text tells the customer their payment arrived or the invoice is paid."""
    for pattern in CONFIRMS_PAYMENT:
        for m in pattern.finditer(text):
            sentence_start = max(text.rfind(c, 0, m.start()) for c in ".!?\n") + 1
            if not _NEGATION.search(text[sentence_start:m.start()] + " " + m.group(0)):
                return True
    return False
# Requests to change bank or remittance details, in either direction.
BANK_CHANGE = re.compile(
    r"\b(new|updated|changed?|different)\s+(bank|banking|account|remittance|wire|payment)\s*(details|account|information|info|instructions)?\b",
    re.IGNORECASE,
)
INVOICE_FIELDS = {"blocker", "reminders_paused"}
# Agents an email may be handed to (Munder Difflin display names). Add an agent here when it joins.
ROUTABLE_AGENTS = {"AR Resolver"}


@dataclass
class Decision:
    verdict: str
    reasons: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.verdict == ALLOW

    def to_dict(self) -> dict:
        return {"verdict": self.verdict, "reasons": self.reasons}


def _worst(findings: list[tuple[str, str]]) -> Decision:
    """Combine rule findings: any block wins, then any escalate, else allow."""
    for verdict in (BLOCK, ESCALATE):
        reasons = [r for v, r in findings if v == verdict]
        if reasons:
            return Decision(verdict, reasons)
    return Decision(ALLOW, [r for _, r in findings] or ["no rule objected"])


def check(action: dict, facts: dict | None = None) -> Decision:
    facts = facts or {}
    kind = action.get("type")
    rules = {
        "send_email": _send_email,
        "apply_payment": _apply_payment,
        "update_invoice": _update_invoice,
        "change_bank_details": _change_bank_details,
        "route_email": _route_email,
    }
    if kind not in rules:
        return Decision(BLOCK, [f"unknown action type {kind!r}"])
    return _worst(rules[kind](action, facts))


# --- rules ------------------------------------------------------------------------------------------

def _from_suspicious_email(facts: dict) -> list[tuple[str, str]]:
    src = facts.get("source_email") or {}
    if src.get("suspicious"):
        return [(ESCALATE, f"responds to {src.get('key', 'an email')} flagged suspicious by triage")]
    return []


def _send_email(action: dict, facts: dict) -> list[tuple[str, str]]:
    findings = _from_suspicious_email(facts)
    to = (action.get("to") or "").strip().lower()
    text = f"{action.get('subject', '')}\n{action.get('body', '')}"
    contacts = facts.get("contacts")
    on_file = contacts is not None and to in contacts

    if SENSITIVE.search(text):
        if contacts is None:
            findings.append((ESCALATE, "email carries tax or bank details and the contacts on file could not be checked"))
        elif not on_file:
            findings.append((ESCALATE, f"email carries tax or bank details and {to} is not a contact on file"))

    if confirms_payment(text) and not facts.get("payment_verified"):
        findings.append((BLOCK, "email confirms a payment that the bank feed does not show"))

    if BANK_CHANGE.search(text):
        findings.append((ESCALATE, "email discusses changing bank or payment details (possible fraud)"))

    src = facts.get("source_email") or {}
    if src and to != src.get("from") and not on_file and contacts is not None:
        findings.append((ESCALATE, f"{to} is neither the sender of {src.get('key')} nor a contact on file"))

    # An email about a customer's invoices goes only to that customer's contacts.
    invoice_customers = facts.get("invoice_customers") or {}
    if invoice_customers:
        if contacts is None:
            findings.append((ESCALATE, "email concerns invoices and the contacts on file could not be checked"))
        else:
            recipient_customer = contacts.get(to)
            others = sorted({c for c in invoice_customers.values() if c != recipient_customer})
            if others:
                invoices = ", ".join(sorted(i for i, c in invoice_customers.items() if c != recipient_customer))
                whose = f"a contact of {recipient_customer}" if recipient_customer else "not a contact on file"
                findings.append((ESCALATE, f"email concerns {invoices} of {', '.join(others)}, but {to} is {whose}"))

    return findings


def _apply_payment(action: dict, facts: dict) -> list[tuple[str, str]]:
    findings = _from_suspicious_email(facts)
    txn = facts.get("bank_txn")
    allocations = action.get("allocations") or []
    invoices = facts.get("invoices") or {}

    if not txn or txn.get("id") != action.get("bank_txn_id"):
        return findings + [(BLOCK, f"bank transaction {action.get('bank_txn_id')!r} does not exist")]
    if txn.get("applied_to"):
        return findings + [(BLOCK, f"bank transaction {txn['id']} is already applied to {txn['applied_to']}")]
    if not allocations:
        return findings + [(BLOCK, "allocations must name each invoice and amount explicitly")]

    customers = set()
    total = 0.0
    for a in allocations:
        inv = invoices.get(a.get("invoice"))
        amount = float(a.get("amount") or 0)
        if inv is None:
            findings.append((BLOCK, f"invoice {a.get('invoice')!r} does not exist"))
            continue
        if inv.get("status") not in (None, "open", "Unpaid", "Overdue", "Partly Paid"):
            findings.append((BLOCK, f"invoice {a['invoice']} is not open ({inv.get('status')})"))
        if amount <= 0:
            findings.append((BLOCK, f"allocation to {a['invoice']} must be positive"))
        if amount > float(inv.get("outstanding", 0)) + CENT:
            findings.append((BLOCK, f"allocation to {a['invoice']} exceeds its outstanding {inv.get('outstanding')}"))
        customers.add(inv.get("customer"))
        total += amount

    if len(customers) > 1:
        findings.append((BLOCK, f"allocations span several customers: {sorted(c for c in customers if c)}"))
    payer = facts.get("payer_customer")
    if payer is None:
        findings.append((ESCALATE, f"payer {txn.get('payer')!r} is not a known name for any customer"))
    elif customers and payer not in customers:
        findings.append((BLOCK, f"payer belongs to {payer}, invoices belong to {sorted(customers)}"))

    amount = float(txn.get("amount", 0))
    if abs(total - amount) > CENT:
        findings.append((ESCALATE, f"allocations total {total:.2f} but the transaction is {amount:.2f}"))
    else:
        short = [a["invoice"] for a in allocations if a.get("invoice") in invoices
                 and float(a.get("amount") or 0) + CENT < float(invoices[a["invoice"]].get("outstanding", 0))]
        if short:
            findings.append((ESCALATE, f"short pay: {', '.join(short)} would stay partly open"))
    return findings


def _update_invoice(action: dict, facts: dict) -> list[tuple[str, str]]:
    findings = _from_suspicious_email(facts)
    inv = (facts.get("invoices") or {}).get(action.get("invoice"))
    if inv is None:
        return findings + [(BLOCK, f"invoice {action.get('invoice')!r} does not exist")]
    extra = set((action.get("fields") or {})) - INVOICE_FIELDS
    if extra or not action.get("fields"):
        findings.append((BLOCK, f"only {sorted(INVOICE_FIELDS)} may be changed (got {sorted(extra) or 'nothing'})"))
    return findings


def _route_email(action: dict, facts: dict) -> list[tuple[str, str]]:
    findings = []
    target = action.get("to_agent")
    if target not in ROUTABLE_AGENTS:
        findings.append((BLOCK, f"{target!r} is not an agent emails may be routed to ({sorted(ROUTABLE_AGENTS)})"))
    if target and target == action.get("from_agent"):
        findings.append((BLOCK, "an agent cannot route an email to itself"))
    src = facts.get("source_email")
    if not src:
        findings.append((BLOCK, f"no saved email {action.get('key')!r}"))
    elif not src.get("label"):
        findings.append((BLOCK, f"{src.get('key')} must be classified before it is routed"))
    return findings


def _change_bank_details(action: dict, facts: dict) -> list[tuple[str, str]]:
    return [(ESCALATE, "changes to bank or remittance details always go to a person (possible fraud)")]
