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



# ---------------------------------------------------------------------------------------------------
# Findings 1-6 from the review of ea50466
# ---------------------------------------------------------------------------------------------------
import os

from control_daemon.adapters import PuppyPiBridgeAdapter, PuppyPiLocalAdapter
from pave_runtime.lease import StopToken


class Finding1SerialDrainTests(unittest.TestCase):
    """device_connect awaits each command handler in a serial drain loop: a hung motion held up the estop."""

    def _fake_device_connect(self, captured):
        edge = types.ModuleType("device_connect_edge")
        drivers = types.ModuleType("device_connect_edge.drivers")
        dtypes = types.ModuleType("device_connect_edge.types")

        class DeviceDriver:
            def __init__(self):
                pass

            def _invalidate_caches(self):
                pass

        def rpc(name=None, labels=None):
            def deco(fn):
                fn._rpc_name = name or fn.__name__
                return fn
            return deco

        class Messaging:
            def __init__(self):
                self.cb = None

            async def subscribe(self, subject, callback=None, **kw):
                self.cb = callback

        class DeviceRuntime:
            def __init__(self, driver, device_id):
                self.driver = driver
                self.messaging = Messaging()
                self._tasks = set()
                captured["runtime"] = self

            def _track_task(self, task):
                self._tasks.add(task)
                return task

            async def _cmd_subscription(self):
                driver = self.driver

                async def on_msg(data, reply_subject=None):  # what the library's handler does
                    await getattr(driver, data)({})
                await self.messaging.subscribe("cmd", callback=on_msg)

            async def run(self):
                await self._cmd_subscription()
                queue = captured["queue"]
                while True:  # the library's drain loop: awaits each callback before taking the next message
                    msg = await queue.get()
                    if msg is None:
                        return
                    await self.messaging.cb(msg, None)

        drivers.DeviceDriver, drivers.rpc = DeviceDriver, rpc
        edge.DeviceRuntime = DeviceRuntime
        dtypes.DeviceIdentity = dtypes.DeviceStatus = lambda **kw: kw
        return {"device_connect_edge": edge, "device_connect_edge.drivers": drivers,
                "device_connect_edge.types": dtypes}

    def test_estop_overtakes_a_hung_motion_in_the_commands_drain_loop(self):
        from pave_runtime.seam_backends.dc_seam import DeviceConnectSeam

        adapter = Adapter()
        seen_at: dict = {}

        captured_modules = {}
        modules = self._fake_device_connect(captured_modules)
        queue_holder = {}

        async def runner():
            queue_holder["queue"] = asyncio.Queue()
            captured_modules["queue"] = queue_holder["queue"]
            serve = asyncio.ensure_future(DeviceConnectSeam().serve(adapter))
            await asyncio.sleep(0.2)
            await queue_holder["queue"].put("trot")
            await asyncio.sleep(0.3)
            t0 = time.monotonic()
            await queue_holder["queue"].put("estop")
            for _ in range(100):
                if adapter.estop_seen.is_set():
                    break
                await asyncio.sleep(0.02)
            seen_at["delay"] = (time.monotonic() - t0) if adapter.estop_seen.is_set() else None
            adapter.release.set()
            await queue_holder["queue"].put(None)
            await asyncio.wait_for(serve, 10)

        with mock.patch.dict(sys.modules, modules), mock.patch.object(lease_module, "STOP_LOCK_WAIT_S", 0.05):
            asyncio.run(runner())
        self.assertIsNotNone(seen_at["delay"], "estop never reached the adapter behind a hung motion")
        self.assertLess(seen_at["delay"], 1.0)


