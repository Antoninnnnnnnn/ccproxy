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


def reading(spent=False, reset_in=300000):
    """ChatGPT's usage answer: the shapes seen for a spent and an open account."""
    if spent:
        return {"rate_limit": {"allowed": False, "limit_reached": True,
                               "primary_window": {"used_percent": 100,
                                                  "reset_at": time.time() + reset_in},
                               "secondary_window": None}}
    return {"rate_limit": {"allowed": True, "limit_reached": False,
                           "primary_window": {"used_percent": 3,
                                              "reset_at": time.time() + 600000},
                           "secondary_window": None}}


class UsageReadingTests(Base):
    """The service reads each account's usage at start and every hour, so a
    spent account is skipped from the first turn and one reset by hand is let
    back in."""

    def setUp(self):
        super().setUp()
        for a in self.pool.snapshot():
            a["auth"] = "/nowhere/" + a["name"]       # readable, as far as the pool knows
        self.readings = {self.sidecars[0].url: reading(), self.sidecars[1].url: reading()}
        self.calls = []

    def fetch(self, auth):
        self.calls.append(auth)
        answer = self.readings[next(a["url"] for a in self.pool.snapshot()
                                    if a["auth"] == auth)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def test_a_spent_account_is_skipped_from_the_first_turn(self):
        self.readings[self.a.url] = reading(spent=True)
        self.assertEqual(self.pool.verify(self.fetch), [("main", "spent")])
        self.assertEqual(self.turn()[0], 200)
        # No request was refused to find that out.
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (0, 1))

    def test_recheck_lets_a_reset_account_back_in_before_the_hour(self):
        self.readings[self.a.url] = reading(spent=True)
        self.pool.verify(self.fetch)
        self.readings[self.a.url] = reading()        # reset by hand, minutes later
        self.assertEqual(self.pool.verify(self.fetch), [])   # not due: still blocked
        self.assertEqual(self.pool.recheck(self.fetch), [("main", "back")])
        self.turn()
        self.assertEqual(len(self.a.seen), 1)

    def test_an_account_with_quota_is_left_alone(self):
        self.assertEqual(self.pool.verify(self.fetch), [])
        self.turn()
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (1, 0))

    def test_it_is_looked_at_again_every_hour_and_let_back_in_when_reset(self):
        self.readings[self.a.url] = reading(spent=True)
        self.pool.verify(self.fetch)
        n = len(self.calls)
        # Not due yet: nothing is read.
        self.assertEqual(self.pool.verify(self.fetch, now=time.time() + 1800), [])
        self.assertEqual(len(self.calls), n)
        # An hour later it is read, and OpenAI has reset it by hand.
        self.readings[self.a.url] = reading()
        self.assertEqual(self.pool.verify(self.fetch, now=time.time() + 3700),
                         [("main", "back")])
        self.turn()
        self.assertEqual((len(self.a.seen), len(self.b.seen)), (1, 0))

    def test_still_spent_after_an_hour_stays_out(self):
        self.readings[self.a.url] = reading(spent=True)
        self.pool.verify(self.fetch)
        self.assertEqual(self.pool.verify(self.fetch, now=time.time() + 3700), [])
        self.turn()
        self.assertEqual(len(self.a.seen), 0)

    def test_an_unreadable_account_is_tried_by_a_turn_as_before(self):
        self.a.answer = usage_limit
        self.turn()                                    # refused: blocked, served by the next
        self.assertEqual(len(self.a.seen), 1)
        self.readings[self.a.url] = LookupError("token expired")
        self.pool.snapshot()[0]["verify_at"] = 0.0
        changes = self.pool.verify(self.fetch)
        self.assertEqual(changes, [("main", "unreadable:LookupError")])
        self.a.answer = lambda: (200, OK, {})
        self.turn()
        self.assertEqual(len(self.a.seen), 2)

    def test_a_refusal_keeps_a_readable_account_out_until_its_reset(self):
        self.a.answer = lambda: usage_limit(reset_in=5 * 86400)
        self.turn()
        # Uncapped, since it will be looked at again in an hour.
        self.assertGreater(self.pool.status()[0]["blocked_for"], 4 * 86400)
        self.assertGreater(self.pool.snapshot()[0]["verify_at"], time.time() + 3000)

    def test_an_account_without_a_login_file_is_not_read_and_stays_capped(self):
        self.pool.snapshot()[0]["auth"] = None
        self.pool.snapshot()[1]["auth"] = None
        self.assertEqual(self.pool.verify(self.fetch), [])
        self.assertEqual(self.calls, [])
        self.a.answer = lambda: usage_limit(reset_in=5 * 86400)
        self.turn()
        self.assertLessEqual(self.pool.status()[0]["blocked_for"], gpt.MAX_BLOCK)

    def test_a_removed_account_does_not_break_a_pass(self):
        gone = self.pool.snapshot()[1]
        self.readings[self.a.url] = reading()
        orig = self.fetch

        def fetch(auth):
            if auth.endswith(gone["name"]):
                self.pool.accounts[:] = self.pool.accounts[:1]
            return orig(auth)
        self.pool.verify(fetch)
        self.assertEqual(len(self.pool.snapshot()), 1)


