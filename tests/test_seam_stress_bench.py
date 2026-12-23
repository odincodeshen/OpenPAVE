"""Deterministic stress benchmark tests and an opt-in local Zenoh smoke test."""

import contextlib
import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import seam_stress_bench as bench


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def respond(requests, payload, *, at=None, body_id="mock-id", **fields):
    action = json.loads(payload)
    state = {
        "action": action["action"], "correlation_id": action["correlation_id"], "status": "completed",
        "body_id": body_id, "detail": {"body_id": body_id, "adapter": "mock_arm"}, **fields,
    }
    requests.receive(json.dumps(state), requests.clock() if at is None else at)


class SchedulerTests(unittest.TestCase):
    def make_requests(self, limit=1, timeout=1):
        clock = Clock()
        requests = bench.Requests(limit, timeout, clock, clock.advance)
        requests.body_id = "mock-id"
        return clock, requests

    def test_rate_and_unique_ids(self):
        clock, requests = self.make_requests()
        sent = []

        def publish(payload):
            sent.append((clock(), json.loads(payload)))
            respond(requests, payload)

        requests.publish = publish
        rows = []
        phase = bench.run_phase(requests, 4, 1, 3, lambda: False, rows.append)
        self.assertEqual(phase.end, 1)
        self.assertEqual([when for when, _ in sent], [0, .25, .5, .75])
        self.assertEqual([slot.status for slot in rows], ["completed"] * 4)
        self.assertEqual(len({p["correlation_id"] for _, p in sent}), 4)
        self.assertTrue(all(p["body_id"] == "mock-id" and p["action"] == "stop"
                            and p["params"] == {} for _, p in sent))

    def test_in_flight_cap_skips_and_drain_counts(self):
        _, requests = self.make_requests(limit=2, timeout=1)
        requests.publish = lambda payload: None
        rows = []
        phase = bench.run_phase(requests, 4, 1, 3, lambda: False, rows.append)
        self.assertEqual(requests.peak, 2)
        self.assertEqual([(r.seq, r.status) for r in sorted(rows, key=lambda r: r.seq)],
                         [(1, "timeout"), (2, "timeout"), (3, "skipped_concurrency"), (4, "skipped_concurrency")])
        self.assertEqual(phase.reason, "")
        self.assertFalse(requests.pending)

    def test_slow_publish_skips_missed_slots_without_burst(self):
        clock, requests = self.make_requests()
        sent = []

        def publish(payload):
            sent.append(clock())
            respond(requests, payload)
            if len(sent) == 1:
                clock.advance(.625)

        requests.publish = publish
        rows = []
        bench.run_phase(requests, 4, 1, 3, lambda: False, rows.append)
        self.assertEqual(sent, [0, .75])
        self.assertEqual({slot.seq for slot in rows if slot.status == "skipped_scheduler"}, {2, 3})

    def test_abort_preserves_elapsed_slots_and_drains(self):
        _, requests = self.make_requests(timeout=.25)
        sends = []
        requests.publish = sends.append
        rows = []
        phase = bench.run_phase(requests, 2, 10, 2, lambda: False, rows.append)
        self.assertEqual(phase.reason, "2 consecutive timeouts")
        self.assertEqual(phase.end, .75)
        self.assertEqual(len(sends), 2)
        self.assertEqual([r.status for r in rows], ["timeout", "timeout"])
        self.assertEqual(requests.pending, {})

    def test_publish_error_aborts(self):
        _, requests = self.make_requests()

        def publish(payload):
            raise OSError("closed")

        requests.publish = publish
        rows = []
        phase = bench.run_phase(requests, 1, 10, 3, lambda: False, rows.append)
        self.assertEqual(phase.reason, "publish error")
        self.assertEqual(rows[0].status, "publish_error")
        self.assertFalse(rows[0].published)
        self.assertIn("closed", rows[0].error)

    def test_interrupt_stops_scheduling_and_drains(self):
        clock, requests = self.make_requests(timeout=.5)
        sent = []
        requests.publish = sent.append
        rows = []
        phase = bench.run_phase(requests, 1, 10, 3, lambda: clock() >= .2, rows.append)
        self.assertEqual(phase.reason, "interrupted")
        self.assertEqual(len(sent), 1)
        self.assertEqual(rows[0].status, "timeout")


class CorrelationTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.requests = bench.Requests(3, .5, self.clock, self.clock.advance)
        self.requests.body_id = "mock-id"
        self.sent = []
        self.requests.publish = self.sent.append

    def send(self, seq):
        slot = bench.Slot(seq, self.clock())
        self.assertTrue(self.requests.send(slot, self.clock() + .25))
        return slot

    def test_out_of_order_callback_time_and_duplicates(self):
        first = self.send(1)
        self.clock.advance(.125)
        second = self.send(2)
        respond(self.requests, self.sent[1], at=.25)
        respond(self.requests, self.sent[1], at=.30)
        respond(self.requests, self.sent[0], at=.375)
        ready = self.requests.collect(.5)
        self.assertEqual(ready, [second, first])
        self.assertEqual(second.latency_ms, 125)
        self.assertEqual(first.latency_ms, 375)
        respond(self.requests, self.sent[0], at=.6)
        self.assertEqual(self.requests.diagnostics["duplicate"], 2)

    def test_timeout_late_wrong_body_unmatched_and_malformed(self):
        slot = self.send(1)
        payload = self.sent[0]
        respond(self.requests, payload, body_id="different")
        respond(self.requests, payload, correlation_id="unknown")
        respond(self.requests, payload, action="lease_status")
        for raw in (b"not JSON", b"[]", b'{"correlation_id":[]}', b"\xff"):
            self.requests.receive(raw, .1)
        respond(self.requests, payload, at=.5)
        self.assertEqual(self.requests.collect(.5), [slot])
        self.assertEqual(slot.status, "timeout")
        self.assertIsNone(slot.latency_ms)
        respond(self.requests, payload, at=.75)
        self.assertEqual(self.requests.diagnostics, {
            "wrong_body": 1, "unmatched": 1, "malformed": 5, "late": 2,
        })

    def test_body_failure_keeps_timing_and_error(self):
        slot = self.send(1)
        respond(self.requests, self.sent[0], at=.25, status="unsupported", error="unknown action")
        self.requests.collect(.3)
        self.assertEqual((slot.status, slot.latency_ms, slot.error), ("failed", 250, "unknown action"))

    def test_history_evicts_old_ids(self):
        with patch.object(bench, "MAX_RECENT_IDS", 1):
            for seq in (1, 2):
                self.send(seq)
                respond(self.requests, self.sent[-1])
                self.requests.collect(self.clock())
        respond(self.requests, self.sent[0])
        self.assertEqual(len(self.requests.recent), 1)
        self.assertEqual(self.requests.diagnostics["unmatched"], 1)

    def test_probe_rejects_absent_wrong_ambiguous_and_unexpected_bodies(self):
        for case, message in (("absent", "no body"), ("physical", "verify a mock_arm"),
                              ("ambiguous", "multiple bodies"), ("unexpected", "different body ID")):
            with self.subTest(case=case):
                clock = Clock()
                requests = bench.Requests(1, 1, clock, clock.advance)

                def publish(payload):
                    self.assertEqual(json.loads(payload)["action"], "lease_status")
                    if case == "absent":
                        return
                    if case == "physical":
                        respond(requests, payload, detail={"adapter": "gpio_servo", "body_id": "mock-id"})
                    else:
                        respond(requests, payload)
                    if case == "ambiguous":
                        respond(requests, payload, body_id="another")

                requests.publish = publish
                with self.assertRaisesRegex(bench.TrialError, message):
                    requests.verify_body(5, lambda: False, "expected" if case == "unexpected" else None)
                self.assertFalse(requests.body_id)