class Finding2And3CloseTests(unittest.TestCase):
    def test_first_stop_goes_out_immediately_and_repeats_while_a_motion_is_running(self):
        adapter = Adapter()
        adapter.capabilities = frozenset({"stop", "estop", "trot"})
        lease = BodyLease(ttl_s=5.0)
        dispatcher = BodyDispatcher(adapter, lease)
        dispatcher.submit("trot", {}, lambda s: None)
        self.assertTrue(adapter.in_trot.wait(2))
        times: list[float] = []
        orig = adapter.execute

        def timed(action, params):
            if action in ("stop", "estop"):
                times.append(time.monotonic())
            return orig(action, params)

        adapter.execute = timed
        t0 = time.monotonic()
        with mock.patch("pave_runtime.body_dispatch.CLOSE_REPEAT_S", 0.1):
            result = dispatcher.close(wait_s=0.55)
        adapter.release.set()
        self.assertFalse(result, "close() claimed success with a motion call still running")
        self.assertLess(times[0] - t0, 0.2, "the first STOP waited")
        self.assertGreaterEqual(len(times), 3, f"STOP not repeated while the motion ran: {times}")

    def test_close_returns_true_once_the_motion_call_returned_and_stop_is_confirmed(self):
        adapter = Adapter()
        lease = BodyLease(ttl_s=5.0)
        dispatcher = BodyDispatcher(adapter, lease)
        dispatcher.submit("trot", {}, lambda s: None)
        self.assertTrue(adapter.in_trot.wait(2))
        threading.Timer(0.3, adapter.release.set).start()
        with mock.patch("pave_runtime.body_dispatch.CLOSE_REPEAT_S", 0.1):
            self.assertTrue(dispatcher.close(wait_s=5))


class Finding4GuardTests(unittest.TestCase):
    def test_an_old_stop_does_not_release_a_newer_motions_guard(self):
        clock = FakeClock()
        lease = BodyLease(ttl_s=5.0, clock=clock)
        token = lease.begin_stop()  # the old estop begins and runs slowly
        self.assertIsInstance(token, StopToken)
        lease.arm("trot", {}, ttl_s=1.0, ok=False)  # meanwhile a newer motion half-starts and fails: guard
        lease.release_stale_guard(token.arm_seq)  # the old estop completes
        self.assertIsNotNone(lease.active_action(), "the old stop deleted the newer motion's guard")

    def test_a_guard_armed_before_the_stop_is_released_by_it(self):
        lease = BodyLease(ttl_s=5.0, clock=FakeClock())
        lease.arm("trot", {}, ttl_s=1.0, ok=False)
        token = lease.begin_stop()
        lease.release_stale_guard(token.arm_seq)
        self.assertIsNone(lease.active_action())

    def test_end_to_end_through_guarded_dispatch(self):
        clock = FakeClock()
        adapter = Adapter()
        adapter.release.set()
        lease = BodyLease(ttl_s=5.0, clock=clock)
        slow = threading.Event()
        started = threading.Event()
        real = adapter.execute

        def execute(action, params):
            if action == "estop":
                started.set()
                slow.wait(5)
            return real(action, params)

        adapter.execute = execute
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(e=guarded_dispatch(adapter, lease, "estop", {})), daemon=True)
        t.start()
        self.assertTrue(started.wait(2))
        adapter.execute = lambda a, p: AdapterActionResult(success=False, steps=[], error="half-started")
        guarded_dispatch(adapter, lease, "trot", {})  # arms an unhealthy guard (state unknown)
        self.assertIsNotNone(lease.active_action())
        slow.set()
        t.join(3)
        self.assertEqual(out["e"]["status"], "completed")
        self.assertIsNotNone(lease.active_action(), "the older estop released the newer motion's guard")


