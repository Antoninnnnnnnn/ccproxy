"""Failover between ChatGPT accounts on the gpt-* route. Hermetic: each account
is a fake sidecar on an ephemeral loopback port.

The first account serves everything while it can; only the sidecar's own
usage-limit refusal moves turns to the next, and only until that window reopens.
"""
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("CCPROXY_SWE", "1")

import ccproxy
import gpt
from test_audit_fixes import LiveServer

OK = json.dumps({"id": "msg_1", "type": "message", "role": "assistant",
                 "content": [{"type": "text", "text": "ok"}],
                 "stop_reason": "end_turn",
                 "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()


def usage_limit(reset_in=3600):
    """What the sidecar answers when the ChatGPT window is spent: providers/
    codex/mod.rs usage_limit_response."""
    body = json.dumps({"type": "error", "error": {
        "type": "rate_limit_error", "message": "Usage limit reached"}}).encode()
    return 429, body, {
        "x-should-retry": "false",
        "anthropic-ratelimit-unified-status": "rejected",
        "anthropic-ratelimit-unified-reset": str(int(time.time() + reset_in))}


class FakeAccount:
    """A sidecar: `answer()` returns (status, body, headers)."""

    def __init__(self):
        self.seen = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                outer.seen.append(json.loads(self.rfile.read(length) or b"{}"))
                status, body, extra = outer.answer()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.answer = lambda: (200, OK, {})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


BODY = {"model": "gpt-6-luna", "max_tokens": 8,
        "messages": [{"role": "user", "content": "hi"}]}


def post(port, body=BODY):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", "/v1/messages", body=json.dumps(body).encode(),
                     headers={"content-type": "application/json"})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


class Base(unittest.TestCase):
    accounts = 2

    def setUp(self):
        self.sidecars = [FakeAccount() for _ in range(self.accounts)]
        for s in self.sidecars:
            self.addCleanup(s.close)
        self.a = self.sidecars[0]
        self.b = self.sidecars[1] if self.accounts > 1 else None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "CCPROXY_GPT_UPSTREAMS": ",".join(s.url for s in self.sidecars)})
        env.start()
        self.addCleanup(env.stop)
        self.pool = gpt.Pool(tmp.name, self.a.url)
        for target, name, value in ((ccproxy, "GPT_POOL", self.pool),
                                    (ccproxy, "GPT_UPSTREAM", self.a.url)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.live = LiveServer()
        self.addCleanup(self.live.close)
        out = mock.patch("sys.stdout", new_callable=__import__("io").StringIO)
        out.start()
        self.addCleanup(out.stop)

    def turn(self, body=BODY):
        return post(self.live.port, body)

    def expire(self, index=0):
        """The window reopens."""
        self.pool.snapshot()[index]["blocked_until"] = 0.0


class FailoverTests(Base):

    def test_a_healthy_first_account_serves_every_turn(self):
        for _ in range(5):
            self.assertEqual(self.turn()[0], 200)
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (5, 0))

    def test_a_spent_account_hands_the_same_turn_to_the_next(self):
        self.a.answer = usage_limit
        status, _, raw = self.turn()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["content"][0]["text"], "ok")
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (1, 1))

    def test_while_blocked_new_turns_go_straight_to_the_next(self):
        self.a.answer = usage_limit
        for _ in range(4):
            self.assertEqual(self.turn()[0], 200)
        # The first refusal is the only request the spent account ever saw.
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (1, 4))

    def test_turns_return_to_the_first_account_when_its_window_reopens(self):
        self.a.answer = usage_limit
        self.turn()
        self.a.answer = lambda: (200, OK, {})
        self.turn()
        self.assertEqual(len(self.a.seen), 1)
        self.expire()
        self.turn()
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (2, 2))

    def test_a_plain_rate_limit_does_not_switch_account(self):
        self.a.answer = lambda: (429, b'{"type":"error","error":{"type":'
                                 b'"rate_limit_error","message":"slow down"}}',
                                 {"retry-after": "1"})
        self.assertEqual(self.turn()[0], 429)
        self.assertEqual(self.b.seen, [])
        # And the account was not taken out: the next turn tries it again.
        self.a.answer = lambda: (200, OK, {})
        self.assertEqual(self.turn()[0], 200)
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (2, 0))

    def test_a_server_error_does_not_switch_account(self):
        self.a.answer = lambda: (503, b'{"type":"error","error":{"type":'
                                 b'"api_error","message":"down"}}', {})
        self.assertEqual(self.turn()[0], 503)
        self.assertEqual(self.b.seen, [])

    def test_every_account_spent_is_a_429_with_the_wait(self):
        self.a.answer = usage_limit
        self.b.answer = usage_limit
        status, headers, raw = self.turn()
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(raw)["error"]["type"], "rate_limit_error")
        self.assertIn("retry-after", {k.lower() for k in headers})
        # Both are now known to be spent: nothing more is sent to them.
        before = (len(self.a.seen), len(self.b.seen))
        self.assertEqual(self.turn()[0], 429)
        self.assertEqual((len(self.a.seen), len(self.b.seen)), before)

    def test_the_block_lasts_until_the_reported_reset_and_no_longer_than_the_cap(self):
        self.a.answer = lambda: usage_limit(reset_in=300)
        self.turn()
        left = self.pool.status()[0]["blocked_for"]
        self.assertTrue(250 <= left <= 300, left)
        self.a.answer = lambda: usage_limit(reset_in=5 * 86400)
        self.expire()
        self.turn()
        self.assertLessEqual(self.pool.status()[0]["blocked_for"], gpt.MAX_BLOCK)


