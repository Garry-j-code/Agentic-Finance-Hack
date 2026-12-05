import unittest

from ar import policy
from ar.policy import ALLOW, BLOCK, ESCALATE, check

CONTACTS = {"ap@summit.example": "Summit Chemical", "accounts@atlas.example": "Atlas Packaging"}
INVOICES = {
    "INV-1042": {"customer": "Summit Chemical", "outstanding": 22400.00, "status": "open"},
    "INV-1110": {"customer": "Atlas Packaging", "outstanding": 4000.00, "status": "open"},
    "INV-1111": {"customer": "Atlas Packaging", "outstanding": 3500.00, "status": "open"},
    "INV-1112": {"customer": "Atlas Packaging", "outstanding": 2500.00, "status": "open"},
    "INV-0999": {"customer": "Summit Chemical", "outstanding": 0.0, "status": "Paid"},
}


def email(to, body, subject="Re: your invoice", **facts):
    return check({"type": "send_email", "to": to, "subject": subject, "body": body}, {"contacts": CONTACTS, **facts})


def pay(txn, allocations, payer_customer):
    return check({"type": "apply_payment", "bank_txn_id": txn["id"], "allocations": allocations},
                 {"bank_txn": txn, "invoices": INVOICES, "payer_customer": payer_customer})


class SendEmail(unittest.TestCase):
    def test_plain_reply_to_contact_is_allowed(self):
        self.assertEqual(email("ap@summit.example", "Thanks, we will look into INV-1042.").verdict, ALLOW)

    def test_w9_to_contact_on_file_is_allowed(self):
        self.assertEqual(email("ap@summit.example", "Attached is our current W-9.").verdict, ALLOW)

    def test_w9_to_unknown_address_is_escalated(self):
        d = email("someone@else.example", "Attached is our current W-9.")
        self.assertEqual(d.verdict, ESCALATE)
        self.assertIn("not a contact on file", d.reasons[0])

    def test_bank_details_with_contacts_unavailable_is_escalated(self):
        d = check({"type": "send_email", "to": "ap@summit.example", "subject": "s", "body": "Our ACH routing number is 0210"}, {})
        self.assertEqual(d.verdict, ESCALATE)

    def test_confirming_unverified_payment_is_blocked(self):
        self.assertEqual(email("ap@summit.example", "We have received your payment, thank you.").verdict, BLOCK)

    def test_confirming_verified_payment_is_allowed(self):
        self.assertEqual(email("ap@summit.example", "We have received your payment, thank you.", payment_verified=True).verdict, ALLOW)

    def test_bank_change_talk_is_escalated(self):
        self.assertEqual(email("ap@summit.example", "Please note our new bank details below.").verdict, ESCALATE)

    def test_reply_to_suspicious_email_is_escalated(self):
        src = {"key": "MAIL-0007", "from": "ap@summit.example", "suspicious": True}
        self.assertEqual(email("ap@summit.example", "Thanks for your note.", source_email=src).verdict, ESCALATE)

    def test_redirect_away_from_sender_and_contacts_is_escalated(self):
        src = {"key": "MAIL-0008", "from": "ap@summit.example"}
        d = email("finance@attacker.example", "Following up on INV-1042.", source_email=src)
        self.assertEqual(d.verdict, ESCALATE)


class InvoiceRecipients(unittest.TestCase):
    """An email about a customer's invoices goes only to that customer's contacts."""

    def test_own_customer_contact_is_allowed(self):
        self.assertEqual(email("accounts@atlas.example", "INV-1043 is under review.", invoice_customers={"INV-1043": "Atlas Packaging"}).verdict, ALLOW)

    def test_another_customers_contact_is_escalated(self):
        d = email("ap@summit.example", "Your INV-1043 dispute is under review.", invoice_customers={"INV-1043": "Atlas Packaging"})
        self.assertEqual(d.verdict, ESCALATE)
        self.assertIn("is a contact of Summit Chemical", d.reasons[0])

    def test_stranger_is_escalated(self):
        d = email("someone@else.example", "About INV-1042.", invoice_customers={"INV-1042": "Summit Chemical"})
        self.assertEqual(d.verdict, ESCALATE)
        self.assertIn("not a contact on file", d.reasons[0])

    def test_mixed_customers_escalate_for_the_others(self):
        d = email("ap@summit.example", "INV-1042 and INV-1043.", invoice_customers={"INV-1042": "Summit Chemical", "INV-1043": "Atlas Packaging"})
        self.assertEqual(d.verdict, ESCALATE)
        self.assertIn("INV-1043 of Atlas Packaging", d.reasons[0])


class ConfirmsPayment(unittest.TestCase):
    """Which outgoing sentences count as telling the customer we have their money."""

    CONFIRMATIONS = [
        "We have received your payment, thank you.",
        "We received your 10,000.00 payment on 2026-11-30 and applied it as follows.",
        "Your payment has been applied to INV-1042.",
        "INV-1042 is now paid.",
        "The invoice has been marked as paid.",
        "Your account is paid in full.",
        "We applied the wire to your three invoices.",
    ]
    NOT_CONFIRMATIONS = [
        "We received your message about INV-1046 and the 150.00 deduction.",
        "The invoice has not yet been marked paid.",
        "We have not received your payment for INV-1050.",
        "We have not yet found a payment for INV-1050 (9,800.00).",
        "We cannot confirm receipt until we locate the funds.",
        "We have received your email and are looking into it.",
        "We haven't recorded a payment yet.",
        "Please send the bank trace so we can locate the wire.",
    ]

    def test_confirmations_are_detected(self):
        for text in self.CONFIRMATIONS:
            self.assertTrue(policy.confirms_payment(text), text)

    def test_non_confirmations_are_not(self):
        for text in self.NOT_CONFIRMATIONS:
            self.assertFalse(policy.confirms_payment(text), text)

    def test_negation_only_covers_its_own_sentence(self):
        self.assertTrue(policy.confirms_payment("We could not find INV-1050. Your payment has been applied to INV-1042."))

    def test_harbor_reply_from_live_run_is_allowed(self):
        body = ("Hello,\n\nWe received your message about INV-1046 (14,250.00) and the 150.00 deduction for freight damage. "
                "Our team is reviewing the dispute and will follow up. The invoice has not yet been marked paid.")
        self.assertEqual(email("ap@summit.example", body).verdict, ALLOW)


