"""Load the demo data into ERPNext. Safe to run again: anything that already exists is skipped.

  python -m ar.seed

Reads data/customers.local.json (real contact addresses, gitignored), data/invoices.json and
data/bank_feed.csv. Signs in as Administrator (ERP_ADMIN_PASSWORD in .env). A few one-time settings
(the INV- numbering series, the payer-aliases field on Customer) need ERPNext's bench tool inside its
container: set DOCKER and ERP_CONTAINER in .env if yours differ from the defaults.
"""

import csv
import json
import shutil
import subprocess

from . import config
from .erp import Erp, ErpError

DATA = config.ROOT / "data"
ITEM = "AR-SUPPLIES"
SERIES = "INV-.####"


def _docker() -> str:
    return config.get("DOCKER") or shutil.which("docker") or r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"


def bench(*args: str) -> str:
    container = config.get("ERP_CONTAINER", "erpnext-backend-1")
    site = config.get("ERP_SITE", "frontend")
    r = subprocess.run([_docker(), "exec", container, "bench", "--site", site, *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"bench {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[-500:]}")
    return r.stdout


def one_time_settings(erp: Erp, first_number: int) -> None:
    bench("execute", "frappe.custom.doctype.custom_field.custom_field.create_custom_fields", "--kwargs", json.dumps({"custom_fields": {
        "Customer": [{"fieldname": "ar_payer_aliases", "label": "AR Payer Aliases", "fieldtype": "Small Text", "insert_after": "customer_name",
                      "description": "Names this customer's payments arrive under in the bank feed, one per line"}]}}))
    meta = erp.call("frappe.desk.form.load.getdoctype", doctype="Sales Invoice")
    field = next(f for f in meta["docs"][0]["fields"] if f["fieldname"] == "naming_series")
    options = [o for o in (field.get("options") or "").split("\n") if o]
    if SERIES not in options:
        bench("execute", "frappe.custom.doctype.property_setter.property_setter.make_property_setter", "--kwargs", json.dumps({
            "doctype": "Sales Invoice", "fieldname": "naming_series", "property": "options",
            "value": "\n".join(options + [SERIES]), "property_type": "Text"}))
    if not erp.exists("Sales Invoice", f"INV-{first_number}"):
        bench("execute", "frappe.db.sql", "--args", json.dumps([
            f"insert into `tabSeries` (name, current) values ('INV-', {first_number - 1}) "
            f"on duplicate key update current = greatest(current, {first_number - 1})"]))


def leaf(erp: Erp, doctype: str, prefer: str) -> str:
    rows = erp.list(doctype, [["is_group", "=", 0]], ["name"], limit=50)
    names = [r["name"] for r in rows]
    if not names:
        raise SystemExit(f"no {doctype} to use; finish ERPNext setup first")
    return prefer if prefer in names else names[0]


def main() -> None:
    erp = Erp(admin=True)
    customers = json.loads((DATA / "customers.local.json").read_text(encoding="utf-8"))["customers"]
    invoices = json.loads((DATA / "invoices.json").read_text(encoding="utf-8"))["invoices"]
    bank = {r["id"]: r for r in csv.DictReader((DATA / "bank_feed.csv").open(encoding="utf-8"))}

    company = erp.list("Company", fields=["name", "default_receivable_account", "default_income_account", "default_cash_account", "default_bank_account", "abbr"])[0]
    one_time_settings(erp, int(invoices[0]["id"].split("-")[1]))
    group = leaf(erp, "Customer Group", "Commercial")
    territory = leaf(erp, "Territory", "United States")

    if not erp.exists("Item", ITEM):
        erp.insert({"doctype": "Item", "item_code": ITEM, "item_name": "Industrial supplies", "item_group": leaf(erp, "Item Group", "Products"),
                    "stock_uom": "Nos", "is_stock_item": 0, "include_item_in_manufacturing": 0})
        print(f"item {ITEM} created")

    for c in customers:
        if not erp.exists("Customer", c["name"]):
            erp.insert({"doctype": "Customer", "customer_name": c["name"], "customer_type": "Company", "customer_group": group,
                        "territory": territory, "ar_payer_aliases": "\n".join(c["payer_aliases"])})
            print(f"customer {c['name']} created")
        for email in c["contacts"]:
            if not erp.list("Contact", [["email_id", "=", email]]):
                erp.insert({"doctype": "Contact", "first_name": "Accounts Payable", "last_name": c["name"],
                            "email_ids": [{"email_id": email, "is_primary": 1}],
                            "links": [{"link_doctype": "Customer", "link_name": c["name"]}]})
                print(f"contact for {c['name']} created")

    for inv in invoices:
        if erp.exists("Sales Invoice", inv["id"]):
            continue
        doc = erp.insert({
            "doctype": "Sales Invoice", "naming_series": SERIES, "customer": inv["customer"], "company": company["name"],
            "set_posting_time": 1, "posting_date": inv["posting_date"], "due_date": inv["due_date"], "po_no": inv["po"],
            "items": [{"item_code": ITEM, "qty": 1, "rate": inv["amount"]}], "docstatus": 1})
        note = "" if doc["name"] == inv["id"] else f" (expected {inv['id']}: numbering series out of step)"
        print(f"invoice {doc['name']} for {inv['customer']} {inv['amount']:.2f} submitted{note}")

        if inv.get("paid_by"):
            txn = bank[inv["paid_by"]]
            if not erp.list("Payment Entry", [["reference_no", "=", txn["id"]], ["docstatus", "=", 1]]):
                receivable = company["default_receivable_account"]
                paid_to = company.get("default_bank_account") or company["default_cash_account"]
                erp.insert({
                    "doctype": "Payment Entry", "payment_type": "Receive", "company": company["name"], "posting_date": txn["date"],
                    "party_type": "Customer", "party": inv["customer"], "paid_from": receivable, "paid_to": paid_to,
                    "paid_amount": float(txn["amount"]), "received_amount": float(txn["amount"]),
                    "reference_no": txn["id"], "reference_date": txn["date"], "remarks": f"Bank feed {txn['id']}: {txn['payer']} {txn['memo']}",
                    "references": [{"reference_doctype": "Sales Invoice", "reference_name": doc["name"], "allocated_amount": float(txn["amount"])}],
                    "docstatus": 1})
                print(f"payment {txn['id']} applied to {doc['name']}")

    print("\nOpen invoices now in ERPNext:")
    for r in Erp().open_invoices():
        print(f"  {r['id']}  {r['customer']:<26} {r['outstanding']:>10,.2f} of {r['amount']:>10,.2f}  due {r['due_date']}")


if __name__ == "__main__":
    try:
        main()
    except ErpError as exc:
        raise SystemExit(f"ERPNext refused: {exc}")
