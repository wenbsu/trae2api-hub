"""Offline regression tests for gateway admission and task cleanup."""
import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import trae_accounts as A
import trae_agent_v3 as V
import trae_client as C
import trae_probe as probe
import trae_proxy as P
import trae_tasks as tasks
from test_issue_v115 import FakeStream


class Admission(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(A, "_ACTIVE_POOL", None))
        self.pool = A.AccountPool(tmp.name, max_inflight=1)
        self.pool.queue_timeout = .5
        self.acc = A.Account(dict(uid="fixture", realm="intl", token="fixture"), directory=tmp.name)
        self.pool.accounts = [self.acc]
        self.enterContext(patch.object(P, "POOL", self.pool))
        self.enterContext(patch.object(P, "_breaker", P.ModelBreaker()))
        self.enterContext(patch.object(P, "build_trae_body", return_value={"messages":[]}))
        self.enterContext(patch.object(P, "pool_guard", return_value=(True, "", "")))
        self.enterContext(patch.object(P, "log"))
        self.enterContext(patch.object(probe, "observe"))
        self.payload = {"model":"gpt-4o", "messages":[{"role":"user", "content":"fixture"}]}

    def open(self):
        return P.open_upstream(self.payload, target_realm="intl")[0]

    def test_reserve_before_handshake_and_wake_after_close(self):
        opening, release = threading.Event(), threading.Event()
        counts = []
        def send(*args, **kw):
            counts.append(self.acc.inflight)
            opening.set()
            release.wait(2)
            return io.BytesIO()
        with patch.object(P, "trae_open_chat", side_effect=send), ThreadPoolExecutor(2) as ex:
            a = ex.submit(self.open)
            self.assertTrue(opening.wait(1))
            b = ex.submit(self.open)
            until = time.monotonic() + .3
            while not self.pool._waiters and time.monotonic() < until:
                time.sleep(.002)
            self.assertTrue(self.pool._waiters)
            release.set()
            first = a.result(1)
            self.assertFalse(b.done())
            first.close()
            second = b.result(1)
            first.close()
            self.assertEqual(self.acc.inflight, 1)
            second.close()
        self.assertEqual(counts, [1, 1])
        self.assertFalse(self.pool._leases)
        self.assertFalse(self.pool._waiters)
        self.assertEqual(self.acc.inflight, 0)

    def test_queue_timeout_and_nonblocking_probe(self):
        self.pool.queue_timeout = .02
        with patch.object(P, "trae_open_chat", return_value=io.BytesIO()) as send:
            with self.open():
                with self.assertRaises(P.RateLimited) as caught:
                    self.open()
                self.assertTrue(caught.exception.local_queue)
                with patch.object(P, "_probe_chat_once") as network:
                    with self.assertRaises(P.UpstreamStatus):
                        P._probe_chat(self.acc, "intl", "gpt-4o", [])
                    network.assert_not_called()
            send.assert_called_once()
        self.assertEqual(self.acc.inflight, 0)
        self.assertFalse(self.pool._waiters)
        self.assertFalse(P._breaker.states)

    def test_open_failure_and_guard_do_not_leak(self):
        with patch.object(P, "TRANSIENT_MAX_RETRIES", 0), patch.object(P, "trae_open_chat", side_effect=ValueError("fixture")):
            with self.assertRaises(P.UpstreamStatus):
                self.open()
        self.assertEqual(self.acc.inflight, 0)
        self.acc.clear_error()
        with patch.object(P, "pool_guard", return_value=(False, "quota", "fixture")):
            with self.assertRaises(P.QuotaBlocked):
                self.open()
        self.assertFalse(self.pool._leases)

    def test_full_queue_rejects_without_opening_or_cooling(self):
        self.pool.queue_limit = 0
        with self.pool.slot(self.acc), patch.object(P, "trae_open_chat") as send:
            with self.assertRaises(P.RateLimited) as caught:
                self.open()
            self.assertEqual(caught.exception.wait, 1)
            self.assertTrue(caught.exception.local_queue)
            send.assert_not_called()
        self.assertFalse(self.pool._leases)
        self.assertTrue(self.acc.ready(model="gpt-4o"))

    def test_reload_same_uid_cannot_open_twice(self):
        with patch.object(P, "trae_open_chat", return_value=io.BytesIO()):
            with self.open():
                self.pool.accounts = [A.Account(dict(uid="fixture", realm="intl", token="other"))]
                with self.assertRaises(A.SlotBusy):
                    self.pool.reserve("intl", "another", wait=False)
        self.assertEqual(self.acc.inflight, 0)

    def test_scheduled_and_group_probe_share_pause(self):
        key = ("intl", "gpt-4o")
        for i in range(P._breaker.threshold):
            P._breaker.refuse(key, str(i), "rate_limited")
        with patch.object(C, "chat_once") as send, patch.object(P, "trae_open_chat") as raw, \
                patch.object(C, "fetch_model_list", return_value=[{"name":"gpt-4o"}]), \
                patch.object(probe, "load_health", return_value={"models":{}}), \
                patch.object(probe, "save_health"), patch.object(probe, "health_for", return_value=None), \
                patch.object(tasks, "_record_run", return_value={}), \
                patch.object(P, "_probe_model_for_realm", return_value="gpt-4o"):
            result = tasks.task_model_probe(pool=self.pool, trigger="scheduler")
            self.assertFalse(result["ok"])
            row = P.Handler.__new__(P.Handler)._admin_test_account(self.acc)
            self.assertEqual(row["status"], 429)
            send.assert_not_called()
            raw.assert_not_called()
        self.assertIsNone(getattr(P._request, "ctx", None))

    def test_half_open_success_spaces_next_requests(self):
        gate = P.ModelBreaker(lambda: 100)
        gate.threshold = 1
        gate.gap = .15
        gate.base = 1
        key = ("cn", "one")
        gate.refuse(key, "fixture", "rate_limited")
        gate.clock = lambda: 102
        owner = object()
        self.assertEqual(gate.admit(key, owner), 0)
        gate.finish(key, owner, success=True)
        self.assertAlmostEqual(gate.recovery_delay(key), .15)
        self.assertAlmostEqual(gate.recovery_delay(key), .30)
        self.assertEqual(gate.recovery_delay(("cn", "other")), 0)
        gate.clock = lambda: 105
        self.assertEqual(gate.recovery_delay(key), 0)


class TaskRecovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(P, "_AGENT_V3_ABANDONED", {}))
        self.enterContext(patch.object(P, "_SOLO_V3_FALLBACK", {}))
        self.enterContext(patch.object(P, "log"))
        self.acc = A.Account(dict(uid="fixture", realm="cn", token="fixture"))
        self.enterContext(patch.object(P, "_account_view", return_value={}))
        self.enterContext(patch.object(P, "_agent_v3_effort", return_value=None))
        self.enterContext(patch.object(V, "build_task_body", side_effect=lambda *a,**k:k["session_scope"]))

    def build(self, model="glm-5.3"):
        return P._build_agent_v3_body(self.acc, {}, model, session_scope="tenant", explicit_session="s")

    def test_failed_cancellation_isolates_only_abandoned_session(self):
        before, turn = self.build()
        turn.task_id, turn.account = "unfinished", {"uid":"fixture"}
        with patch.object(V, "interrupt_task", return_value=False) as cancel:
            turn.interrupt_if_unfinished("disconnect")
            turn.interrupt_if_unfinished("disconnect")
            cancel.assert_called_once()
        self.assertFalse(turn.cancelled)
        self.assertEqual(turn.end_reason, "disconnect")
        after, _ = self.build()
        self.assertNotEqual(before, after)
        self.assertEqual(after, self.build()[0])
        self.assertEqual(before, self.build("other")[0])

    def test_successful_cancellation_or_rate_refusal_no_rotation(self):
        for reason, cancelled in (("disconnect", True), ("refused", False)):
            before, turn = self.build()
            turn.task_id, turn.account = "unfinished", {"uid":"fixture"}
            with patch.object(V, "interrupt_task", return_value=cancelled):
                turn.interrupt_if_unfinished(reason)
            self.assertEqual(before, self.build()[0])

    def test_pin_only_on_complete_valid_output(self):
        for tail in ([], [("error", {"code":4011,"message":"rate limit"})],
                     [("turn_completion", {"task_completion":True})]):
            _, turn = self.build()
            turn.on_valid_output = lambda: P._mark_solo_v3_fallback(self.acc, "GLM-5.3")
            stream = FakeStream([("thought", {"thought":"visible"})] + tail)
            stream.agent_v3_turn = turn
            if not tail or tail[0][0] == "error":
                with self.assertRaises(P.UpstreamStatus):
                    list(P._agent_v3_delta_stream(stream))
                self.assertFalse(P._solo_v3_fallback_active(self.acc, "glm-5.3"))
            else:
                list(P._agent_v3_delta_stream(stream))
                self.assertTrue(P._solo_v3_fallback_active(self.acc, "glm-5.3"))
                self.assertFalse(P._solo_v3_fallback_active(self.acc, "glm-5.2"))
                with patch.object(P.time, "monotonic", return_value=time.monotonic()+P._SOLO_V3_FALLBACK_TTL+1):
                    self.assertFalse(P._solo_v3_fallback_active(self.acc, "glm-5.3"))