class SpentShapeTests(unittest.TestCase):

    def test_what_counts_as_spent(self):
        self.assertIsNone(gpt.spent(reading()))
        self.assertIsNone(gpt.spent({}))
        self.assertGreater(gpt.spent(reading(spent=True)), time.time())
        self.assertEqual(gpt.spent({"rate_limit": {"limit_reached": True}}), 0.0)
        self.assertEqual(gpt.spent({"rate_limit": {"allowed": False}}), 0.0)
        full = {"rate_limit": {"primary_window": {"used_percent": 100, "reset_at": 100},
                               "secondary_window": {"used_percent": 100, "reset_at": 900}}}
        self.assertEqual(gpt.spent(full), 900.0)       # back when the last one reopens
        part = {"rate_limit": {"primary_window": {"used_percent": 100, "reset_at": 100},
                               "secondary_window": {"used_percent": 20, "reset_at": 900}}}
        self.assertEqual(gpt.spent(part), 100.0)

    def test_the_first_account_reads_the_default_sidecars_login_only(self):
        with tempfile.TemporaryDirectory() as data, \
                mock.patch.dict(os.environ, {"CCPROXY_GPT_UPSTREAMS": ""}):
            default = gpt.load_accounts(data, gpt.DEFAULT_PRIMARY)[0]
            self.assertTrue(default["auth"].endswith(os.path.join("codex", "auth.json")))
            self.assertIsNone(gpt.load_accounts(data, "http://127.0.0.1:9999")[0]["auth"])

    def test_the_login_is_never_refreshed_or_read_when_expired(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "auth.json")
            with open(path, "w") as fh:
                json.dump({"access": "a", "accountId": "x", "refresh": "r",
                           "expires": (time.time() - 10) * 1000}, fh)
            with self.assertRaises(LookupError):
                gpt.usage_headers(path)
            with open(path, "w") as fh:
                json.dump({"access": "a", "accountId": "x", "refresh": "r",
                           "expires": (time.time() + 1000) * 1000}, fh)
            headers = gpt.usage_headers(path)
            self.assertNotIn("r", headers.values())    # the refresh token is never used


class StatusTests(Base):

    def test_the_dashboard_sees_which_account_serves_and_which_are_out(self):
        self.assertEqual([(r["name"], r["active"]) for r in self.pool.status()],
                         [("main", True), ("gpt2", False)])
        self.a.answer = usage_limit
        self.turn()
        rows = self.pool.status()
        self.assertEqual([(r["name"], r["active"]) for r in rows],
                         [("main", False), ("gpt2", True)])
        self.assertGreater(rows[0]["blocked_for"], 0)
        self.expire()
        self.assertEqual([r["active"] for r in self.pool.status()], [True, False])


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


class ProgressSummaryRerouteTests(unittest.TestCase):
    def body(self, sig):
        think = {"type": "thinking", "thinking": "x", "signature": sig}
        msgs = [{"role": "user", "content": "task"}]
        for i in range(10):
            msgs += [{"role": "assistant", "content": [think, {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]}]
        msgs.append({"role": "user", "content": "Describe the agent's most recent action in 3-5 words using present tense"})
        return {"model": "claude-haiku-5-5", "messages": msgs, "thinking": {"type": "enabled"}}

    def test_gpt_and_kimi_histories_go_to_their_cheap_model(self):
        import ccproxy
        b = self.body("ccp:abc")
        self.assertEqual(ccproxy.progress_summary_reroute(b), "gpt-6-luna")
        self.assertLessEqual(len(b["messages"]), 12)
        first = b["messages"][0]
        self.assertEqual(first["role"], "user")
        self.assertIsInstance(first["content"], str)
        self.assertGreaterEqual(len(b["messages"]), 10)
        self.assertEqual(b["messages"][1]["role"], "assistant")
        self.assertNotIn("thinking", b)
        self.assertEqual(ccproxy.progress_summary_reroute(self.body("kimi:abc")), "kimi-k3")

    def test_claude_history_or_other_request_is_left_alone(self):
        import ccproxy
        self.assertIsNone(ccproxy.progress_summary_reroute(self.body("EsAB")))
        b = self.body("ccp:abc"); b["model"] = "claude-opus-5-5"
        self.assertIsNone(ccproxy.progress_summary_reroute(b))
        b = self.body("ccp:abc"); b["messages"][-1]["content"] = "hello"
        self.assertIsNone(ccproxy.progress_summary_reroute(b))


class UsageLineTests(unittest.TestCase):
    def test_line_counts_cache_both_ways(self):
        import ccproxy
        s = ccproxy.UsageSniffer()
        s.observe({"type": "message_start", "message": {"usage": {
            "input_tokens": 12, "cache_read_input_tokens": 500,
            "cache_creation_input_tokens": 30}}})
        s.observe({"type": "message_delta", "usage": {"output_tokens": 77}})
        self.assertEqual(ccproxy.usage_line(s.usage),
                         " tokens in=12 cache_read=500 cache_write=30 out=77")
        self.assertEqual(ccproxy.usage_line({}), "")