class FakeBackend:
    ACTION_KEY = "openpave/action"
    STATE_KEY = "openpave/action_state"
    _config = staticmethod(lambda: SimpleNamespace(insert_json5=lambda *args: None))
    _payload_bytes = staticmethod(lambda sample: sample)

    def __init__(self, fail_publisher=False):
        self.lifecycle = []
        self.payloads = []
        self.fail_publisher = fail_publisher
        self.zenoh = SimpleNamespace(open=self.open)

    def open(self, config):
        self.lifecycle.append("open session")
        return self

    def close(self):
        self.lifecycle.append("close session")

    def declare_subscriber(self, key, callback):
        self.lifecycle.append("declare subscriber")
        self.on_state = callback
        return SimpleNamespace(undeclare=lambda: self.lifecycle.append("undeclare subscriber"))

    def declare_publisher(self, key):
        if self.fail_publisher:
            raise RuntimeError("cannot declare publisher")
        self.lifecycle.append("declare publisher")
        return SimpleNamespace(put=self.put, undeclare=lambda: self.lifecycle.append("undeclare publisher"))

    def put(self, payload):
        action = json.loads(payload)
        self.payloads.append(action)
        state = {"correlation_id": action["correlation_id"], "action": action["action"], "status": "completed",
                 "body_id": "mock-id", "detail": {"body_id": "mock-id", "adapter": "mock_arm"}}
        self.on_state(json.dumps(state).encode())


class TrialTests(unittest.TestCase):
    def test_one_session_all_phases_and_csv(self):
        clock = Clock()
        requests = bench.Requests(1, .25, clock, clock.advance)
        backend = FakeBackend()
        phases = []
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ZENOH_CONNECT": "tcp/localhost:7447"}):
            output = Path(temp) / "stress.csv"
            args = bench.parse_args(["--rate", "2", "--warmup-seconds", ".5", "--duration-seconds", "1",
                                     "--timeout-seconds", ".25", "--output", str(output)])
            console = io.StringIO()
            with patch.object(bench, "Requests", return_value=requests), patch.object(bench.time, "sleep", clock.advance):
                with contextlib.redirect_stdout(console):
                    self.assertEqual(bench.run_trial(args, lambda: False, phases.append, backend), 0)
                    with self.assertRaises(FileExistsError):
                        bench.run_trial(args, lambda: False, phases.append, backend)
            with output.open(newline="") as file:
                csv_reader = csv.DictReader(file)
                self.assertEqual(tuple(csv_reader.fieldnames), bench.FIELDS)
                rows = list(csv_reader)
        self.assertEqual(phases, ["warm-up", "measurement", "cleanup"])
        self.assertEqual(backend.lifecycle, ["open session", "declare subscriber", "declare publisher",
                                             "undeclare publisher", "undeclare subscriber", "close session"])
        self.assertEqual([p["action"] for p in backend.payloads], ["lease_status", "stop", "stop", "stop"])
        self.assertEqual([r["seq"] for r in rows], ["1", "2"])
        self.assertEqual([r["scheduled_ms"] for r in rows], ["0.0", "500.0"])
        self.assertTrue(all(r["body_id"] == "mock-id" and r["published"] == "True" for r in rows))
        self.assertIn("warm-up attempted=1 completed=1", console.getvalue())
        self.assertIn("scheduled=2 attempted=2 published=2 completed=2", console.getvalue())

    def test_partial_setup_cleans_up_subscriber_and_session(self):
        backend = FakeBackend(fail_publisher=True)
        with self.assertRaisesRegex(RuntimeError, "cannot declare"):
            with bench.open_transport(bench.Requests(1, 1), backend):
                self.fail("cannot use partially opened transport")
        self.assertEqual(backend.lifecycle, ["open session", "declare subscriber",
                                             "undeclare subscriber", "close session"])

    def test_summary_denominators_and_drain_and_csv_blanks(self):
        results = bench.Results()
        rows = [
            bench.Slot(1, 10, "completed", sent=10, finish=10.125, published=True),
            bench.Slot(2, 10.75, "completed", sent=10.875, finish=11.125, published=True),
            bench.Slot(3, 10.8, "timeout", sent=10.8, finish=11.8, published=True),
            bench.Slot(4, 10.9, "skipped_concurrency"),
            bench.Slot(5, 10.92, "publish_error", sent=10.92, finish=10.93, published=False),
        ]
        for row in rows:
            results.record(row)
        metrics = results.summary(bench.Phase(10, 11))
        self.assertEqual(metrics["success_percent"], 50)
        self.assertEqual(metrics["send_rps"], 4)
        self.assertEqual(metrics["publish_rps"], 3)
        self.assertEqual(metrics["success_rps"], 1)
        self.assertEqual(metrics["completed_in_drain"], 1)
        self.assertEqual(metrics["publish_errors"], 1)
        self.assertEqual(metrics["timeouts"], 1)
        self.assertEqual(metrics["skipped"], 1)
        self.assertEqual(metrics["mean_ms"], 187.5)
        self.assertEqual(metrics["p50_ms"], 187.5)
        self.assertEqual(metrics["p95_ms"], 243.75)
        self.assertEqual(metrics["p99_ms"], 248.75)
        row = bench.csv_row({}, rows[1], 10)
        self.assertEqual((row["scheduler_lag_ms"], row["latency_ms"], row["finish_ms"]), (125, 250, 1125))
        self.assertIsNone(bench.csv_row({}, rows[3], 10)["send_ms"])

    def test_invalid_configuration(self):
        with patch.dict(os.environ, {"ZENOH_CONNECT": "tcp/localhost:7447"}):
            for flag, value in (("--rate", "nan"), ("--duration-seconds", "0"), ("--max-in-flight", "0"),
                                ("--timeout-seconds", "inf"), ("--abort-timeouts", "0")):
                with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        bench.parse_args(["--output", "x.csv", flag, value])
                    self.assertEqual(error.exception.code, 2)