class Finding5CancelTests(unittest.TestCase):
    @staticmethod
    def _runner(calls):
        def capture(cmd, stdin_text=None):
            calls.append(cmd)
            return 0, json.dumps({"steps": [{"name": "s", "rc": 0}]})
        return capture

    def test_a_cancelled_motion_does_not_relaunch_over_the_fallback_path(self):
        calls: list = []

        class Bridge:
            def ping(self, timeout=None):
                return True, {"services_ready": True}

            def run_steps(self, steps, timeout=None):
                adapter.cancel_motion()  # the estop lands while the bridge call is out
                raise ConnectionError("bridge timed out")

        adapter = PuppyPiBridgeAdapter(runner=lambda c, s=None: 0, capture_runner=self._runner(calls),
                                       bridge_client=Bridge())
        result = adapter.execute("trot", {})
        self.assertFalse(result.success)
        self.assertEqual(calls, [], "the trot was re-sent over docker after the stop began")

    def test_a_motion_that_starts_after_the_cancel_runs_normally(self):
        calls: list = []
        adapter = PuppyPiLocalAdapter(runner=lambda c, s=None: 0, capture_runner=self._runner(calls))
        adapter.cancel_motion()
        self.assertTrue(adapter.execute("trot", {}).success)
        self.assertEqual(len(calls), 1)

    def test_stop_is_never_cancelled_and_a_repeat_stop_does_not_go_home(self):
        calls: list = []
        adapter = PuppyPiLocalAdapter(runner=lambda c, s=None: 0, capture_runner=self._runner(calls))
        adapter.cancel_motion()
        adapter.execute("stop", {})
        self.assertEqual(len(calls), 2, "a normal stop is the motion-stop exec plus go_home")
        calls.clear()
        adapter.execute("stop", {"repeat": True})
        self.assertEqual(len(calls), 1, "a repeat stop must not pose the body again")

    def test_a_stop_cancels_the_running_motion_through_the_dispatcher(self):
        adapter = Adapter()
        cancelled = []
        adapter.cancel_motion = lambda: cancelled.append(1)
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        dispatcher.submit("estop", {}, out.cb("e"))
        self.assertTrue(out.wait("e"))
        self.assertTrue(cancelled, "estop did not tell the adapter to cancel in-flight motion")
        cancelled.clear()
        dispatcher._arrive("stop")  # on ARRIVAL, before any stop worker is free to run it
        self.assertTrue(cancelled, "a queued stop did not cancel in-flight motion on arrival")
        dispatcher.close(wait_s=0)


class Finding6CloseRaceTests(unittest.TestCase):
    def test_a_motion_arriving_while_close_runs_never_executes(self):
        for entry in ("submit", "call"):
            adapter = Adapter()
            adapter.release.set()
            dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
            real_arrive = dispatcher._arrive

            def arrive(name, _real=real_arrive, _d=dispatcher):
                _d.close(wait_s=0)  # close() runs exactly between the closed-check and the epoch read
                return _real(name)

            dispatcher._arrive = arrive
            if entry == "submit":
                out = _Collector()
                dispatcher.submit("trot", {}, out.cb("t"))
                self.assertTrue(out.wait("t"))
                status = out.states["t"]["status"]
            else:
                status = asyncio.run(dispatcher.call("trot", {}))["status"]
            self.assertEqual(status, "rejected", entry)
            self.assertEqual(adapter.count("trot"), 0, f"a motion ran after close() via {entry}")


