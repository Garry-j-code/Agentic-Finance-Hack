"""One-time ERPNext setup for the demo. Safe to run again: each step is skipped once done.

  python -m ar.erp_setup

1. First-time setup (company, currency, chart of accounts, fiscal year) instead of the browser wizard.
2. Replace the default admin password with a random one, saved to .env as ERP_ADMIN_PASSWORD.
3. Create the API user our code signs in as (Accounts User and Sales User roles only) and save its
   key and secret to .env as ERP_API_KEY / ERP_API_SECRET.
4. Add the AR fields to Sales Invoice: ar_blocker and ar_reminders_paused.

Runs ERPNext's bench tool inside the backend container (ERP_CONTAINER, default erpnext-backend-1).
Secrets are written to .env only, never printed.
"""

import json
import secrets

from . import config
from .seed import bench

COMPANY = {
    "language": "English", "country": "United States", "timezone": "America/New_York", "currency": "USD",
    "company_name": "Northstar Supply Co.", "company_abbr": "NSC", "chart_of_accounts": "United States - Chart of Accounts",
    "fy_start_date": "2026-01-01", "fy_end_date": "2026-12-31", "setup_demo": 0,
}
API_USER = "ar-agent@northstar.example"


def _json(out: str):
    """bench execute prints its result last: JSON for dicts and lists, plain text for strings and numbers."""
    out = out.strip()
    if not out:
        return None
    brace = min([i for i in (out.find("{"), out.find("[")) if i >= 0], default=-1)
    if brace >= 0:
        return json.loads(out[brace:])
    last = out.splitlines()[-1].strip()
    if last in ("None", "null", ""):
        return None
    try:
        return json.loads(last)
    except ValueError:
        return last


def main() -> None:
    if str(_json(bench("execute", "frappe.db.get_single_value", "--args", json.dumps(["System Settings", "setup_complete"])))) != "1":
        bench("execute", "frappe.desk.page.setup_wizard.setup_wizard.setup_complete", "--kwargs", json.dumps({"args": COMPANY}))
        print(f"1. setup done: {COMPANY['company_name']}, {COMPANY['currency']}, fiscal year {COMPANY['fy_start_date'][:4]}")
    else:
        print("1. setup already done")

    if not config.get("ERP_ADMIN_PASSWORD"):
        password = secrets.token_urlsafe(18)
        bench("set-admin-password", password)
        config.set_in_dotenv("ERP_ADMIN_PASSWORD", password)
        print("2. admin password replaced; saved to .env as ERP_ADMIN_PASSWORD")
    else:
        print("2. admin password already set in .env")

    if not _json(bench("execute", "frappe.db.exists", "--args", json.dumps(["User", API_USER]))):
        bench("execute", "frappe.client.insert", "--kwargs", json.dumps({"doc": {
            "doctype": "User", "email": API_USER, "first_name": "AR Agent", "user_type": "System User", "send_welcome_email": 0,
            "roles": [{"role": "Accounts User"}, {"role": "Sales User"}]}}))
    if not (config.get("ERP_API_KEY") and config.get("ERP_API_SECRET")):
        keys = _json(bench("execute", "frappe.core.doctype.user.user.generate_keys", "--args", json.dumps([API_USER])))
        config.set_in_dotenv("ERP_URL", config.get("ERP_URL", "http://localhost:8080"))
        config.set_in_dotenv("ERP_API_KEY", keys["api_key"])
        config.set_in_dotenv("ERP_API_SECRET", keys["api_secret"])
        print(f"3. API user {API_USER} ready; key and secret saved to .env")
    else:
        print(f"3. API user {API_USER} and key already set in .env")

    bench("execute", "frappe.custom.doctype.custom_field.custom_field.create_custom_fields", "--kwargs", json.dumps({"custom_fields": {
        "Sales Invoice": [
            {"fieldname": "ar_blocker", "label": "AR Blocker", "fieldtype": "Small Text", "insert_after": "due_date", "allow_on_submit": 1,
             "description": "What is stopping this invoice being paid (set and cleared by the AR agents)"},
            {"fieldname": "ar_reminders_paused", "label": "AR Reminders Paused", "fieldtype": "Check", "insert_after": "ar_blocker",
             "allow_on_submit": 1, "default": "0"}]}}))
    print("4. AR fields on Sales Invoice in place")


if __name__ == "__main__":
    main()
