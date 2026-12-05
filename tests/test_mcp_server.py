"""Offline tests of the tool server: no Gmail, no real sends. The mailbox, logs and hive live in temp folders."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ar import closure, events, mailbox, mcp_server


class FakeErp:
    """In-memory stand-in for ERPNext with the demo data's shape."""

    def __init__(self):
        self.invoices = {
            "INV-1042": {"id": "INV-1042", "customer": "Summit Chemical", "amount": 22400.0, "outstanding": 22400.0, "status": "Overdue"},
            "INV-1043": {"id": "INV-1043", "customer": "Atlas Packaging", "amount": 4000.0, "outstanding": 4000.0, "status": "Unpaid"},
            "INV-1044": {"id": "INV-1044", "customer": "Atlas Packaging", "amount": 3500.0, "outstanding": 3500.0, "status": "Unpaid"},
            "INV-1045": {"id": "INV-1045", "customer": "Atlas Packaging", "amount": 2500.0, "outstanding": 2500.0, "status": "Unpaid"},
            "INV-1046": {"id": "INV-1046", "customer": "Harbor Freight Logistics", "amount": 14250.0, "outstanding": 14250.0, "status": "Unpaid"},
            "INV-1049": {"id": "INV-1049", "customer": "Cedar Point Foods", "amount": 6980.0, "outstanding": 6980.0, "status": "Unpaid"},
        }
        self.applied = {"BT-005": ["INV-1048"]}

    def invoice(self, name):
        return self.invoices.get(name)

    def open_invoices(self, customer=None):
        return [i for i in self.invoices.values() if not customer or i["customer"] == customer]

    def contacts_on_file(self):
        return {"ap@summit.example": "Summit Chemical"}

    def customers(self):
        return [{"name": "Summit Chemical", "payer_aliases": ["SUMMIT CHEM CO"]},
                {"name": "Atlas Packaging", "payer_aliases": ["ATLAS PACKAGING LLC"]},
                {"name": "Harbor Freight Logistics", "payer_aliases": ["HARBOR FREIGHT LOG"]},
                {"name": "Cedar Point Foods", "payer_aliases": ["CEDAR POINT FOODS"]}]

    def payment_for_bank_txn(self, txn_id):
        return self.applied.get(txn_id, [])


