"""Offline multi-model admission, cooldown, and protocol tests."""
import io
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import trae_proxy as proxy
from trae_breaker import ModelBreaker
from test_issue_risk import MemoryHandler, event


class Protection(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.gate = ModelBreaker(lambda: self.now)
        self.gate.threshold = 3
        self.gate.window = self.gate.base = 60
        self.gate.maximum = 900
        self.key = ("cn", "one")
        self.enterContext(patch.object(proxy, "_breaker", self.gate))
        self.enterContext(patch.object(proxy, "log"))
        self.enterContext(patch.object(proxy.trae_probe, "observe"))

    def trip(self):
        for uid in ("alpha", "bravo", "charlie"):
            self.gate.refuse(self.key, uid, "gateway_rejected")

    def test_distinct_window_and_realm(self):
        for _ in range(8):
            self.gate.refuse(self.key, "alpha", "rate_limited")
        self.assertEqual(self.gate.snapshot(), [])
        self.now = 61
        self.gate.refuse(self.key, "bravo", "rate_limited")
        self.gate.refuse(self.key, "charlie", "unknown_4011")
        self.assertEqual(self.gate.snapshot(), [])
        self.gate.refuse(self.key, "delta", "rate_limited", 121)
        self.assertEqual(self.gate.admit(self.key, object()), 121)
        self.assertEqual(self.gate.admit(("intl", "one"), object()), 0)
        self.assertEqual(self.gate.admit(("cn", "two"), object()), 0)
        self.assertNotIn("charlie", json.dumps(self.gate.snapshot()))

    def test_cross_model_guard_requires_correlated_failures(self):
        self.trip()
        self.gate.refuse(("cn", "two"), "alpha", "rate_limited")
        self.assertEqual(self.gate.admit(("cn", "three"), object()), 0)
        self.gate.refuse(("cn", "two"), "bravo", "rate_limited")
        self.assertEqual(self.gate.admit(("cn", "three"), object()), 60)
        self.assertEqual(self.gate.admit(("intl", "three"), object()), 0)
        self.now = 61
        owner = object()
        self.assertEqual(self.gate.admit(("cn", "three"), owner), 0)
        self.assertGreater(self.gate.admit(self.key, object()), 0)
        self.gate.finish(("cn", "three"), owner, True)
        self.assertEqual(self.gate.admit(("cn", "four"), object()), 0)

    def test_one_trial_and_backoff_then_success(self):
        self.trip()
        self.now = 60
        owners = [object() for _ in range(24)]
        with ThreadPoolExecutor(8) as pool:
            waits = list(pool.map(lambda o: self.gate.admit(self.key, o), owners))
        self.assertEqual(waits.count(0), 1)
        winner = owners[waits.index(0)]
        self.assertEqual(self.gate.refuse(self.key, "delta", "rate_limited"), 120)
        self.gate.finish(self.key, winner, True)
        self.assertEqual(self.gate.admit(self.key, object()), 120)
        self.now = 180
        owner = object()
        self.assertEqual(self.gate.admit(self.key, owner), 0)
        self.gate.finish(self.key, owner, True)
        self.assertEqual(self.gate.snapshot(), [])

    def test_disconnect_releases_trial_and_recent_limit_serializes(self):
        self.gate.refuse(self.key, "alpha", "rate_limited")
        first, second = object(), object()
        self.assertEqual(self.gate.admit(self.key, first), 0)
        self.assertEqual(self.gate.admit(self.key, second), 1)
        self.gate.finish(self.key, first)
        self.assertEqual(self.gate.admit(self.key, second), 0)
        self.gate.finish(self.key, second, True)
        self.assertEqual(self.gate.states, {})

    def test_mixed_http_and_sse_across_aliases_block_before_pick(self):
        with patch.object(proxy._request, "ctx", {}, create=True):
            for i in range(3):
                acc = SimpleNamespace(uid=str(i), realm="cn", model_failures={}, note_error=Mock())
                if i == 0:
                    proxy._apply_model_error(acc, "MiniMax-M4-solo", "rate_limited", "")
                else:
                    proxy._note_provider_terminal(acc, proxy.ProviderRateLimit("rate limit"), "minimax-m4")
        handler = MemoryHandler("/v1/chat/completions", {"model":"MiniMax-M4",
            "messages":[{"role":"user","content":"hi"}]})
        handler._effective_realm = lambda *args: "cn"
        handler._model_precheck = Mock(return_value=None)
        handler._rate_limited = Mock()
        with patch.object(proxy, "POOL") as pool, patch.object(proxy, "_v5_enabled", return_value=True):
            handler.do_POST()
            pool.pick.assert_not_called()
            handler._rate_limited.assert_called_once()
            self.assertEqual(handler._rate_limited.call_args.args[0].wait, 60)
        with patch.object(proxy, "_probe_chat_once") as network:
            with self.assertRaises(proxy.UpstreamStatus):
                proxy._probe_chat(acc, "cn", "MiniMax-M4", [])
            network.assert_not_called()

    def test_safe_http_classification_and_retry_header(self):
        raw = b'{"error":{"code":"4011","message":"access_rejected [U002] secret-value"}}'
        with HTTPError("https://fixture.invalid", 403, "", {"Retry-After":"181"}, io.BytesIO(raw)) as exc:
            err = proxy._terminal_provider_from_http_error(exc)
        self.assertEqual((err.reason, err.upstream_status, err.phase, err.retry_after),
                         ("gateway_rejected", 403, "http", 181))
        self.assertFalse(err.can_fallback)
        self.assertNotIn("secret-value", err.detail)
        self.assertEqual(proxy._upstream_status_message(err)[1], "gateway_rejected")

    def test_sse_refusal_does_not_reopen(self):
        for msg in ("access_rejected [U002]", "rate limit", "unknown"):
            stream = io.BytesIO(event("error", code=4011, message=msg))
            turn = proxy.trae_agent_v3.ToolTurn()
            stream.agent_v3_turn = turn
            turn._retry_4011_open = Mock()
            with self.assertRaises(proxy.ProviderRateLimit):
                list(proxy._agent_v3_delta_stream(stream))
            turn._retry_4011_open.assert_not_called()

    def test_queue_and_quota_never_pause_realm(self):
        with patch.object(proxy._request, "ctx", {}, create=True):
            for i in range(5):
                acc = SimpleNamespace(uid=str(i), realm="cn", note_error=Mock())
                proxy._apply_model_error(acc, "one", "queued", "")
                proxy._note_provider_terminal(acc, proxy.ProviderQuota(), "two")
        self.assertEqual(self.gate.states, {})

    def test_sse_429_retry_delay_without_business_code(self):
        for data in ({"code":429}, {"error":{"code":"429"}}):
            stream = io.BytesIO(event("error", **data, retry_after=81))
            with self.assertRaises(proxy.UpstreamStatus) as caught:
                list(proxy.iter_inner_sse(stream, holder={}))
            failure = caught.exception
            self.assertEqual(failure.status, 429)
            self.assertEqual(failure.headers["Retry-After"], "81")
            self.assertFalse(proxy.should_retry_envelope(failure, False, 0))

    def test_agent_v3_retry_delay_survives_sse_conversion(self):
        for code in (4011, 429):
            stream = io.BytesIO(event("error", code=code, message="rate limit", retryAfterSeconds=117))
            with self.assertRaises(proxy.UpstreamStatus) as caught:
                list(proxy._agent_v3_delta_stream(stream))
            err = caught.exception
            self.assertEqual(err.status, 429)
            if code == 4011:
                self.assertEqual(err.retry_after, 117)
            else:
                self.assertEqual(err.headers["Retry-After"], "117")

    def test_handshake_does_not_clear_failure_streak(self):
        acc = proxy.trae_accounts.Account({"uid": "fixture", "realm": "cn"})
        with patch.object(proxy.trae_accounts, "_now", side_effect=lambda: self.now):
            acc.note_error("limited", code=4011, model="one", cooldown=60, persist=False)
            acc.note_model_completion("one")
            self.assertEqual(acc.model_failures["one"], 1)
            self.now = 61
            with patch.object(acc, "save"):
                acc.note_success(model=None)
                proxy._note_provider_terminal(acc, proxy.ProviderRateLimit(), "one")
            self.assertEqual(acc.model_cooldowns["one"], 181)
            self.now = 182
            acc.note_model_completion("one")
            self.assertNotIn("one", acc.model_failures)
