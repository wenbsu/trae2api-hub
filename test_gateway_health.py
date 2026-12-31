"""Offline regression coverage for the account/model health and failure policy."""
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import trae_accounts as accounts
import trae_client
import trae_errors as errors
import trae_probe as probe
import trae_proxy as proxy
from test_issue_risk import MemoryHandler


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.health = self.path / "matrix.json"
        self.enterContext(patch.dict(os.environ, TRAE_MODEL_HEALTH=str(self.health)))
        self.enterContext(patch.object(probe, "_cache", {"mtime": None, "data": None}))
        self.a, self.b = [accounts.Account({"realm": "cn", "uid": uid,
            "token": "fixture-sensitive-token"}, directory=tmp.name)
            for uid in ("alpha-1234", "bravo-1234")]
        self.pool = SimpleNamespace(accounts=[self.a], pick=lambda **kw: self.a)
        self.enterContext(patch.object(proxy, "POOL", self.pool))

    def test_model_block_survives_restart_and_expires(self):
        a = self.a
        a.note_error("throttle", code=429, model="MiniMax-M4", cooldown=97)
        a.note_success(model="glm-5.4")
        data = json.loads(Path(a.path).read_text())
        with patch.object(accounts, "_ACTIVE_POOL", None):
            saved, = accounts.AccountPool(str(self.path)).load()
        self.assertFalse(saved.ready(model="MiniMax-M4-solo"))
        self.assertFalse(saved.ready(model="minimax-m4"))
        self.assertTrue(saved.ready(model="GLM-5.4"))
        self.assertEqual(saved.cooldown_until, 0)
        self.assertEqual(proxy.realm_model_throttled("cn", "MiniMax-M4"), (True, 97))
        self.assertNotIn("model_cooldowns", accounts.account_to_export(saved))
        with patch.object(accounts, "_now", return_value=time.time()+200):
            self.assertTrue(saved.ready(model="minimax-m4"))
            self.assertEqual(accounts.Account(data).active_models(), {})
        saved.note_success(model="minimax-m4")
        self.assertEqual(json.loads(Path(a.path).read_text())["model_cooldowns"], {})

    def test_clear_and_global_limits(self):
        self.a.note_error("account", code=429, cooldown=60)
        self.assertFalse(self.a.ready(model="glm-5.4"))
        self.a.note_error("model", code=429, model="MiniMax-M4", cooldown=50)
        self.a.clear_error()
        self.assertTrue(self.a.ready(model="MiniMax-M4"))
        self.assertEqual(json.loads(Path(self.a.path).read_text())["model_cooldowns"], {})

    def test_queue_and_permission_are_distinct(self):
        for detail, kind in [('{"code":10605,"retryAfterSeconds":23}', 'queued'),
                             ('model access denied', 'model_denied')]:
            with self.subTest(kind=kind):
                self.a.clear_error()
                exc = proxy.UpstreamStatus(403, detail)
                proxy._handle_envelope_account_cooldown(self.a, exc, "MiniMax-M4")
                self.assertEqual(self.a.model_reasons["minimax-m4"], kind)
                self.assertTrue(self.a.ready(model="glm-5.4"))
                self.assertEqual(proxy.realm_model_throttled("cn", "minimax-m4"),
                                 (True, 23) if kind == 'queued' else (False, 0))
                self.assertFalse(proxy.should_retry_envelope(exc, True, 0))

    def test_request_faults_do_not_penalize_account_or_retry(self):
        for status, text in [(403, "Forbidden"), (403, '{"code":5100013}'),
                             (502, '{"error":{"code":979}}'), (400, "invalid request")]:
            exc = proxy.UpstreamStatus(status, text)
            self.assertFalse(proxy.should_retry_envelope(exc, False, 0))
            proxy._handle_envelope_account_cooldown(self.a, exc, "minimax-m4")
            self.assertTrue(self.a.ready(model="minimax-m4"))
            self.assertEqual(self.a.fails, 0)

    def test_matrix_isolated_by_uid_and_cached_per_account(self):
        def chat(account, **kwargs):
            if account is self.b:
                raise proxy.UpstreamStatus(403, "model access denied")
            return {"text": "OK"}
        models = [{"realm": "cn", "key": "minimax-m4"}]
        with patch.object(probe.time, "sleep"):
            for count in (0, 1):
                result = probe.probe_models([self.a, self.b], models, per_account=True, chat=chat)
                self.assertEqual(result["summary"]["skipped"], count)
        probe.load_health(force=True)
        rows = probe.matrix([self.a, self.b])
        self.assertEqual([r["models"]["minimax-m4"]["status"] for r in rows],
                         ["ok", "model_denied"])
        self.assertNotEqual(rows[0]["account"], rows[1]["account"])
        self.assertNotIn(self.a.uid, self.health.read_text())
        self.assertNotIn(self.a.token, self.health.read_text())
        self.assertTrue(proxy.Handler._is_panel_route("/models/matrix"))

    def test_structured_failure_and_passive_success(self):
        self.enterContext(patch.object(proxy, "_persist_usage"))
        self.enterContext(patch.object(proxy, "_usage", json.loads(json.dumps(proxy._usage))))
        log = self.enterContext(patch.object(proxy, "log"))
        self.enterContext(patch.object(proxy._request, "ctx", {"request_id":"req1"}, create=True))
        proxy._track_attempt(self.a, "cn", "v5")
        row = proxy.record_error("MiniMax-M4", 403, json.dumps({"code":5100013,
            "message":"scope " + self.a.token, "messages":[{"content":"private chat"}],
            "authorization":"Bearer private-key"}))
        self.assertEqual((row["upstream_code"],row["transport"],row["error_type"]),
                         (5100013, "v5", "context_scope"))
        self.assertEqual(row["account"], accounts.uid_digest(self.a.uid))
        for private in (self.a.token, "private-key", "private chat"):
            self.assertNotIn(private, str(row)+str(log.call_args))
        proxy._observe_request("MiniMax-M4", "ok")
        self.assertEqual(probe.matrix([self.a])[0]["models"]["minimax-m4"]["status"], "ok")

    def test_cached_v5_403_in_both_modes_and_request_id(self):
        self.enterContext(patch.object(proxy, "_usage", json.loads(json.dumps(proxy._usage))))
        persist = self.enterContext(patch.object(proxy, "_persist_usage"))
        self.enterContext(patch.object(proxy, "log"))
        for stream in (False, True):
            body = json.dumps({"error": {"code": 5100013, "message": "context scope"},
                               "headers": {"Authorization": "Bearer my-secret"}}).encode()
            exc = HTTPError("https://fixture.invalid", 403, "Forbidden", {}, io.BytesIO(body))
            self.addCleanup(exc.close)
            proxy.trae_v5._peek_http_error_body(exc)
            handler = MemoryHandler("/v1/chat/completions",
                {"model": "MiniMax-M4", "messages": [{"role":"user","content":"ok"}],
                 "stream": stream})
            handler._effective_realm = lambda *args: "cn"
            handler._model_precheck = lambda *args, **kwargs: None
            handler._json = proxy.Handler._json.__get__(handler)
            handler.wfile = io.BytesIO()
            handler.end_headers = lambda: None
            headers = {}
            handler.send_header = headers.__setitem__
            handler.send_response = lambda code: setattr(handler, "status", code)
            with patch.object(proxy, "_open_v5_chat", side_effect=exc) as opened, \
                    patch.object(proxy, "_v5_enabled", return_value=True):
                handler.do_POST()
            opened.assert_called_once()
            self.assertEqual(handler.status, 403)
            row = persist.call_args.args[0]
            self.assertEqual(headers["X-Request-Id"], row["request_id"])
            self.assertEqual(row["upstream_code"], 5100013)
            self.assertEqual(row["transport"], "v5")
            self.assertNotIn("my-secret", str(row))
            self.assertNotIn(b"my-secret", handler.wfile.getvalue())
            self.assertTrue(self.a.ready(model="minimax-m4"))
            self.assertFalse(hasattr(proxy._request, "ctx"))

    def test_legacy_probe_data_survives_and_quota_is_account_wide(self):
        self.health.write_text(json.dumps({"models":{"cn":{"old":{"ok": True}}}}))
        probe.observe(self.a.uid, "cn", "MiniMax-M4", "ok")
        self.assertTrue(probe.health_for("old", "cn")["ok"])
        self.a.note_error("quota", code=4008, model="MiniMax-M4", cooldown=0)
        restored = accounts.Account(json.loads(Path(self.a.path).read_text()))
        self.assertFalse(restored.ready(model="GLM-5.4"))

    def test_v5_429_http_stream_and_buffer(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.a.clear_error()
                exc = HTTPError("https://fixture.invalid", 429, "limited",
                                {"Retry-After":"121"}, io.BytesIO(b'{"message":"slow down"}'))
                proxy.trae_v5._peek_http_error_body(exc)
                handler = MemoryHandler("/v1/chat/completions",
                    {"model":"MiniMax-M4", "messages":[{"role":"user","content":"ok"}],
                     "stream":stream})
                handler._effective_realm = lambda *args: "cn"
                handler._model_precheck = lambda *args, **kwargs: None
                with patch.object(proxy, "_open_v5_chat", side_effect=exc), \
                        patch.object(proxy, "record_error"), patch.object(proxy, "_v5_enabled", return_value=True):
                    handler.do_POST()
                exc.close()
                self.assertEqual(handler.status, 429)
                self.assertEqual(proxy.retry_after_seconds("minimax-m4", "cn"), 121)
                self.assertTrue(self.a.ready(model="glm-5.4"))

    def test_header_and_body_retry_delay(self):
        with HTTPError("https://fixture.invalid", 429, "slow", {"Retry-After":"79"},
                       io.BytesIO(b'{"retryAfterSeconds":11}')) as exc:
            self.assertEqual(trae_client._http_error(exc).retry_after, 79)
        self.assertEqual(errors.retry_seconds('{"retryAfterSeconds":11}'), 11)
        self.assertEqual(errors.retry_seconds("", {"Retry-After":"bad"}), 60)
        self.assertFalse(trae_client.classify_error(4011)["retryable"])

    def test_credentials_are_removed(self):
        for value in ("Cookie: sid=topsecret; x=extra", "Authorization: Bearer topsecret",
                      "X-Api-Key: topsecret", "refresh_token=topsecret", "api_key=topsecret",
                      '{"error":{"message":"Bearer topsecret", "cookie":"topsecret"}}'):
            self.assertNotIn("topsecret", errors.scrub(value))


if __name__ == "__main__":
    unittest.main()
