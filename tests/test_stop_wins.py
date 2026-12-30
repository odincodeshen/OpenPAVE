"""Blockers from the ea87ce0 review: renewals/stops must not starve estop (B1), a stop must keep winning
against a motion call still in flight (B2), shutdown must not leave motion running (B3), replies are matched by
request_id (H1) and a stop under way refuses renewals (H2).

Local-only: threads, fake adapters, fake clock, a fake zenoh module. No hardware, no network.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import types
import unittest
from unittest import mock

from control_daemon.adapters import AdapterActionResult
from pave_runtime import lease as lease_module
from pave_runtime.body_dispatch import BodyDispatcher
from pave_runtime.lease import RETRY_TTL_S, BodyLease, guarded_dispatch


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class Adapter:
    """``trot`` hangs until ``release``; with ``hang_stop`` a plain ``stop`` hangs until ``release_stop``."""

    name = "fake"
    capabilities = frozenset({"stop", "estop", "home", "trot", "move"})

    def __init__(self, hang_stop: bool = False) -> None:
        self.release = threading.Event()
        self.release_stop = threading.Event()
        self.in_trot = threading.Event()
        self.estop_seen = threading.Event()
        self.hang_stop = hang_stop
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def count(self, action: str) -> int:
        with self._lock:
            return self.calls.count(action)

    def execute(self, action, params):
        with self._lock:
            self.calls.append(action)
        if action == "trot":
            self.in_trot.set()
            self.release.wait(10)
        elif action == "stop" and self.hang_stop:
            self.release_stop.wait(10)
        elif action == "estop":
            self.estop_seen.set()
        return AdapterActionResult(success=True, steps=[])


def _wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


class _Collector:
    def __init__(self) -> None:
        self.states: dict[str, dict] = {}
        self.events: dict[str, threading.Event] = {}

    def cb(self, key):
        self.events[key] = threading.Event()

        def on_state(state):
            self.states[key] = state
            self.events[key].set()
        return on_state

    def wait(self, key, timeout=3.0):
        return self.events[key].wait(timeout)


class Blocker1EstopNotStarvedTests(unittest.TestCase):
    def tearDown(self):
        self.adapter.release.set()
        self.adapter.release_stop.set()
        self.dispatcher.close(wait_s=0)

    def test_renewals_do_not_queue_and_estop_still_gets_through(self):
        self.adapter = Adapter()
        lease = BodyLease(ttl_s=5.0)
        self.dispatcher = BodyDispatcher(self.adapter, lease)
        out = _Collector()
        self.dispatcher.submit("trot", {}, out.cb("trot"))
        self.assertTrue(self.adapter.in_trot.wait(2))  # the motion holds exec_lock
        for i in range(8):  # more renewals than there are stop workers
            self.dispatcher.submit("renew", {"lease_id": "x"}, out.cb(f"r{i}"))
        for i in range(8):
            self.assertTrue(out.wait(f"r{i}", 0.5), "a renewal waited behind the hung motion")
        t0 = time.monotonic()
        self.dispatcher.submit("estop", {}, out.cb("estop"))
        self.assertTrue(self.adapter.estop_seen.wait(1.0), "estop never reached the adapter")
        self.assertLess(time.monotonic() - t0, 0.8)

    def test_estop_has_its_own_worker_and_a_queued_stop_still_announces_itself(self):
        self.adapter = Adapter(hang_stop=True)
        lease = BodyLease(ttl_s=5.0)
        self.dispatcher = BodyDispatcher(self.adapter, lease, stop_workers=2)
        out = _Collector()
        with mock.patch.object(lease_module, "STOP_LOCK_WAIT_S", 0.05):
            self.dispatcher.submit("stop", {}, out.cb("s1"))
            self.dispatcher.submit("stop", {}, out.cb("s2"))
            self.assertTrue(_wait_for(lambda: self.adapter.count("stop") == 2), "stop workers not busy")
            epoch = lease.stop_epoch()
            self.dispatcher.submit("stop", {}, out.cb("s3"))  # no free stop worker: it queues
            self.assertGreater(lease.stop_epoch(), epoch, "a queued stop did not announce itself on arrival")
            self.dispatcher.submit("estop", {}, out.cb("estop"))
            self.assertTrue(self.adapter.estop_seen.wait(1.0), "estop starved by hung stops")


class Blocker2StopKeepsWinningTests(unittest.TestCase):
    def test_stop_is_repeated_until_the_in_flight_motion_returns(self):
        clock = FakeClock()
        adapter = Adapter()
        lease = BodyLease(ttl_s=5.0, clock=clock)
        out: dict = {}
        t = threading.Thread(
            target=lambda: out.update(m=guarded_dispatch(adapter, lease, "trot", {})), daemon=True)
        t.start()
        self.assertTrue(adapter.in_trot.wait(2))
        self.assertEqual(guarded_dispatch(adapter, lease, "estop", {})["status"], "completed")
        self.assertIsNotNone(lease.active_action(), "the estop left nothing guarding the in-flight motion")
        before = adapter.count("estop") + adapter.count("stop")
        clock.advance(RETRY_TTL_S + 0.01)
        with mock.patch.object(lease_module, "STOP_LOCK_WAIT_S", 0.05):
            self.assertIsNotNone(lease.expire_if_due(adapter))
        self.assertGreater(adapter.count("estop") + adapter.count("stop"), before, "STOP was not repeated")
        self.assertIsNotNone(lease.active_action(), "guard dropped while the motion call is still running")
        adapter.release.set()  # the motion call finally returns, AFTER the estop
        t.join(3)
        self.assertEqual(out["m"]["status"], "preempted")
        self.assertIsNone(lease.active_action(), "guard left armed after the motion returned and was stopped")

    def test_no_repeat_when_nothing_is_in_flight(self):
        adapter = Adapter()
        adapter.release.set()
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        guarded_dispatch(adapter, lease, "trot", {})
        guarded_dispatch(adapter, lease, "stop", {})
        self.assertIsNone(lease.active_action())


class Blocker3ShutdownTests(unittest.TestCase):
    def test_after_close_motions_are_refused_but_stops_run(self):
        adapter = Adapter()
        adapter.release.set()
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        dispatcher.close(wait_s=0)
        out = _Collector()
        dispatcher.submit("trot", {}, out.cb("trot"))
        dispatcher.submit("estop", {}, out.cb("estop"))
        self.assertTrue(out.wait("trot") and out.wait("estop"))
        self.assertEqual(out.states["trot"]["status"], "rejected")
        self.assertEqual(adapter.count("trot"), 0, "a motion ran after close()")
        self.assertEqual(out.states["estop"]["status"], "completed")

    def test_a_motion_still_running_at_close_is_preempted_and_stopped_when_it_returns(self):
        adapter = Adapter()
        lease = BodyLease(ttl_s=5.0)
        dispatcher = BodyDispatcher(adapter, lease)
        out = _Collector()
        dispatcher.submit("trot", {}, out.cb("trot"))
        self.assertTrue(adapter.in_trot.wait(2))
        t0 = time.monotonic()
        dispatcher.close(wait_s=0.3)
        self.assertLess(time.monotonic() - t0, 1.5, "close() did not bound its wait")
        adapter.release.set()  # the motion lands after close()
        self.assertTrue(out.wait("trot"))
        self.assertEqual(out.states["trot"]["status"], "preempted")
        self.assertGreaterEqual(adapter.count("stop"), 1, "a late motion was not stopped again")
        self.assertIsNone(lease.active_action())

    def test_close_waits_for_a_motion_that_returns_soon(self):
        adapter = Adapter()
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        dispatcher.submit("trot", {}, out.cb("trot"))
        self.assertTrue(adapter.in_trot.wait(2))
        threading.Timer(0.2, adapter.release.set).start()
        t0 = time.monotonic()
        dispatcher.close(wait_s=3.0)
        waited = time.monotonic() - t0
        self.assertGreaterEqual(waited, 0.15)
        self.assertLess(waited, 2.0)


class H2RenewalRefusedWhileStoppingTests(unittest.TestCase):
    def test_a_stop_that_has_begun_refuses_renewals(self):
        adapter = Adapter()
        adapter.release.set()
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        lease_id = guarded_dispatch(adapter, lease, "trot", {})["detail"]["lease_id"]
        self.assertEqual(lease.renew(lease_id), (True, "renewed"))
        lease.begin_stop()
        self.assertEqual(lease.renew(lease_id), (False, "failed"))


class H1RequestIdTests(unittest.TestCase):
    def test_every_reply_echoes_the_request_id(self):
        adapter = Adapter()
        adapter.release.set()
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        for key, action in (("trot", "trot"), ("renew", "renew"), ("stop", "stop"), ("bad", "move")):
            params = {"vx": 1e9} if key == "bad" else ({"lease_id": "nope"} if key == "renew" else {})
            dispatcher.submit(action, params, out.cb(key), request_id=f"id-{key}")
            self.assertTrue(out.wait(key))
            self.assertEqual(out.states[key]["request_id"], f"id-{key}", key)
        dispatcher.close(wait_s=0)

    def _fake_zenoh(self, reply_plan):
        """A zenoh whose publisher answers each put() with the replies ``reply_plan(request)`` returns."""
        mod = types.ModuleType("zenoh")
        subs: dict = {}

        class Sample:
            def __init__(self, payload):
                self.payload = payload

        class Pub:
            def put(self, payload):
                request = json.loads(payload)
                for state in reply_plan(request):
                    for cb in subs.values():
                        cb(Sample(json.dumps(state).encode()))

        class Session:
            def declare_subscriber(self, key, cb):
                subs[key] = cb

            def declare_publisher(self, key):
                return Pub()

            def close(self):
                pass

        mod.Config = lambda: types.SimpleNamespace(insert_json5=lambda *a: None)
        mod.open = lambda conf: Session()
        return mod

    def _send(self, plan, timeout=0.3):
        sys.modules.pop("pave_runtime.seam_backends.zenoh_seam", None)
        with mock.patch.dict(sys.modules, {"zenoh": self._fake_zenoh(plan)}):
            from pave_runtime.seam_backends.zenoh_seam import ZenohSeam
            with mock.patch("asyncio.sleep", new=_fast_sleep):
                return asyncio.run(ZenohSeam().send("stop", {}, timeout=timeout))

    def test_another_clients_completed_reply_does_not_confirm_my_stop(self):
        state = self._send(lambda req: [{"status": "completed", "request_id": "someone-else", "action": "home"}])
        self.assertEqual(state["status"], "no_reply")

    def test_my_reply_is_found_among_other_clients_replies(self):
        def plan(req):
            return [{"status": "completed", "request_id": "other"},
                    {"status": "failed", "request_id": req["request_id"], "error": "mine"}]

        state = self._send(plan)
        self.assertEqual((state["status"], state["error"]), ("failed", "mine"))

    def test_a_reply_without_a_request_id_is_not_accepted(self):
        self.assertEqual(self._send(lambda req: [{"status": "completed"}])["status"], "no_reply")


_real_sleep = asyncio.sleep


async def _fast_sleep(delay, *a, **k):
    await _real_sleep(min(delay, 0.01))


if __name__ == "__main__":
    unittest.main()