class SeamCliCaseTests(unittest.TestCase):
    def test_upper_case_stop_that_is_not_confirmed_exits_nonzero(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("seam_cli_mod", os.path.join(
            os.path.dirname(__file__), "..", "scripts", "seam_cli.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class FakeSeam:
            async def send(self, action, params=None, **kw):
                return {"status": "no_reply"}

        with mock.patch.object(mod, "create_seam_transport", lambda: FakeSeam()), \
                mock.patch.object(sys, "argv", ["seam_cli.py", "send", " STOP "]):
            self.assertEqual(mod.cli(), 5)



# ---------------------------------------------------------------------------------------------------
# N1-N8 from the review of 2b63ebe
# ---------------------------------------------------------------------------------------------------
import signal as _signal

from control_daemon.adapters import PuppyPiAdapter
from pave_runtime import body_dispatch as body_dispatch_module
from pave_runtime import shutdown as shutdown_module


class N1NoBusyLoopTests(unittest.TestCase):
    def test_a_failing_stop_with_nothing_in_flight_is_retried_once_per_interval(self):
        adapter = Adapter()
        adapter.capabilities = frozenset({"stop", "estop"})
        adapter.execute = lambda a, p: (adapter.calls.append(a), AdapterActionResult(success=False, steps=[], error="x"))[1]
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        with mock.patch.object(body_dispatch_module, "CLOSE_REPEAT_S", 0.1):
            self.assertFalse(dispatcher.close(wait_s=1.0))
        self.assertLessEqual(len(adapter.calls), 16, f"{len(adapter.calls)} STOPs in 1 s: a busy loop")
        self.assertGreaterEqual(len(adapter.calls), 5)


class N2StopMustFollowTheLandingTests(unittest.TestCase):
    def test_close_is_not_clean_when_the_stop_after_the_late_motion_fails(self):
        adapter = Adapter()
        adapter.capabilities = frozenset({"stop", "estop", "trot"})
        lease = BodyLease(ttl_s=5.0)
        dispatcher = BodyDispatcher(adapter, lease)
        dispatcher.submit("trot", {}, lambda s: None)
        self.assertTrue(adapter.in_trot.wait(2))
        real = adapter.execute

        def execute(action, params):
            if action in ("stop", "estop") and adapter.release.is_set():
                adapter.calls.append(action)
                return AdapterActionResult(success=False, steps=[], error="cannot stop now")
            return real(action, params)

        adapter.execute = execute
        threading.Timer(0.3, adapter.release.set).start()  # the motion lands after the first (good) STOP
        with mock.patch.object(body_dispatch_module, "CLOSE_REPEAT_S", 0.1):
            self.assertFalse(dispatcher.close(wait_s=1.0), "close() reported a clean stop that predates the landing")


class N2StopBeganAfterLandingTests(unittest.TestCase):
    def test_a_stop_that_began_before_the_motion_landed_does_not_make_close_clean(self):
        adapter = Adapter()
        adapter.capabilities = frozenset({"stop", "estop", "trot"})
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        landed: list[float] = []
        real = adapter.execute

        def execute(action, params):
            if action == "trot":
                result = real(action, params)
                landed.append(time.monotonic())  # the motion call has returned: the body may be moving now
                return result
            began = time.monotonic()
            time.sleep(0.25)  # a slow STOP: the motion lands while it is still running
            if landed and began >= landed[0]:
                return AdapterActionResult(success=False, steps=[], error="cannot stop the landed motion")
            return real(action, params)  # began before the landing: reports success, but says nothing about it

        adapter.execute = execute
        dispatcher.submit("trot", {}, lambda s: None)
        self.assertTrue(adapter.in_trot.wait(2))
        threading.Timer(0.1, adapter.release.set).start()
        with mock.patch.object(body_dispatch_module, "CLOSE_REPEAT_S", 0.05):
            self.assertFalse(dispatcher.close(wait_s=1.0),
                             "close() reported clean on a STOP that began before the motion landed")


class N3PuppyPiCancelTests(unittest.TestCase):
    def _adapter(self, calls, on_first=None):
        def runner(cmd, stdin=None):
            calls.append(cmd)
            if on_first and len(calls) == 1:
                on_first()
            return 0
        adapter = PuppyPiAdapter(runner=runner)
        return adapter

    def test_move_launches_nothing_more_once_a_stop_began(self):
        calls: list = []
        holder = {}
        adapter = self._adapter(calls, on_first=lambda: holder["a"].cancel_motion())
        holder["a"] = adapter
        result = adapter.execute("move", {"vx": 0.1, "yaw": 0.0})
        self.assertEqual(len(calls), 1, f"{len(calls)} commands ran after the estop: {calls}")
        self.assertFalse(result.success)

    def test_a_repeat_stop_does_not_go_home_and_a_normal_stop_does(self):
        calls: list = []
        adapter = self._adapter(calls)
        with mock.patch("time.sleep"):
            adapter.execute("stop", {})
            normal = len(calls)
            calls.clear()
            adapter.execute("stop", {"repeat": True})
        self.assertEqual(normal, 3)
        self.assertEqual(len(calls), 2)

    def test_the_stop_itself_is_never_cancelled(self):
        calls: list = []
        adapter = self._adapter(calls)
        adapter.cancel_motion()
        with mock.patch("time.sleep"):
            self.assertTrue(adapter.execute("stop", {}).success)
        self.assertEqual(len(calls), 3)


class N4HardStopRepeatTests(unittest.TestCase):
    def _stop(self, pgrep_rc):
        cmds: list = []

        def runner(cmd, stdin=None):
            cmds.append(cmd)
            return pgrep_rc if "pgrep" in cmd else 1  # pkill: nothing to kill

        def capture(cmd, stdin=None):
            return 1, ""  # the graceful motion-stop fails (gait already killed)

        adapter = PuppyPiLocalAdapter(runner=runner, capture_runner=capture)
        return adapter.execute("stop", {}), cmds

    def test_nothing_left_to_kill_and_no_gait_process_is_a_confirmed_stop(self):
        result, cmds = self._stop(pgrep_rc=1)
        self.assertTrue(result.success)
        self.assertTrue(any("[p]uppy_control" in c for c in cmds), "pgrep must not match its own command line")

    def test_nothing_killed_but_the_gait_is_still_running_is_a_failed_stop(self):
        result, _ = self._stop(pgrep_rc=0)
        self.assertFalse(result.success)


class N5CloseBoundTests(unittest.TestCase):
    def test_bad_values_fall_back_to_the_default(self):
        for raw, expected in (("", 30.0), ("abc", 30.0), ("-1", 30.0), ("inf", 30.0), ("nan", 30.0),
                              ("0", 0.0), ("2.5", 2.5), ("99999", 600.0)):
            with mock.patch.dict(os.environ, {"OPENPAVE_CLOSE_WAIT_S": raw}):
                self.assertEqual(body_dispatch_module._close_wait_s(), expected, raw)

    def test_a_hung_stop_does_not_stretch_the_wait(self):
        adapter = Adapter(hang_stop=True)
        adapter.capabilities = frozenset({"stop", "estop"})
        real = adapter.execute
        adapter.execute = lambda a, p: (adapter.release_stop.wait(10) and None) or real(a, p)
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        t0 = time.monotonic()
        self.assertFalse(dispatcher.close(wait_s=0.5))
        adapter.release_stop.set()
        self.assertLess(time.monotonic() - t0, 2.0)


class N6HoldSignalsTests(unittest.TestCase):
    def test_signals_stay_ignored_after_a_run_that_gave_up(self):
        old = {s: _signal.getsignal(s) for s in (_signal.SIGINT, _signal.SIGTERM, _signal.SIGHUP)}

        async def gave_up():
            shutdown_module.hold_signals()

        try:
            with mock.patch.object(shutdown_module, "_HOLD_SIGNALS", False):
                shutdown_module.run_with_graceful_shutdown(gave_up())
                self.assertEqual(_signal.getsignal(_signal.SIGTERM), _signal.SIG_IGN)
        finally:
            for sig, handler in old.items():
                _signal.signal(sig, handler)

    def test_signals_are_restored_after_a_normal_run(self):
        async def fine():
            return None

        before = _signal.getsignal(_signal.SIGTERM)
        shutdown_module.run_with_graceful_shutdown(fine())
        self.assertEqual(_signal.getsignal(_signal.SIGTERM), before)


class N7LibraryHooksTests(unittest.TestCase):
    def test_serve_refuses_a_runtime_without_the_hooks_it_relies_on(self):
        from pave_runtime.seam_backends.dc_seam import DeviceConnectSeam

        modules = Finding1SerialDrainTests()._fake_device_connect({"queue": None})
        del modules["device_connect_edge"].DeviceRuntime._cmd_subscription
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(RuntimeError, "_cmd_subscription"):
                asyncio.run(DeviceConnectSeam().serve(Adapter()))


class N8Tests(unittest.TestCase):
    def test_one_stop_cancels_motion_once_on_arrival_only(self):
        adapter = Adapter()
        adapter.release.set()
        cancels: list = []
        adapter.cancel_motion = lambda: cancels.append(1)
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        dispatcher.submit("estop", {}, out.cb("e"))
        self.assertTrue(out.wait("e"))
        self.assertEqual(len(cancels), 1, "a stop cancelled motion more than once (it could hit a newer motion)")
        dispatcher.close(wait_s=0)

    def test_the_first_stop_after_a_failed_start_is_not_a_repeat(self):
        clock = FakeClock()
        adapter = Adapter()
        seen: list = []

        def execute(action, params):
            seen.append((action, dict(params)))
            ok = action != "trot"
            return AdapterActionResult(success=ok, steps=[], error=None if ok else "half-started")

        adapter.execute = execute
        lease = BodyLease(ttl_s=5.0, clock=clock)
        guarded_dispatch(adapter, lease, "trot", {})  # fails: an unhealthy guard is armed
        clock.advance(lease.ttl_s + 0.1)
        lease.expire_if_due(adapter)
        self.assertIn(("stop", {}), seen, "the first stop after a failed start was treated as a repeat")
        clock.advance(RETRY_TTL_S + 0.1)
        seen.clear()
        adapter.execute = lambda a, p: (seen.append((a, dict(p))), AdapterActionResult(success=False, steps=[]))[1]
        lease.arm("trot", {}, ttl_s=RETRY_TTL_S, ok=False, retry=True)
        clock.advance(RETRY_TTL_S + 0.1)
        lease.expire_if_due(adapter)
        self.assertIn(("stop", {"repeat": True}), seen)

    def test_a_remote_client_cannot_mark_its_stop_as_a_repeat(self):
        adapter = Adapter()
        seen: list = []
        real = adapter.execute
        adapter.execute = lambda a, p: (seen.append((a, dict(p))), real(a, p))[1]
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        dispatcher.submit("stop", {"repeat": True}, out.cb("s"))
        self.assertTrue(out.wait("s"))
        self.assertEqual(seen[0], ("stop", {}))
        self.assertEqual(asyncio.run(dispatcher.call("stop", {"repeat": True}))["status"], "completed")
        self.assertEqual(seen[1], ("stop", {}))
        dispatcher.close(wait_s=0)

    def test_a_motion_queued_at_close_gets_an_answer_not_silence(self):
        adapter = Adapter()
        dispatcher = BodyDispatcher(adapter, BodyLease(ttl_s=5.0))
        out = _Collector()
        dispatcher.submit("trot", {}, out.cb("first"))
        self.assertTrue(adapter.in_trot.wait(2))
        dispatcher.submit("trot", {}, out.cb("queued"))  # waits behind the hung one on the motion worker
        threading.Timer(0.3, adapter.release.set).start()
        dispatcher.close(wait_s=1.0)
        self.assertTrue(out.wait("queued", 3), "a queued motion was cancelled without any reply")
        self.assertEqual(out.states["queued"]["status"], "preempted")
        self.assertEqual(adapter.count("trot"), 1, "the queued motion ran")

    def test_every_refusal_after_close_carries_the_request_id(self):
        dispatcher = BodyDispatcher(Adapter(), BodyLease(ttl_s=5.0))
        dispatcher.close(wait_s=0)
        state = asyncio.run(dispatcher.call("trot", {}, request_id="abc"))
        self.assertEqual((state["status"], state["request_id"]), ("rejected", "abc"))


if __name__ == "__main__":
    unittest.main()
