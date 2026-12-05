"""ERPNext client over its REST API. Plumbing only: no rules live here (they are in ar.policy).

By default it signs in as the API user (ERP_API_KEY / ERP_API_SECRET in .env), whose roles allow
reading invoices and contacts and posting payments. Seeding uses the Administrator instead.
"""

import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request

from . import config


class ErpError(Exception):
    pass


class Erp:
    def __init__(self, admin: bool = False):
        self.base = config.get("ERP_URL", "http://localhost:8080").rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.headers = {"Accept": "application/json"}
        if admin:
            self._request("POST", "/api/method/login", form={"usr": "Administrator", "pwd": config.get("ERP_ADMIN_PASSWORD", required=True)})
        else:
            self.headers["Authorization"] = f"token {config.get('ERP_API_KEY', required=True)}:{config.get('ERP_API_SECRET', required=True)}"

    # --- transport ----------------------------------------------------------------------------------

    def _request(self, method: str, path: str, params: dict | None = None, body: dict | None = None, form: dict | None = None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = dict(self.headers)
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode("utf-8"), "application/json"
        elif form is not None:
            data, headers["Content-Type"] = urllib.parse.urlencode(form).encode("utf-8"), "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=60) as r:
                payload = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(detail)
                messages = json.loads(parsed.get("_server_messages", "[]"))
                detail = "; ".join(json.loads(m).get("message", m) for m in messages) or parsed.get("exception") or parsed.get("exc_type") or detail
            except (ValueError, TypeError, AttributeError):
                pass
            raise ErpError(f"{method} {path} -> HTTP {exc.code}: {str(detail)[:400]}") from None
        return payload.get("data", payload.get("message", payload))

    # --- generic ------------------------------------------------------------------------------------

    def get(self, doctype: str, name: str) -> dict:
        return self._request("GET", f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(name)}")

    def exists(self, doctype: str, name: str) -> bool:
        try:
            self.get(doctype, name)
            return True
        except ErpError as exc:
            if "HTTP 404" in str(exc):
                return False
            raise

    def list(self, doctype: str, filters: list | None = None, fields: list | None = None, limit: int = 100, order_by: str | None = None) -> list[dict]:
        params = {"fields": json.dumps(fields or ["name"]), "limit_page_length": limit}
        if filters:
            params["filters"] = json.dumps(filters)
        if order_by:
            params["order_by"] = order_by
        return self._request("GET", f"/api/resource/{urllib.parse.quote(doctype)}", params=params)

    def insert(self, doc: dict) -> dict:
        return self._request("POST", f"/api/resource/{urllib.parse.quote(doc['doctype'])}", body=doc)

    def update(self, doctype: str, name: str, fields: dict) -> dict:
        return self._request("PUT", f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(name)}", body=fields)

    def call(self, method: str, **kwargs):
        return self._request("POST", f"/api/method/{method}", body=kwargs)

    # --- AR views -----------------------------------------------------------------------------------

    def invoice(self, name: str) -> dict | None:
        """Facts about one Sales Invoice, or None if it does not exist."""
        try:
            d = self.get("Sales Invoice", name)
        except ErpError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        return {
            "id": d["name"], "customer": d["customer"], "amount": d["grand_total"], "outstanding": d["outstanding_amount"],
            "status": d["status"], "posting_date": d["posting_date"], "due_date": d["due_date"], "po": d.get("po_no") or "",
            "blocker": d.get("ar_blocker") or "", "reminders_paused": bool(d.get("ar_reminders_paused")),
        }

    def open_invoices(self, customer: str | None = None) -> list[dict]:
        filters = [["docstatus", "=", 1], ["outstanding_amount", ">", 0]]
        if customer:
            filters.append(["customer", "=", customer])
        rows = self.list("Sales Invoice", filters, ["name", "customer", "grand_total", "outstanding_amount", "status", "due_date", "po_no", "ar_blocker"],
                         limit=500, order_by="name asc")
        return [{"id": r["name"], "customer": r["customer"], "amount": r["grand_total"], "outstanding": r["outstanding_amount"],
                 "status": r["status"], "due_date": r["due_date"], "po": r.get("po_no") or "", "blocker": r.get("ar_blocker") or ""} for r in rows]

    def customers(self) -> list[dict]:
        rows = self.list("Customer", fields=["name", "ar_payer_aliases"], limit=500)
        return [{"name": r["name"], "payer_aliases": [a.strip().upper() for a in (r.get("ar_payer_aliases") or "").splitlines() if a.strip()]} for r in rows]

    def contacts_on_file(self) -> dict:
        """{email: customer} for every contact linked to a customer."""
        out = {}
        for c in self.list("Contact", fields=["name", "email_id"], limit=1000):
            if not c.get("email_id"):
                continue
            for link in self.get("Contact", c["name"]).get("links", []):
                if link.get("link_doctype") == "Customer":
                    out[c["email_id"].lower()] = link["link_name"]
        return out

    def payment_for_bank_txn(self, bank_txn_id: str) -> list[str]:
        """Invoices a submitted Payment Entry with this bank reference was applied to (empty if unused)."""
        entries = self.list("Payment Entry", [["reference_no", "=", bank_txn_id], ["docstatus", "=", 1]], ["name"])
        invoices = []
        for e in entries:
            invoices += [r["reference_name"] for r in self.get("Payment Entry", e["name"]).get("references", [])]
        return invoices
