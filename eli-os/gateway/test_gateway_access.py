#!/usr/bin/env python3
"""Who may use the gateway, and what it may say when a call fails.

Runs the real handler on a free local port. No API key, no outside network: the model
call is replaced wherever one would happen.
"""

import contextlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import gateway

TOKEN = "test-token"
KEY = "FAKE-KEY-0001"


class AccessTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "telemetry.jsonl"
        self.urlopen = mock.Mock(side_effect=self.answer)
        for patch in (mock.patch.object(gateway, "TELEMETRY_PATH", self.log),
                      mock.patch.object(gateway.Handler, "policy", gateway.load_policy()),
                      mock.patch.object(gateway, "_open", self.urlopen),
                      mock.patch.dict(os.environ, {"ELI_GATEWAY_TOKEN": TOKEN, "ANTHROPIC_API_KEY": KEY})):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.stderr = io.StringIO()

    @staticmethod
    def answer(request, timeout=None):
        return contextlib.closing(io.BytesIO(json.dumps(
            {"content": [{"type": "text", "text": "PAID"}], "usage": {}}).encode()))

    def ask(self, path="/complete", method="POST", body='{"task_type": "chat", "prompt": "hi"}', **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(conn.close)
        headers = {k.replace("_", "-"): v for k, v in headers.items() if v is not None}
        with contextlib.redirect_stderr(self.stderr):
            conn.request(method, path, body if method == "POST" else None, headers)
            r = conn.getresponse()
            return r.status, r.read().decode()


class AccessTests(AccessTestCase):
    def test_complete_needs_the_token(self):
        for sent in (None, "", TOKEN, "Bearer", "Bearer ", "Bearer wrong", f"Bearer {TOKEN}x", f"Basic {TOKEN}"):
            with self.subTest(sent=sent):
                self.assertEqual(self.ask(Authorization=sent)[0], 401)
        self.urlopen.assert_not_called()
        self.assertFalse(self.log.exists())
        status, text = self.ask(Authorization=f"Bearer {TOKEN}")
        self.assertEqual(status, 200)
        self.assertIn("PAID", text)

    def test_complete_is_off_without_a_token_set(self):
        for value in ("", "  "):
            with mock.patch.dict(os.environ, {"ELI_GATEWAY_TOKEN": value}):
                for sent in (None, "Bearer ", "Bearer"):
                    self.assertEqual(self.ask(Authorization=sent)[0], 503)
        self.urlopen.assert_not_called()

    def test_other_sites_are_refused_on_every_path(self):
        good = f"Bearer {TOKEN}"
        for bad in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                    {"Origin": "http://localhost.evil.example"}, {"Origin": "http://127.0.0.1@evil.example"},
                    {"Host": "evil.example"}, {"Host": "evil.example:8484"}, {"Host": "localhost.evil.example"},
                    {"Host": "127x0x0x1"}, {"Host": "localhost:84x"}, {"Origin": "http://127x0x0x1"}):
            with self.subTest(**bad):
                self.assertEqual(self.ask(Authorization=good, **bad)[0], 403)
                self.assertEqual(self.ask("/route", **bad)[0], 403)
                self.assertEqual(self.ask("/healthz", "GET", **bad)[0], 403)
        self.urlopen.assert_not_called()

    def test_local_callers_still_work(self):
        for ok in ({}, {"Host": "localhost:8484"}, {"Host": "127.0.0.1"}, {"Origin": "http://localhost:3000"}):
            with self.subTest(**ok):
                self.assertEqual(self.ask("/healthz", "GET", **ok)[0], 200)
                self.assertEqual(self.ask("/route", **ok)[0], 200)

    def test_negative_length_is_refused(self):
        self.assertEqual(self.ask("/route", body=None, Content_Length="-1")[0], 400)

    def test_a_body_without_a_length_is_refused_and_not_sent_on(self):
        for more in ({}, {"Content-Length": "36"}):
            for path in ("/route", "/complete"):
                with self.subTest(path=path, **more):
                    body = (part for part in (b'{"task_type": "chat", ', b'"prompt": "hi"}'))
                    status, text = self.ask(path, body=body, Authorization=f"Bearer {TOKEN}",
                                            **{"Transfer-Encoding": "chunked"}, **more)
                    self.assertEqual(status, 411)
                    self.assertIn("with a Content-Length", json.loads(text)["error"])
        self.urlopen.assert_not_called()

    def failing(self, error, key=KEY):
        self.urlopen.side_effect = error
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": key}), mock.patch.object(gateway.time, "sleep"):
            status, text = self.ask(Authorization=f"Bearer {TOKEN}")
        self.assertEqual(status, 200)
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY, self.log.read_text(encoding="utf-8"))
        return json.loads(text)["response"]["error"]

    def test_a_stray_line_ending_on_the_key_is_harmless(self):
        for ending in ("\r", "\n", "\r\n", " "):
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY + ending}):
                self.assertIn("PAID", self.ask(Authorization=f"Bearer {TOKEN}")[1])
            self.assertEqual(self.urlopen.call_args[0][0].get_header("X-api-key"), KEY)

    def test_a_broken_key_is_named_but_not_shown(self):
        for key in (f"{KEY}\r{KEY}", KEY + os.fsdecode(b"\xe2\x80\x99")):
            self.assertIn("can't be in a key", self.failing(None, key))

    def test_library_errors_stay_in_the_private_log(self):
        error = self.failing(ValueError(f"Invalid header value b'{KEY}' at /home/someone"))
        self.assertNotIn("/home/someone", error)
        self.assertIn("/home/someone", self.stderr.getvalue())
        self.assertNotIn(KEY, self.stderr.getvalue())

    def test_upstream_errors_give_the_code_only(self):
        def refuse(request, timeout=None):
            detail = f"account detail {'.' * 436} {KEY}".encode()  # the cut falls inside the key
            raise gateway.urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(detail))
        self.assertEqual(self.failing(refuse), "the model API answered HTTP 401")
        self.assertIn("account detail", self.stderr.getvalue())
        self.assertNotIn(KEY[:5], self.stderr.getvalue())

    def test_a_request_id_cannot_forge_or_flood_the_private_log(self):
        for request_id in (f"{KEY}\r\ngateway: forged\x1b[2J" + "A" * 5000,
                           "A" * (80 - len(KEY) // 2) + KEY,  # the cut falls inside the key
                           "\U000e0001" * 80):  # each is ten characters once escaped
            self.stderr = io.StringIO()
            body = json.dumps({"request_id": request_id, "risk_flags": ["typo"]})
            self.assertEqual(self.ask("/route", body=body)[0], 200)  # no token
            log = self.stderr.getvalue()
            self.assertEqual(len(log.splitlines()), 1, log)
            self.assertTrue(log.rstrip("\n").isprintable(), repr(log))
            self.assertLess(len(log), 300)
            self.assertIn("typo", log)  # the id leaves room for what happened
            self.assertNotIn(KEY[:5], log)

    def test_a_long_message_is_cut_in_the_private_log(self):
        body = json.dumps({"request_id": "r", "risk_flags": ["typo" + "A" * 5000]})
        self.assertEqual(self.ask("/route", body=body)[0], 200)  # no token
        self.assertIn("typo", self.stderr.getvalue())
        self.assertEqual(len(self.stderr.getvalue()), 501)  # with the end of the line

    def test_an_unwritable_log_does_not_lose_the_answer(self):
        self.stderr = mock.Mock(write=mock.Mock(side_effect=OSError("full")))
        self.assertIn("details", self.failing(gateway.urllib.error.URLError(f"no route {KEY}")))
        self.assertIn('"failed"', self.log.read_text(encoding="utf-8"))


class OddInputTests(AccessTestCase):
    """Whatever comes in, the caller gets an answer and not a dropped connection."""

    def post(self, path="/complete", **request):
        status, text = self.ask(path, body=json.dumps(request), Authorization=f"Bearer {TOKEN}")
        return status, json.loads(text)

    def test_an_odd_answer_is_returned_all_the_same(self):
        ok = {"type": "text", "text": "ok"}
        for answer, text in (*(({"content": odd}, "") for odd in (None, "PAID", 7, {"PAID": 1}, ["PAID"])),
                             ({"content": [{"type": "text", "text": None}, {"type": "text"}, None, ok]}, "ok"),
                             ({"stop_reason": "refusal", "stop_details": "x"}, "[refused: category=None]"),
                             ([ok], ""), ("PAID", ""), (None, "")):
            with self.subTest(answer=answer):
                self.urlopen.side_effect = lambda *a, **k: contextlib.closing(io.BytesIO(json.dumps(answer).encode()))
                status, got = self.post(task_type="chat", prompt="hi")
                self.assertEqual((status, got["response"], got["text"]), (200, answer, text))

    def test_a_prompt_of_blocks_is_classified_by_its_text(self):
        image = {"type": "image", "source": {"type": "base64", "data": "strategy"}}
        for prompt, task_type in (([image, {"type": "text", "text": "Our ARCHITECTURE"}], "architecture_decision"),
                                  ([image], "chat"), ([{"type": "text", "text": "x" * 500}], "doc_operation"),
                                  (7, "chat"), (["x", None], "chat")):
            with self.subTest(prompt=prompt):
                for path in ("/route", "/complete"):
                    status, got = self.post(path, prompt=prompt, dry_run=True)
                    self.assertEqual((status, got.get("decision", got)["features"]["task_type"]), (200, task_type))

    def test_signals_that_cannot_be_read_fire_nothing(self):
        for signals, fired in (("escalate", []), ([1], []), (7, []), ({"confidence": "low", "iterations": None}, []),
                               ({"confidence": "low", "iterations": 3}, ["iterations_without_convergence"])):
            with self.subTest(signals=signals):
                status, got = self.post("/route", task_type="chat", signals=signals)
                self.assertEqual((status, got.get("escalation_triggers")), (200, fired))

    def test_a_log_line_that_is_no_record_is_skipped(self):
        self.log.write_bytes(b'[]\n7\nnull\n"x"\n\xff\n{"record":"model_call","tier":"top"}\n')
        status, text = self.ask("/healthz", "GET")
        self.assertEqual((status, json.loads(text)["top_tier_share"]), (200, 1))
        self.assertEqual(self.post("/route", task_type="strategy")[0], 200)

    def test_a_request_we_cannot_use_is_refused_in_plain_words(self):
        for body, why in (("[]", "a JSON object"), ("null", "a JSON object"), ('"x"', "a JSON object"),
                          ('{"project": 7}', "project must be text"), ('{"project": ["x"]}', "project must be text"),
                          ('{"task_type": ["x"]}', "task_type must be text"), ("{", "invalid JSON"),
                          ('{"request_id": [[1]]}', "request_id must be"),
                          (b"\xff", "invalid JSON")):
            for path in ("/route", "/complete"):
                with self.subTest(body=body, path=path):
                    status, text = self.ask(path, body=body, Authorization=f"Bearer {TOKEN}")
                    self.assertEqual(status, 400)
                    self.assertIn(why, json.loads(text)["error"])
        self.urlopen.assert_not_called()

    def test_anything_unexpected_is_a_500_with_the_details_on_stderr(self):
        for path, broken in (("/route", "route"), ("/complete", "complete")):
            with mock.patch.object(gateway, broken, side_effect=KeyError(f"odd {KEY}")):
                status, got = self.post(path, task_type="chat")
            self.assertEqual((status, got), (500, {"error": "the gateway could not handle this request; "
                                                            "its own log has the details"}))
            self.assertIn(f"'{path}' failed: KeyError", self.stderr.getvalue())
        self.assertNotIn(KEY, self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