class SingleAccountTests(Base):
    accounts = 1

    def test_one_account_behaves_as_before(self):
        self.a.answer = usage_limit
        status, headers, _ = self.turn()
        self.assertEqual(status, 429)
        self.assertEqual({k.lower(): v for k, v in headers.items()}["x-should-retry"],
                         "false")
        # Never taken out of rotation: with nobody to go to, it is tried again.
        self.a.answer = lambda: (200, OK, {})
        self.assertEqual(self.turn()[0], 200)


class AuxiliaryCallTests(Base):

    def test_the_summary_moves_to_the_next_account(self):
        self.a.answer = usage_limit
        target = ccproxy._GptSummaries()
        url, headers, acct = target.claim()
        self.assertTrue(url.startswith(self.a.url))

        class Response:
            status_code, text = 429, "Usage limit reached"
            headers = {"x-should-retry": "false"}
        self.assertTrue(target.refused(acct, Response))
        url, headers, acct = target.claim()
        self.assertTrue(url.startswith(self.b.url))

    def test_a_plain_refusal_of_a_summary_is_not_an_account_refusal(self):
        target = ccproxy._GptSummaries()
        _, _, acct = target.claim()

        class Response:
            status_code, text, headers = 429, "slow down", {}
        self.assertFalse(target.refused(acct, Response))
        self.assertEqual(target.claim()[2]["url"], self.a.url)

    def test_the_advisor_asks_the_next_account(self):
        self.a.answer = usage_limit
        self.b.answer = lambda: (200, json.dumps({
            "content": [{"type": "text", "text": "do it"}],
            "usage": {}}).encode(), {})
        text, ok = ccproxy.gpt_advice(
            [{"role": "user", "content": "task"}],
            [{"type": "text", "text": "thinking"}])
        self.assertEqual((text, ok), ("do it", True))
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (1, 1))


class UsageLimitParsingTests(unittest.TestCase):

    def test_only_the_usage_limit_refusal_counts(self):
        _, _, headers = usage_limit(600)
        self.assertTrue(500 < gpt.usage_limit(429, headers) <= 600)
        self.assertIsNone(gpt.usage_limit(429, {"retry-after": "5"}, "slow down"))
        self.assertIsNone(gpt.usage_limit(503, headers))
        self.assertIsNone(gpt.usage_limit(200, headers))

    def test_the_words_alone_are_enough_when_the_headers_are_lost(self):
        self.assertEqual(gpt.usage_limit(429, {}, "Usage limit reached"),
                         gpt.DEFAULT_BLOCK)

    def test_a_reset_in_the_past_still_blocks_a_moment(self):
        headers = {"x-should-retry": "false",
                   "anthropic-ratelimit-unified-reset": str(int(time.time()) - 50)}
        self.assertEqual(gpt.usage_limit(429, headers), gpt.MIN_BLOCK)


class AccountListTests(unittest.TestCase):

    def test_the_first_account_is_the_sidecar_already_there_then_the_added_ones(self):
        with tempfile.TemporaryDirectory() as data, \
                mock.patch.dict(os.environ, {"CCPROXY_GPT_UPSTREAMS": ""}):
            self.assertEqual([a["name"] for a in gpt.load_accounts(data, "http://x:1")],
                             ["main"])
            gpt._write(data, [{"name": "second", "port": 18766},
                              {"name": "bad name", "port": 1},
                              {"name": "third", "port": "x"}])
            rows = gpt.load_accounts(data, "http://x:1/")
            self.assertEqual([(a["name"], a["url"]) for a in rows],
                             [("main", "http://x:1"),
                              ("second", "http://127.0.0.1:18766")])

    def test_a_block_survives_the_list_being_rescanned(self):
        with tempfile.TemporaryDirectory() as data, \
                mock.patch.dict(os.environ, {"CCPROXY_GPT_UPSTREAMS": ""}):
            gpt._write(data, [{"name": "second", "port": 18766}])
            pool = gpt.Pool(data, "http://x:1", rescan_every=0)
            first = pool.snapshot()[0]
            pool.block(first, 600)
            gpt._write(data, [{"name": "second", "port": 18766},
                              {"name": "third", "port": 18767}])
            os.utime(gpt.accounts_path(data), (time.time() + 5, time.time() + 5))
            self.assertEqual(len(pool.snapshot()), 3)
            self.assertEqual(pool.claim()[0]["name"], "second")


if __name__ == "__main__":
    unittest.main()
