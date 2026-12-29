"""Body-side stop priority: F1 (callback transports), F5 (epoch before the lock wait), F7 (failed stop keeps
guarding), N5 (a motion is guarded while its adapter call runs).

Local-only: threads, fake adapters, fake clock. No hardware, no network, no zenoh.
"""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from control_daemon.adapters import AdapterActionResult
from pave_runtime import lease as lease_module
from pave_runtime.body_dispatch import BodyDispatcher
from pave_runtime.lease import RETRY_TTL_S, START_GUARD_TTL_S, BodyLease, guarded_dispatch


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class HangableAdapter:
    """``trot`` blocks until released; ``stop_fails`` makes the first N stops report failure."""

    name = "hangable"
    capabilities = frozenset({"stop", "estop", "home", "trot", "move"})

    def __init__(self, stop_fails: int = 0) -> None:
        self.release = threading.Event()
        self.in_trot = threading.Event()
        self.stop_seen = threading.Event()
        self.stop_fails = stop_fails
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def execute(self, action, params):
        with self._lock:
            self.calls.append(action)
        if action == "trot":
            self.in_trot.set()
            self.release.wait(10)
        if action in ("stop", "estop"):
            self.stop_seen.set()
            with self._lock:
                if self.stop_fails > 0:
                    self.stop_fails -= 1
                    return AdapterActionResult(success=False, steps=[], error="stop failed")
        return AdapterActionResult(success=True, steps=[])