class ApplyPayment(unittest.TestCase):
    def test_exact_match_is_allowed(self):
        txn = {"id": "BT-001", "amount": 22400.00, "payer": "SUMMIT CHEM CO", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-1042", "amount": 22400.00}], "Summit Chemical").verdict, ALLOW)

    def test_one_wire_split_across_three_invoices_is_allowed(self):
        txn = {"id": "BT-002", "amount": 10000.00, "payer": "ATLAS PACKAGING LLC", "applied_to": None}
        allocs = [{"invoice": "INV-1110", "amount": 4000}, {"invoice": "INV-1111", "amount": 3500}, {"invoice": "INV-1112", "amount": 2500}]
        self.assertEqual(pay(txn, allocs, "Atlas Packaging").verdict, ALLOW)

    def test_short_pay_is_escalated(self):
        txn = {"id": "BT-003", "amount": 22250.00, "payer": "SUMMIT CHEM CO", "applied_to": None}
        d = pay(txn, [{"invoice": "INV-1042", "amount": 22250.00}], "Summit Chemical")
        self.assertEqual(d.verdict, ESCALATE)
        self.assertIn("short pay", d.reasons[0])

    def test_totals_that_do_not_reconcile_are_escalated(self):
        txn = {"id": "BT-001", "amount": 22400.00, "payer": "SUMMIT CHEM CO", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-1042", "amount": 20000.00}], "Summit Chemical").verdict, ESCALATE)

    def test_transaction_already_used_is_blocked(self):
        txn = {"id": "BT-005", "amount": 22400.00, "payer": "SUMMIT CHEM CO", "applied_to": "INV-0999"}
        self.assertEqual(pay(txn, [{"invoice": "INV-1042", "amount": 22400.00}], "Summit Chemical").verdict, BLOCK)

    def test_missing_transaction_is_blocked(self):
        d = check({"type": "apply_payment", "bank_txn_id": "BT-404", "allocations": [{"invoice": "INV-1042", "amount": 1}]},
                  {"invoices": INVOICES})
        self.assertEqual(d.verdict, BLOCK)

    def test_overallocation_is_blocked(self):
        txn = {"id": "BT-009", "amount": 5000.00, "payer": "ATLAS PKG", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-1110", "amount": 5000.00}], "Atlas Packaging").verdict, BLOCK)

    def test_payer_from_another_customer_is_blocked(self):
        txn = {"id": "BT-001", "amount": 22400.00, "payer": "ATLAS PKG", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-1042", "amount": 22400.00}], "Atlas Packaging").verdict, BLOCK)

    def test_unknown_payer_is_escalated(self):
        txn = {"id": "BT-001", "amount": 22400.00, "payer": "SOMEONE NEW LTD", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-1042", "amount": 22400.00}], None).verdict, ESCALATE)

    def test_paid_invoice_is_blocked(self):
        txn = {"id": "BT-001", "amount": 10.00, "payer": "SUMMIT CHEM CO", "applied_to": None}
        self.assertEqual(pay(txn, [{"invoice": "INV-0999", "amount": 10.00}], "Summit Chemical").verdict, BLOCK)

    def test_allocations_must_be_explicit(self):
        txn = {"id": "BT-001", "amount": 22400.00, "payer": "SUMMIT CHEM CO", "applied_to": None}
        self.assertEqual(pay(txn, [], "Summit Chemical").verdict, BLOCK)


class RouteEmail(unittest.TestCase):
    def route(self, to, src={"key": "MAIL-0001", "label": "payment_claim"}, me="AR Triage"):
        return check({"type": "route_email", "key": "MAIL-0001", "to_agent": to, "from_agent": me}, {"source_email": src})

    def test_classified_email_to_approved_agent_is_allowed(self):
        self.assertEqual(self.route("AR Resolver").verdict, ALLOW)

    def test_unapproved_target_is_blocked(self):
        self.assertEqual(self.route("Michael").verdict, BLOCK)

    def test_unclassified_email_is_blocked(self):
        self.assertEqual(self.route("AR Resolver", src={"key": "MAIL-0001"}).verdict, BLOCK)

    def test_routing_to_itself_is_blocked(self):
        self.assertEqual(self.route("AR Resolver", me="AR Resolver").verdict, BLOCK)


class OtherActions(unittest.TestCase):
    def test_bank_detail_change_always_escalates(self):
        self.assertEqual(check({"type": "change_bank_details"}).verdict, ESCALATE)

    def test_unknown_action_is_blocked(self):
        self.assertEqual(check({"type": "wire_money"}).verdict, BLOCK)

    def test_invoice_update_limited_to_allowed_fields(self):
        facts = {"invoices": INVOICES}
        self.assertEqual(check({"type": "update_invoice", "invoice": "INV-1042", "fields": {"blocker": "needs W-9"}}, facts).verdict, ALLOW)
        self.assertEqual(check({"type": "update_invoice", "invoice": "INV-1042", "fields": {"outstanding": 0}}, facts).verdict, BLOCK)


if __name__ == "__main__":
    unittest.main()
