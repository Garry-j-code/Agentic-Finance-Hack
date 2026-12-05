"""Offline tests of a person's decisions on the human queue: fake MongoDB, no ERPNext, no email."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ar import events, human, policy, store


class FakeCollection:
    def __init__(self, docs):
        self.docs = {d["id"]: dict(d) for d in docs}

    def find_one(self, query, projection=None):
        d = self.docs.get(query["id"])
        return dict(d) if d else None

    def update_one(self, query, update):
        d = self.docs.get(query["id"])
        if d and all(d.get(k) == v for k, v in query.items()):
            d.update(update["$set"])


class FakeDb:
    def __init__(self, docs):
        self.human_queue = FakeCollection(docs)


ESCALATION = {"id": "HQ-1", "status": "open", "ts": "2026-12-05T03:14:26+00:00",
              "action": {"type": "agent_escalation", "key": "MAIL-0008"}, "reasons": ["Harbor short-paid by 150"]}
HELD_PAYMENT = {"id": "HQ-2", "status": "open", "ts": "2026-12-05T03:14:26+00:00",
                "action": {"type": "apply_payment", "bank_txn_id": "BT-003", "allocations": [{"invoice": "INV-1046", "amount": 14100}]},
                "reasons": ["short pay: INV-1046 would stay partly open"]}


class Decisions(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.db = FakeDb([ESCALATION, HELD_PAYMENT])
        for p in (mock.patch.object(store, "db", return_value=self.db),
                  mock.patch.object(events, "LOG_DIR", tmp), mock.patch.object(events, "EVENTS", tmp / "events.jsonl")):
            p.start()
            self.addCleanup(p.stop)

    def item(self, item_id):
        return self.db.human_queue.docs[item_id]

    def test_agent_escalation_is_marked_handled_with_note_and_nothing_carried_out(self):
        with mock.patch.object(human, "_carry_out") as carry:
            out = human.decide("HQ-1", "approve", "Called Harbor, accepted the deduction")
        carry.assert_not_called()
        self.assertEqual((out["status"], self.item("HQ-1")["note"]), ("handled", "Called Harbor, accepted the deduction"))

    def test_agent_escalation_can_be_dismissed(self):
        human.decide("HQ-1", "reject")
        self.assertEqual(self.item("HQ-1")["status"], "rejected")

    def test_held_action_is_carried_out_after_a_fresh_policy_check(self):
        with mock.patch.object(human, "_facts", return_value={}), \
             mock.patch.object(policy, "check", return_value=policy.Decision(policy.ESCALATE, ["short pay"])), \
             mock.patch.object(human, "_carry_out", return_value="posted ACC-PAY-9") as carry:
            out = human.decide("HQ-2", "approve", "Accepted the freight deduction")
        carry.assert_called_once()
        self.assertEqual((out["status"], out["outcome"]), ("approved", "posted ACC-PAY-9"))

    def test_approval_never_overrides_a_block(self):
        with mock.patch.object(human, "_facts", return_value={}), \
             mock.patch.object(policy, "check", return_value=policy.Decision(policy.BLOCK, ["bank transaction BT-003 is already applied"])), \
             mock.patch.object(human, "_carry_out") as carry, self.assertRaises(human.DecisionError) as ctx:
            human.decide("HQ-2", "approve")
        carry.assert_not_called()
        self.assertIn("already applied", str(ctx.exception))
        self.assertEqual(self.item("HQ-2")["status"], "open")  # still waiting for a person

    def _approve_payment_with(self, send_verdict):
        """Approve HQ-2 with closure, ERPNext and the mailbox faked; the send policy verdict is chosen."""
        from ar import closure, mailbox, mcp_server

        class FakeErp:
            def invoice(self, inv):
                return {"id": inv, "customer": "Harbor Freight Logistics", "amount": 14250.0, "outstanding": 150.0, "status": "Partly Paid"}

        txn = {"id": "BT-003", "amount": 14100.0, "date": "2026-12-01", "payer": "HARBOR FREIGHT LOG", "applied_to": None, "payer_customer": "Harbor Freight Logistics"}
        record = {"key": "MAIL-0019", "from": "ap@harbor.example", "subject": "Short payment on INV-1046", "invoices": ["INV-1046"]}

        def check(action, facts):
            if action["type"] == "send_email":
                return policy.Decision(send_verdict, ["test"])
            if action["type"] == "apply_payment":
                return policy.Decision(policy.ESCALATE, ["short pay"])
            return policy.Decision(policy.ALLOW, [])

        facts = {"bank_txn": txn, "invoices": {"INV-1046": {"customer": "Harbor Freight Logistics", "outstanding": 14250.0, "status": "Unpaid"}}}
        with mock.patch.object(human, "_facts", return_value=facts), mock.patch.object(policy, "check", side_effect=check), \
             mock.patch.object(mcp_server, "erp", return_value=FakeErp()), \
             mock.patch.object(closure, "post_payment", return_value="ACC-PAY-9"), \
             mock.patch.object(closure, "update_invoice") as update, \
             mock.patch.object(human, "_email_key_for", return_value="MAIL-0019"), \
             mock.patch.object(mailbox, "load", return_value=record), \
             mock.patch.object(mailbox, "send_email") as send:
            out = human.decide("HQ-2", "approve", "Accepted the deduction")
        return out, send, update

    def test_approved_payment_is_confirmed_to_the_customer_and_blocker_updated(self):
        out, send, update = self._approve_payment_with(policy.ALLOW)
        send.assert_called_once()
        to, subject, body, reply_to = send.call_args.args
        self.assertEqual((to, subject, reply_to), ("ap@harbor.example", "Re: Short payment on INV-1046", "MAIL-0019"))
        self.assertIn("applied your payment of 14,100.00", body)
        self.assertIn("remaining balance 150.00", body)
        self.assertNotIn("Accepted the deduction", body)  # the person's note is internal
        update.assert_called_once()
        self.assertIn("150.00 remaining", update.call_args.args[2]["blocker"])
        self.assertIn("posted ACC-PAY-9; confirmation sent to ap@harbor.example", out["outcome"])

    def test_confirmation_the_policy_blocks_is_not_sent(self):
        out, send, _ = self._approve_payment_with(policy.BLOCK)
        send.assert_not_called()
        self.assertIn("posted ACC-PAY-9; confirmation not sent", out["outcome"])

    def test_rejected_action_is_not_carried_out(self):
        with mock.patch.object(human, "_carry_out") as carry:
            out = human.decide("HQ-2", "reject", "Not acceptable")
        carry.assert_not_called()
        self.assertEqual(out["status"], "rejected")

    def test_an_item_is_decided_only_once(self):
        human.decide("HQ-1", "approve")
        with self.assertRaises(human.DecisionError):
            human.decide("HQ-1", "reject")

    def test_decision_is_logged(self):
        human.decide("HQ-1", "approve", "done")
        logged = (events.EVENTS).read_text(encoding="utf-8")
        self.assertIn('"kind": "human_decision"', logged)
        self.assertIn('"key": "MAIL-0008"', logged)


if __name__ == "__main__":
    unittest.main()