def stall_worker(args, stop, connection):
    with connection:
        if args.phase == "cleanup":
            connection.send("cleanup")
        time.sleep(30)


class WatchdogTests(unittest.TestCase):
    def test_watchdog_stops_a_worker_stalled_in_setup_or_cleanup(self):
        for phase in ("setup", "cleanup"):
            args = SimpleNamespace(phase=phase, setup_timeout_seconds=.5 if phase == "setup" else 5,
                                   warmup_seconds=0,
                                   timeout_seconds=1, duration_seconds=1)
            with self.subTest(phase=phase), patch.object(bench, "worker", stall_worker):
                with patch.object(bench, "CLEANUP_SECONDS", .3):
                    console = io.StringIO()
                    with contextlib.redirect_stderr(console):
                        self.assertEqual(bench.supervise(args), 1)
            self.assertIn(f"watchdog expired during {phase}", console.getvalue())


@unittest.skipUnless(os.getenv("OPENPAVE_TEST_ZENOH_LOOPBACK") == "1" and importlib.util.find_spec("zenoh"),
                     "set OPENPAVE_TEST_ZENOH_LOOPBACK=1 with eclipse-zenoh installed")
class LoopbackTests(unittest.TestCase):
    def test_cli_with_real_mock_body(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        endpoint = f"tcp/127.0.0.1:{port}"
        env = {**os.environ, "ROBOT_ADAPTER": "mock_arm", "SEAM_TRANSPORT": "raw_zenoh",
               "ZENOH_LISTEN": endpoint}
        env.pop("ZENOH_CONNECT", None)
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "body.log"
            output = Path(temp) / "stress.csv"
            with log.open("w", encoding="utf-8") as body_log:
                body = subprocess.Popen([sys.executable, "-u", "scripts/seam_cli.py", "serve"],
                                        env=env, stdout=body_log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 5
                    while "adapter=mock_arm" not in log.read_text():
                        if body.poll() is not None or time.monotonic() >= deadline:
                            self.fail(log.read_text())
                        time.sleep(.025)
                    env["ZENOH_CONNECT"] = endpoint
                    env.pop("ZENOH_LISTEN")
                    result = subprocess.run(
                        [sys.executable, "scripts/seam_stress_bench.py", "--rate", "4",
                         "--max-in-flight", "2", "--warmup-seconds", ".5", "--duration-seconds", "1",
                         "--output", str(output)], env=env, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr + log.read_text())
                    self.assertIn("scheduled=4 attempted=4 published=4 completed=4", result.stdout)
                    with output.open(newline="") as file:
                        rows = list(csv.DictReader(file))
                    self.assertEqual(len({row["trial"] for row in rows}), 1)
                    self.assertEqual(len({row["body_id"] for row in rows}), 1)
                    self.assertEqual(len({row["correlation_id"] for row in rows}), 4)
                    self.assertTrue(all(row["status"] == "completed" for row in rows))
                finally:
                    body.terminate()
                    try:
                        body.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        body.kill()
                        body.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
