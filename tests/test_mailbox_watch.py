"""Offline tests of the mail watcher: fake inbox, fake doorbell, no Gmail, no network, no real waiting."""

import imaplib
import os
import tempfile
import unittest
import urllib.error
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from ar import events, mailbox

RAW = (b"From: Dana <dana@summit.example>\r\nTo: northstar.demo54@gmail.com\r\nSubject: W-9 please\r\n"
       b"Message-ID: <m1@summit.example>\r\n\r\nPlease send your W-9.\r\n")


class FakeBox:
    """Inbox with a list of unread emails and a scripted idle(): each call pops one scripted outcome."""

    def __init__(self, unread=(), idle_script=()):
        self.unread = list(unread)
        self.idle_script = list(idle_script)
        self.idle_calls = []
        self.seen = []

    def select(self, name):
        return "OK", [b"1"]

    def search(self, charset, criterion):
        return "OK", [b" ".join(str(n).encode() for n, _ in self.unread)]

    def fetch(self, num, what):
        raw = dict(self.unread)[int(num)]
        return "OK", [(b"1 (BODY[] {1}", raw), b")"]

    def store(self, num, op, flag):
        self.seen.append(int(num))
        self.unread = [(n, r) for n, r in self.unread if n != int(num)]
        return "OK", []

    @contextmanager
    def idle(self, duration):
        self.idle_calls.append(duration)
        outcome = self.idle_script.pop(0) if self.idle_script else []
        if isinstance(outcome, Exception):
            raise outcome
        yield iter(outcome)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        env = {"AR_MAIL_ADDRESS": "northstar.demo54@gmail.com", "AR_WEBHOOK_URL": "http://localhost:9/hook",
               "MD_WEBHOOK_SECRET": "s3cret", "AR_MAIL_IDLE_RENEW_SECONDS": "1500"}
        patches = [
            mock.patch.object(mailbox, "MAILBOX", self.tmp / "mailbox"),
            mock.patch.object(events, "LOG_DIR", self.tmp / "logs"),
            mock.patch.object(events, "EVENTS", self.tmp / "logs" / "events.jsonl"),
            mock.patch.dict(os.environ, env),
            mock.patch.object(imaplib.IMAP4, "idle", create=True),  # so the IDLE path runs on any Python
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.sleeps = []

    def run_watch(self, box, cycles, poll=False):
        mailbox.watch(poll=poll, connect=lambda: box, sleep=self.sleeps.append, max_cycles=cycles)

    def test_new_mail_is_saved_and_the_doorbell_rung(self):
        box = FakeBox(unread=[(1, RAW)])
        with mock.patch.object(mailbox, "_wake_triage", return_value={"taskId": "t1"}) as bell:
            self.run_watch(box, 1)
        self.assertEqual(bell.call_count, 1)
        self.assertEqual(box.seen, [1])
        self.assertEqual(mailbox.load("MAIL-0001")["task"], "t1")

    def test_idle_wakes_on_exists_and_catches_the_new_mail(self):
        box = FakeBox(idle_script=[[("EXISTS", [b"1"])]])
        original_wait = mailbox._wait_for_new_mail

        def wait_then_deliver(b, seconds):
            result = original_wait(b, seconds)
            b.unread.append((2, RAW))  # mail lands while we waited
            return result

        with mock.patch.object(mailbox, "_wait_for_new_mail", side_effect=wait_then_deliver), \
                mock.patch.object(mailbox, "_wake_triage", return_value={}) as bell:
            self.run_watch(box, 2)
        self.assertEqual(bell.call_count, 1)
        self.assertEqual(box.idle_calls, [1500, 1500])

    def test_wait_reports_true_only_for_new_mail(self):
        self.assertTrue(mailbox._wait_for_new_mail(FakeBox(idle_script=[[("EXPUNGE", [b"3"]), ("EXISTS", [b"4"])]]), 5))
        self.assertFalse(mailbox._wait_for_new_mail(FakeBox(idle_script=[[("EXPUNGE", [b"3"])]]), 5))

    def test_every_renewal_does_a_catch_up_check(self):
        box = FakeBox(idle_script=[[], []])  # two quiet renewals
        with mock.patch.object(mailbox, "poll_once", wraps=mailbox.poll_once) as poll:
            self.run_watch(box, 3)
        self.assertEqual(poll.call_count, 3)
        self.assertEqual(box.idle_calls, [1500, 1500, 1500])

    def test_reconnects_after_a_drop_with_growing_delay(self):
        boxes = [FakeBox(idle_script=[OSError("gone")]), FakeBox(idle_script=[OSError("gone")]), FakeBox()]
        connect = mock.Mock(side_effect=boxes)
        mailbox.watch(connect=connect, sleep=self.sleeps.append, max_cycles=3)
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(self.sleeps, [5, 5])

    def test_failed_doorbell_is_kept_and_retried_then_given_up(self):
        box = FakeBox(unread=[(1, RAW)])
        down = urllib.error.URLError("refused")
        with mock.patch.object(mailbox, "_wake_triage", side_effect=down) as bell:
            self.run_watch(box, 8)
        self.assertEqual(bell.call_count, mailbox.MAX_WAKE_TRIES)  # first try + 4 retries, then stops
        record = mailbox.load("MAIL-0001")
        self.assertTrue(record["wake_pending"])
        self.assertEqual(record["wake_tries"], mailbox.MAX_WAKE_TRIES)
        self.assertFalse(mailbox._has_pending_wakes())
        # While a retry is pending the watcher comes back in 30s, not after a full renewal.
        self.assertEqual(box.idle_calls[0], mailbox.WAKE_RETRY_SECONDS)

    def test_doorbell_retry_succeeds_once_the_url_is_back(self):
        box = FakeBox(unread=[(1, RAW)])
        answers = [urllib.error.URLError("refused"), {"taskId": "t9"}]
        with mock.patch.object(mailbox, "_wake_triage", side_effect=answers):
            self.run_watch(box, 2)
        record = mailbox.load("MAIL-0001")
        self.assertEqual(record["task"], "t9")
        self.assertNotIn("wake_pending", record)

    def test_empty_secret_stops_at_startup(self):
        with mock.patch.dict(os.environ, {"MD_WEBHOOK_SECRET": ""}):
            with self.assertRaises(SystemExit) as ctx:
                self.run_watch(FakeBox(), 1)
        self.assertIn("MD_WEBHOOK_SECRET", str(ctx.exception))

    def test_poll_flag_skips_idle(self):
        box = FakeBox()
        self.run_watch(box, 2, poll=True)
        self.assertEqual(box.idle_calls, [])
        self.assertEqual(self.sleeps, [15, 15])


if __name__ == "__main__":
    unittest.main()