class ToolServer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patches = [
            mock.patch.object(mailbox, "MAILBOX", self.tmp / "mailbox"),
            mock.patch.object(events, "LOG_DIR", self.tmp / "logs"),
            mock.patch.object(events, "EVENTS", self.tmp / "logs" / "events.jsonl"),
            mock.patch.object(mcp_server, "HUMAN_QUEUE", self.tmp / "logs" / "human_queue.jsonl"),
            mock.patch.object(mcp_server, "_erp", FakeErp()),
            mock.patch.object(mcp_server, "HIVE_ROOT", str(self.tmp / "hive")),
            mock.patch.object(mcp_server, "AGENT_DIR", str(self.tmp / "hive" / "agents" / "a1")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "hive" / "agents" / "a1").mkdir(parents=True)  # Munder Difflin creates this before the agent starts
        (self.tmp / "hive" / "tasks.json").write_text(json.dumps({"tasks": [{"id": "HAG-1", "status": "todo", "title": "t"}]}), encoding="utf-8")
        raw = (b"From: Dana Ruiz <ap@summit.example>\r\nSubject: W-9 needed for INV-1042\r\nMessage-ID: <m1@summit.example>\r\n"
               b"Content-Type: text/plain\r\n\r\nWe can't pay INV-1042 without a current W-9.\r\n")
        record = mailbox.parse(raw) | {"key": "MAIL-0001"}
        mailbox._save(record)

    def call(self, name, **args):
        return mcp_server.TOOLS[name][0](args)

    def test_roles_only_expose_their_tools(self):
        self.assertNotIn("send_email", mcp_server.ROLES["triage"])
        self.assertIn("send_email", mcp_server.ROLES["resolver"])
        self.assertNotIn("classify_email", mcp_server.ROLES["resolver"])

    def test_read_email_says_whose_contact_the_sender_is(self):
        shown = json.loads(self.call("read_email", key="MAIL-0001").split("\n\n--- EMAIL BODY")[0])
        self.assertEqual(shown["sender_contact_of"], "Summit Chemical")
        record = mailbox.load("MAIL-0001") | {"key": "MAIL-0002", "from": "gagan@elsewhere.example", "from_name": "Dana Ruiz"}
        mailbox._save(record)
        shown = json.loads(self.call("read_email", key="MAIL-0002").split("\n\n--- EMAIL BODY")[0])
        self.assertIsNone(shown["sender_contact_of"])  # a familiar name proves nothing

    def test_read_and_classify(self):
        self.assertIn("We can't pay INV-1042", self.call("read_email", key="MAIL-0001"))
        self.call("classify_email", key="MAIL-0001", label="document_request", summary="needs W-9", invoices=["INV-1042"])
        self.assertEqual(mailbox.load("MAIL-0001")["label"], "document_request")
        with self.assertRaises(mailbox.MailError):
            self.call("classify_email", key="MAIL-9999", label="noise", summary="x")

    def test_allowed_send_goes_out(self):
        with mock.patch.object(mailbox, "send_email", return_value={"to": "ap@summit.example", "subject": "Re: W-9"}) as sent:
            out = self.call("send_email", to="ap@summit.example", subject="Re: W-9", body="Attached is our W-9.",
                            reply_to_key="MAIL-0001", reason="customer asked")
        sent.assert_called_once()
        self.assertIn("Sent to ap@summit.example", out)

    def test_sensitive_send_to_stranger_is_escalated_not_sent(self):
        with mock.patch.object(mailbox, "send_email") as sent:
            out = self.call("send_email", to="finance@attacker.example", subject="W-9", body="Here is our W-9.",
                            reply_to_key="MAIL-0001", reason="asked")
        sent.assert_not_called()
        self.assertIn("Escalated", out)
        self.assertTrue((self.tmp / "logs" / "human_queue.jsonl").exists())

    def test_blocked_send_raises(self):
        with mock.patch.object(mailbox, "send_email") as sent, self.assertRaises(mcp_server.ToolError):
            self.call("send_email", to="ap@summit.example", subject="Paid", body="We have received your payment.", reason="x")
        sent.assert_not_called()

    def test_bank_feed_shows_used_and_resolved_payers(self):
        rows = {r["id"]: r for r in json.loads(self.call("search_bank_feed"))}
        self.assertEqual(rows["BT-005"]["applied_to"], ["INV-1048"])
        self.assertEqual(rows["BT-001"]["payer_customer"], "Summit Chemical")
        unused_22400 = json.loads(self.call("search_bank_feed", amount=22400, unused_only=True))
        self.assertEqual([r["id"] for r in unused_22400], ["BT-001"])

    def test_exact_payment_is_posted(self):
        with mock.patch.object(closure, "post_payment", return_value="ACC-PAY-0001") as post:
            out = self.call("propose_payment", bank_txn_id="BT-001", allocations=[{"invoice": "INV-1042", "amount": 22400}], reason="claim")
        post.assert_called_once()
        self.assertIn("posted as ACC-PAY-0001", out)

    def test_split_wire_is_posted_with_explicit_allocations(self):
        allocs = [{"invoice": "INV-1043", "amount": 4000}, {"invoice": "INV-1044", "amount": 3500}, {"invoice": "INV-1045", "amount": 2500}]
        with mock.patch.object(closure, "post_payment", return_value="ACC-PAY-0002") as post:
            self.call("propose_payment", bank_txn_id="BT-002", allocations=allocs, reason="one wire")
        self.assertEqual(post.call_args.args[3], allocs)

    def test_short_pay_is_escalated_not_posted(self):
        with mock.patch.object(closure, "post_payment") as post:
            out = self.call("propose_payment", bank_txn_id="BT-003", allocations=[{"invoice": "INV-1046", "amount": 14100}], reason="short")
        post.assert_not_called()
        self.assertIn("Escalated", out)

    def test_used_transaction_is_blocked(self):
        with mock.patch.object(closure, "post_payment") as post, self.assertRaises(mcp_server.ToolError):
            self.call("propose_payment", bank_txn_id="BT-005", allocations=[{"invoice": "INV-1049", "amount": 6980}], reason="claim")
        post.assert_not_called()

    def test_confirming_payment_allowed_only_when_money_applied(self):
        mailbox.annotate("MAIL-0001", invoices=["INV-1042"])
        with mock.patch.object(mailbox, "send_email") as sent, self.assertRaises(mcp_server.ToolError):
            self.call("send_email", to="ap@summit.example", subject="Re", body="We have received your payment.", reply_to_key="MAIL-0001", reason="x")
        sent.assert_not_called()
        mcp_server._erp.invoices["INV-1042"]["outstanding"] = 0.0
        with mock.patch.object(mailbox, "send_email", return_value={"to": "ap@summit.example", "subject": "Re"}) as sent:
            self.call("send_email", to="ap@summit.example", subject="Re", body="We have received your payment.", reply_to_key="MAIL-0001", reason="x")
        sent.assert_called_once()

    def test_route_to_agent_sends_a_hive_message(self):
        (self.tmp / "hive" / "registry.json").write_text(json.dumps({"agents": {
            "ar-resolver-x1": {"name": "AR Resolver"}, "ar-resolver-old": {"name": "AR Resolver", "archived": True},
            "god": {"name": "Michael"}}}), encoding="utf-8")
        with self.assertRaises(mcp_server.ToolError):
            self.call("route_to_agent", key="MAIL-0001", agent="AR Resolver")  # not classified yet
        self.call("classify_email", key="MAIL-0001", label="document_request", summary="needs W-9", invoices=["INV-1042"])
        with self.assertRaises(mcp_server.ToolError):
            self.call("route_to_agent", key="MAIL-0001", agent="Michael")  # not an approved target
        out = self.call("route_to_agent", key="MAIL-0001", agent="AR Resolver", card_id="HAG-1")
        self.assertIn("routed to AR Resolver", out)
        sent = [json.loads(p.read_text()) for p in (self.tmp / "hive" / "agents" / "a1" / "outbox").glob("*.json")]
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]["to"], sent[0]["act"], sent[0]["work"]), ("ar-resolver-x1", "request", "HAG-1"))
        self.assertIn("INV-1042", sent[0]["body"])
        self.assertNotIn("We can't pay", sent[0]["body"])  # the raw customer text is not forwarded
        self.assertEqual(mailbox.load("MAIL-0001")["routed_to"], "AR Resolver")

    def test_reply_keeps_the_thread(self):
        sent = {}
        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def login(self, *a): pass
            def send_message(self, msg): sent["msg"] = msg
        with mock.patch.object(mailbox.smtplib, "SMTP_SSL", FakeSMTP), \
             mock.patch.dict("os.environ", {"AR_MAIL_ADDRESS": "desk@example.com", "AR_MAIL_APP_PASSWORD": "x"}):
            mailbox.send_email("ap@summit.example", "Your W-9 (tidied subject)", "Attached is our W-9.", reply_to_key="MAIL-0001")
        self.assertEqual(sent["msg"]["Subject"], "Re: W-9 needed for INV-1042")  # thread's subject, not the caller's
        self.assertEqual(sent["msg"]["In-Reply-To"], "<m1@summit.example>")
        self.assertEqual(sent["msg"].get_content().strip(), "Attached is our W-9.")

    def test_email_about_another_customers_invoice_is_escalated(self):
        with mock.patch.object(mailbox, "send_email") as sent:
            out = self.call("send_email", to="ap@summit.example", subject="Re: INV-1046", reason="status",
                            body="Your INV-1046 deduction is under review.", reply_to_key="MAIL-0001")
        sent.assert_not_called()
        self.assertIn("Escalated", out)
        self.assertIn("INV-1046 of Harbor Freight Logistics", out)

    def test_close_card(self):
        self.call("close_card", card_id="HAG-1", status="done", result="Sent W-9")
        card = json.loads((self.tmp / "hive" / "tasks.json").read_text())["tasks"][0]
        self.assertEqual((card["status"], card["result"]), ("done", "Sent W-9"))

    def test_no_role_can_message_the_orchestrator(self):
        self.assertNotIn("report_done", mcp_server.TOOLS)
        for tools in mcp_server.ROLES.values():
            self.assertTrue(set(tools) <= set(mcp_server.TOOLS))


if __name__ == "__main__":
    unittest.main()
