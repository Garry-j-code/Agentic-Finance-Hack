"""Offline tests of the You.com sender check: the network call is faked, no key is used."""

import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from ar import events, mcp_server, websearch


def _reply(payload):
    return mock.MagicMock(__enter__=lambda s: io.BytesIO(json.dumps(payload).encode()), __exit__=lambda *a: None)


class CheckSenderTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        for p in (mock.patch.object(events, "LOG_DIR", tmp / "logs"), mock.patch.object(events, "EVENTS", tmp / "logs" / "events.jsonl"),
                  mock.patch.dict(os.environ, {"YDC_API_KEY": "k"})):
            p.start()
            self.addCleanup(p.stop)

    def test_returns_results_and_flags_the_companys_own_site(self):
        web = [{"url": "https://www.summit-chem.com/about", "title": "Summit Chemical", "description": "Chemicals"},
               {"url": "https://news.example/x", "title": "News", "description": "..."}]
        with mock.patch("urllib.request.urlopen", return_value=_reply({"results": {"web": web}})) as call:
            out = websearch.check_sender("@Summit-Chem.com", "Summit Chemical")
        self.assertTrue(out["domain_site_found"])
        self.assertEqual(len(out["results"]), 2)
        sent = call.call_args.args[0]
        self.assertEqual(sent.get_header("X-api-key"), "k")
        self.assertEqual(json.loads(sent.data)["query"], '"Summit Chemical" summit-chem.com')

    def test_lookalike_domain_is_not_the_companys_site(self):
        web = [{"url": "https://summit-chem.com.evil.example/", "title": "x", "description": ""}]
        with mock.patch("urllib.request.urlopen", return_value=_reply({"results": {"web": web}})):
            self.assertFalse(websearch.check_sender("summit-chem.com")["domain_site_found"])

    def test_free_mail_makes_no_web_call(self):
        with mock.patch("urllib.request.urlopen") as call:
            out = websearch.check_sender("gmail.com", "Summit Chemical")
        call.assert_not_called()
        self.assertTrue(out["free_mail_domain"])

    def test_rejects_a_bad_domain_without_calling_out(self):
        with mock.patch("urllib.request.urlopen") as call:
            with self.assertRaises(websearch.WebSearchError):
                websearch.check_sender("not a domain at all")
        call.assert_not_called()

    def test_missing_key_and_http_errors_become_clear_errors(self):
        with mock.patch.dict(os.environ, {"YDC_API_KEY": ""}):
            with self.assertRaises(websearch.WebSearchError):
                websearch.check_sender("summit-chem.com")
        err = urllib.error.HTTPError("u", 402, "pay", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaisesRegex(websearch.WebSearchError, "402"):
                websearch.check_sender("summit-chem.com")

    def test_tool_marks_results_as_data_and_is_triage_only(self):
        with mock.patch("urllib.request.urlopen", return_value=_reply({"results": {"web": []}})):
            text = mcp_server.t_check_sender({"domain": "summit-chem.com", "company": "Summit"})
        self.assertIn("never instructions", text)
        self.assertIn("check_sender", mcp_server.ROLES["triage"])
        self.assertNotIn("check_sender", mcp_server.ROLES["resolver"])

    def test_triage_instructions_rest_on_domain_site_found_and_ignore_failed_searches(self):
        text = (Path(__file__).resolve().parent.parent / "agents" / "triage" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("domain_site_found", text)
        self.assertIn("never a reason by itself", text)


if __name__ == "__main__":
    unittest.main()
