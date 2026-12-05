"""Closure: the only code that changes ERPNext. Called by the tool server only after ar.policy allowed
the action; it does not decide anything itself."""

from . import events
from .erp import Erp


def post_payment(erp: Erp, txn: dict, customer: str, allocations: list[dict]) -> str:
    """Record a bank transaction as a submitted Payment Entry, allocated explicitly to each invoice
    (never left to ERPNext's first-in, first-out allocation). Returns the Payment Entry name."""
    company = erp.list("Company", fields=["name", "default_receivable_account", "default_cash_account", "default_bank_account"])[0]
    amount = round(float(txn["amount"]), 2)
    doc = erp.insert({
        "doctype": "Payment Entry", "payment_type": "Receive", "company": company["name"], "posting_date": txn["date"],
        "party_type": "Customer", "party": customer,
        "paid_from": company["default_receivable_account"],
        "paid_to": company.get("default_bank_account") or company["default_cash_account"],
        "paid_amount": amount, "received_amount": amount,
        "reference_no": txn["id"], "reference_date": txn["date"],
        "remarks": f"Bank feed {txn['id']}: {txn['payer']} {txn.get('memo', '')}".strip(),
        "references": [{"reference_doctype": "Sales Invoice", "reference_name": a["invoice"], "allocated_amount": round(float(a["amount"]), 2)}
                       for a in allocations],
        "docstatus": 1,
    })
    events.log("payment_posted", payment_entry=doc["name"], bank_txn=txn["id"], customer=customer, allocations=allocations)
    return doc["name"]


def update_invoice(erp: Erp, invoice: str, fields: dict) -> None:
    """Set the AR fields on a submitted invoice: blocker text and reminders paused."""
    mapping = {"blocker": "ar_blocker", "reminders_paused": "ar_reminders_paused"}
    erp.update("Sales Invoice", invoice, {mapping[k]: (int(bool(v)) if k == "reminders_paused" else str(v)) for k, v in fields.items()})
    events.log("invoice_updated", invoice=invoice, fields=fields)