def _wait_for(predicate, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class DispatcherStopPriorityTests(unittest.TestCase):
    """F1: the stop must not sit behind a hung motion on the transport's callback/worker thread."""

    def setUp(self):
        self.adapter = HangableAdapter()
        self.lease = BodyLease(ttl_s=5.0)
        self.dispatcher = BodyDispatcher(self.adapter, self.lease)
        self.replies: dict[str, dict] = {}
        self.done = {k: threading.Event() for k in ("m1", "m2", "estop")}

    def tearDown(self):
        self.adapter.release.set()
        self.dispatcher.close()

    def _submit(self, key, action, params=None):
        def on_state(state):
            self.replies[key] = state
            self.done[key].set()
        self.dispatcher.submit(action, params or {}, on_state)

    def test_estop_reaches_the_adapter_while_a_motion_is_hung_and_a_queued_motion_never_runs(self):
        self._submit("m1", "trot", {"a": 1})
        self.assertTrue(self.adapter.in_trot.wait(2))
        self._submit("m2", "trot", {"a": 2})  # queued behind m1 on the ordered motion worker
        time.sleep(0.1)
        t0 = time.monotonic()
        self._submit("estop", "estop")
        self.assertTrue(self.adapter.stop_seen.wait(1.0), "estop never reached the adapter")
        self.assertLess(time.monotonic() - t0, 0.8)
        self.adapter.release.set()
        self.assertTrue(self.done["m1"].wait(3) and self.done["m2"].wait(3) and self.done["estop"].wait(3))
        self.assertEqual(self.adapter.calls.count("trot"), 1, "the queued trot ran after the estop")
        self.assertEqual(self.replies["m1"]["status"], "preempted")
        self.assertEqual(self.replies["m2"]["status"], "preempted")
        self.assertIsNone(self.lease.active_action())

    def test_a_reply_callback_that_raises_does_not_kill_the_worker(self):
        def boom(_state):
            raise OSError("publisher closed")

        self.adapter.release.set()
        self.dispatcher.submit("trot", {}, boom)
        self._submit("m2", "home")
        self.assertTrue(self.done["m2"].wait(2), "the worker died after a failing reply callback")

    def test_after_close_a_stop_still_runs(self):
        self.dispatcher.close()
        self._submit("estop", "estop")
        self.assertTrue(self.done["estop"].wait(2))
        self.assertEqual(self.replies["estop"]["status"], "completed")


class EpochBeforeLockWaitTests(unittest.TestCase):
    """F5: a stop announces itself before it waits for the lock."""

    def test_stop_bumps_the_epoch_while_still_waiting_and_preempts_older_queued_motion(self):
        adapter = HangableAdapter()
        lease = BodyLease(ttl_s=5.0)
        results: dict = {}

        def call(key, action, params):
            results[key] = guarded_dispatch(adapter, lease, action, params)

        m1 = threading.Thread(target=call, args=("m1", "trot", {"a": 1}), daemon=True)
        m1.start()
        self.assertTrue(adapter.in_trot.wait(2))
        m2 = threading.Thread(target=call, args=("m2", "trot", {"a": 2}), daemon=True)
        m2.start()
        time.sleep(0.1)  # m2 is queued on the lock with its epoch already read
        epoch_before = lease.stop_epoch()
        with mock.patch.object(lease_module, "STOP_LOCK_WAIT_S", 3.0):
            stop = threading.Thread(target=call, args=("stop", "stop", {}), daemon=True)
            stop.start()
            self.assertTrue(_wait_for(lambda: lease.stop_epoch() > epoch_before),
                            "the stop did not bump the epoch before it got the lock")
            self.assertNotIn("stop", adapter.calls, "the stop already ran; the test is not exercising the wait")
            adapter.release.set()  # the hung motion returns DURING the stop's lock wait
            for t in (m1, m2, stop):
                t.join(5)
        self.assertEqual(adapter.calls.count("trot"), 1, "an older queued motion ran after the stop began")
        self.assertEqual(results["m2"]["status"], "preempted")
        self.assertIsNone(lease.active_action())


class FailedStopKeepsGuardingTests(unittest.TestCase):
    """F7: an unconfirmed stop must not leave a lease the brain can keep renewing."""

    def test_failed_stop_refuses_renewal_and_is_retried(self):
        clock = FakeClock()
        adapter = HangableAdapter(stop_fails=1)
        adapter.release.set()  # the trot itself must not hang in this test
        lease = BodyLease(ttl_s=5.0, clock=clock)
        started = guarded_dispatch(adapter, lease, "trot", {})
        lease_id = started["detail"]["lease_id"]
        self.assertEqual(guarded_dispatch(adapter, lease, "stop", {})["status"], "failed")
        self.assertIsNotNone(lease.active_action(), "a failed stop dropped all protection")
        self.assertEqual(lease.renew(lease_id)[0], False, "the brain can still renew after a failed stop")
        clock.advance(RETRY_TTL_S + 0.01)
        self.assertIsNotNone(lease.expire_if_due(adapter))
        self.assertEqual(adapter.calls.count("stop"), 2, "the stop was not retried")
        self.assertIsNone(lease.active_action())

    def test_failed_stop_with_nothing_armed_still_guards(self):
        clock = FakeClock()
        adapter = HangableAdapter(stop_fails=1)
        lease = BodyLease(ttl_s=5.0, clock=clock)
        self.assertEqual(guarded_dispatch(adapter, lease, "estop", {})["status"], "failed")
        self.assertIsNotNone(lease.active_action())
        clock.advance(RETRY_TTL_S + 0.01)
        lease.expire_if_due(adapter)
        self.assertEqual(adapter.calls.count("estop") + adapter.calls.count("stop"), 2)
        self.assertIsNone(lease.active_action())


class FirstMotionGuardTests(unittest.TestCase):
    """N5: the body is guarded while the first motion's adapter call is still running."""

    def test_hung_first_motion_ends_in_a_stop(self):
        clock = FakeClock()
        adapter = HangableAdapter()
        lease = BodyLease(ttl_s=5.0, clock=clock)
        out: dict = {}
        t = threading.Thread(
            target=lambda: out.update(state=guarded_dispatch(adapter, lease, "trot", {})), daemon=True)
        t.start()
        self.assertTrue(adapter.in_trot.wait(2))
        self.assertEqual(lease.active_action(), "trot", "no guard while the first motion runs")
        clock.advance(START_GUARD_TTL_S + 1)
        with mock.patch.object(lease_module, "STOP_LOCK_WAIT_S", 0.1):
            event = lease.expire_if_due(adapter)
        self.assertIsNotNone(event)
        self.assertIn("stop", adapter.calls, "the guard did not stop a hung first motion")
        adapter.release.set()
        t.join(3)
        self.assertEqual(out["state"]["status"], "preempted")
        self.assertIsNone(lease.active_action())

    def test_guard_is_replaced_by_the_real_lease_on_success(self):
        adapter = HangableAdapter()
        adapter.release.set()
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        state = guarded_dispatch(adapter, lease, "trot", {})
        self.assertEqual(state["status"], "completed")
        self.assertEqual(lease.renew(state["detail"]["lease_id"]), (True, "renewed"))

    def test_rejected_first_motion_leaves_no_guard(self):
        adapter = HangableAdapter()
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        state = guarded_dispatch(adapter, lease, "move", {"vx": 1e9})
        self.assertEqual(state["status"], "rejected")
        self.assertIsNone(lease.active_action())

    def test_rejected_motion_does_not_disturb_a_running_lease(self):
        adapter = HangableAdapter()
        adapter.release.set()
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        guarded_dispatch(adapter, lease, "trot", {})
        before = lease.lease_id()
        guarded_dispatch(adapter, lease, "move", {"vx": 1e9})
        self.assertEqual(lease.lease_id(), before)


if __name__ == "__main__":
    unittest.main()
