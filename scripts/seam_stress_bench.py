#!/usr/bin/env python3
"""Measure paced raw Zenoh round trips to an isolated OpenPAVE mock_arm body."""

from __future__ import annotations

import argparse
import csv
import json
import math
import multiprocessing
import os
import signal
import statistics
import sys
import threading
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.analyse_benchmark import percentile

FIELDS = (
    "trial", "seq", "brain_platform", "body_platform", "endpoint", "rate_rps",
    "max_in_flight", "warmup_seconds", "duration_seconds", "timeout_seconds",
    "setup_timeout_seconds", "abort_timeouts",
    "setup_ms", "scheduled_ms", "send_ms", "finish_ms", "scheduler_lag_ms",
    "in_flight_at_send", "correlation_id", "body_id", "published", "publish_ms",
    "status", "latency_ms", "error",
)
BODY_STATUSES = {"completed", "failed", "rejected", "unsupported"}
MAX_RECENT_IDS = 4096
HEALTH_CHECK_SECONDS = 0.1
CLEANUP_SECONDS = 3


class TrialError(RuntimeError):
    pass


@dataclass
class Slot:
    seq: int
    scheduled: float
    status: str = ""
    correlation_id: str = ""
    sent: float | None = None
    deadline: float = 0.0
    finish: float | None = None
    in_flight: int | None = None
    published: bool | None = None
    publish_ms: float | None = None
    error: str = ""

    @property
    def latency_ms(self):
        if self.status in {"completed", "failed"}:
            return (self.finish - self.sent) * 1000
        return None


class Requests:
    """Bound callback state to outstanding slots and a fixed history of settled IDs."""

    def __init__(self, max_in_flight, timeout, clock=time.monotonic, wait=None):
        self.limit = max_in_flight
        self.timeout = timeout
        self.clock = clock
        self.changed = threading.Condition()
        self.wait = self.changed.wait if wait is None else wait
        self.pending: dict[str, Slot] = {}
        self.recent: OrderedDict[str, str] = OrderedDict()
        self.diagnostics = Counter()
        self.peak = 0
        self.body_id = ""
        self.publish = None
        self.probe_id = ""
        self.probe_deadline = 0.0
        self.probe_bodies: dict[str, tuple] = {}

    def receive(self, raw, arrived):
        # The Zenoh wrapper takes arrived before copying or decoding the payload.
        with self.changed:
            try:
                state = json.loads(raw)
                correlation_id = state["correlation_id"]
                body_id = state["body_id"]
                action = state["action"]
                status = state["status"]
                if (not all(isinstance(v, str) and v for v in (correlation_id, body_id, action, status))
                        or status not in BODY_STATUSES):
                    raise ValueError("invalid reply fields")
                if state.get("error") is not None and not isinstance(state["error"], str):
                    raise ValueError("invalid error field")
            except (ValueError, TypeError, KeyError):
                self.diagnostics["malformed"] += 1
                return

            if correlation_id == self.probe_id and action == "lease_status":
                if arrived >= self.probe_deadline:
                    self.diagnostics["late"] += 1
                else:
                    detail = state.get("detail")
                    adapter = None
                    if status == "completed" and isinstance(detail, dict) and detail.get("body_id") == body_id:
                        adapter = detail.get("adapter")
                    if body_id in self.probe_bodies:
                        self.diagnostics["duplicate"] += 1
                        if self.probe_bodies[body_id] != (status, adapter):
                            self.probe_bodies[body_id] = ("conflicting replies", None)
                    elif len(self.probe_bodies) < 2:
                        self.probe_bodies[body_id] = (status, adapter)
                    self.changed.notify()
                return

            if self.body_id and body_id != self.body_id:
                self.diagnostics["wrong_body"] += 1
                return
            request = self.pending.get(correlation_id)
            previous = self.recent.get(correlation_id)
            if request is None and previous is None:
                self.diagnostics["unmatched"] += 1
            elif action != "stop":
                self.diagnostics["malformed"] += 1
            elif previous in {"completed", "failed"} or (request is not None and request.status in {"completed", "failed"}):
                self.diagnostics["duplicate"] += 1
            elif previous == "timeout" or (request is not None and arrived >= request.deadline):
                self.diagnostics["late"] += 1
            elif request is None or request.status:
                self.diagnostics["unmatched"] += 1
            else:
                request.status = "completed" if status == "completed" else "failed"
                request.finish = arrived
                if request.status == "failed":
                    request.error = (state.get("error") or status)[:512]
                self.changed.notify()

    def verify_body(self, setup_deadline, stopping, expected_body=None):
        with self.changed:
            if stopping() or self.clock() >= setup_deadline:
                raise TrialError("stopped before body verification could begin")
            self.probe_id = uuid.uuid4().hex
            self.probe_deadline = min(self.clock() + self.timeout, setup_deadline)
        payload = envelope("lease_status", self.probe_id, None)
        self.publish(payload)
        with self.changed:
            # Keep listening for the full probe window so a second body cannot win by racing.
            while len(self.probe_bodies) < 2 and not stopping():
                remaining = self.probe_deadline - self.clock()
                if remaining <= 0:
                    break
                self.wait(min(remaining, HEALTH_CHECK_SECONDS))
            if stopping():
                raise TrialError("interrupted during body verification")
            if not self.probe_bodies:
                raise TrialError("no body replied to lease_status before the deadline")
            if len(self.probe_bodies) != 1:
                raise TrialError("multiple bodies replied to lease_status; isolate the mock_arm body")
            body_id, response = next(iter(self.probe_bodies.items()))
            if response != ("completed", "mock_arm"):
                raise TrialError("lease_status did not verify a mock_arm adapter")
            if expected_body is not None and body_id != expected_body:
                raise TrialError("lease_status returned a different body ID than --body-id")
            self.body_id = body_id
            return body_id

    def send(self, slot, latest):
        slot.correlation_id = uuid.uuid4().hex
        payload = envelope("stop", slot.correlation_id, self.body_id)
        with self.changed:
            sent = self.clock()
            if sent >= latest:
                slot.status = "skipped_scheduler"
                slot.correlation_id = ""
                return False
            if len(self.pending) >= self.limit:
                slot.status = "skipped_concurrency"
                slot.correlation_id = ""
                return False
            slot.sent = sent
            slot.deadline = sent + self.timeout
            self.pending[slot.correlation_id] = slot
            slot.in_flight = len(self.pending)
            self.peak = max(self.peak, slot.in_flight)
        try:
            self.publish(payload)
        except Exception as exc:
            with self.changed:
                slot.published = False
                slot.status = "publish_error"
                slot.finish = self.clock()
                slot.error = f"{type(exc).__name__}: {exc}"[:512]
        else:
            slot.published = True
        slot.publish_ms = (self.clock() - slot.sent) * 1000
        return True

    def collect(self, now):
        with self.changed:
            ready = []
            for key, slot in list(self.pending.items()):
                if not slot.status and now >= slot.deadline:
                    slot.status = "timeout"
                    slot.finish = slot.deadline
                    slot.error = "no valid reply before deadline"
                if slot.status:
                    ready.append(slot)
                    del self.pending[key]
                    self.recent[key] = slot.status
                    if len(self.recent) > MAX_RECENT_IDS:
                        self.recent.popitem(last=False)
            return sorted(ready, key=lambda slot: slot.finish)

    def wait_for_work(self, until):
        with self.changed:
            now = self.clock()
            deadlines = [slot.deadline for slot in self.pending.values()]
            delay = min(until, now + HEALTH_CHECK_SECONDS, *deadlines) - now
            if delay > 0 and not any(slot.status for slot in self.pending.values()):
                self.wait(delay)


def envelope(action, correlation_id, body_id):
    return json.dumps({"action": action, "params": {}, "correlation_id": correlation_id,
                       "body_id": body_id}).encode("utf-8")


@contextmanager
def open_transport(requests, backend):
    with ExitStack() as stack:
        config = backend._config()
        # Use the explicit endpoint and avoid discovering unrelated peers on the LAN.
        config.insert_json5("mode", '"client"')
        config.insert_json5("scouting/multicast/enabled", "false")
        config.insert_json5("listen/endpoints", "[]")
        session = backend.zenoh.open(config)
        stack.callback(session.close)

        def on_state(sample):
            arrived = requests.clock()
            requests.receive(backend._payload_bytes(sample), arrived)

        sub = session.declare_subscriber(backend.STATE_KEY, on_state)
        stack.callback(sub.undeclare)
        pub = session.declare_publisher(backend.ACTION_KEY)
        stack.callback(pub.undeclare)
        requests.publish = pub.put
        yield


@dataclass
class Phase:
    start: float
    end: float
    reason: str = ""


def run_phase(requests, rate, duration, abort_timeouts, stopping, record, *, start=None):
    """Issue one slot at a time, then drain pending requests through their deadlines."""
    start = requests.clock() if start is None else start
    end = start + duration
    phase = Phase(start, end)
    period = 1 / rate
    count = math.ceil(duration * rate)
    index = 0
    consecutive_timeouts = 0
    while True:
        now = requests.clock()
        for slot in requests.collect(now):
            record(slot)
            consecutive_timeouts = consecutive_timeouts + 1 if slot.status == "timeout" else 0
            if consecutive_timeouts >= abort_timeouts and not phase.reason:
                phase.reason = f"{abort_timeouts} consecutive timeouts"
            if slot.status == "publish_error" and not phase.reason:
                phase.reason = "publish error"
        if stopping() and not phase.reason:
            phase.reason = "interrupted"
        if phase.reason:
            phase.end = min(phase.end, now)

        scheduled = start + index / rate
        if index < count and scheduled < phase.end:
            if scheduled <= now:
                slot = Slot(index + 1, scheduled)
                index += 1
                # Half-slot grace absorbs scheduling jitter while preventing catch-up bursts.
                latest = min(scheduled + period / 2, phase.end)
                if phase.reason or now >= latest:
                    slot.status = "skipped_scheduler"
                if slot.status or not requests.send(slot, latest):
                    record(slot)
                continue
            requests.wait_for_work(scheduled)
        elif requests.pending or now < phase.end:
            requests.wait_for_work(phase.end if now < phase.end else math.inf)
        else:
            return phase


class Results:
    def __init__(self):
        self.counts = Counter()
        self.published = 0
        self.completions: list[float] = []
        self.latencies: list[float] = []

    def record(self, slot):
        self.counts[slot.status] += 1
        self.published += slot.published is True
        if slot.status == "completed":
            self.completions.append(slot.finish)
            self.latencies.append(slot.latency_ms)

    def summary(self, phase):
        counts = self.counts
        elapsed = phase.end - phase.start
        scheduled = counts.total()
        skipped = counts["skipped_scheduler"] + counts["skipped_concurrency"]
        attempted = scheduled - skipped
        in_window = sum(phase.start <= finished < phase.end for finished in self.completions)
        return {
            "scheduled": scheduled, "attempted": attempted, "published": self.published,
            "completed": counts["completed"], "failed": counts["failed"] + counts["publish_error"],
            "body_failed": counts["failed"], "publish_errors": counts["publish_error"],
            "timeouts": counts["timeout"], "skipped": skipped,
            "scheduler_skips": counts["skipped_scheduler"], "concurrency_skips": counts["skipped_concurrency"],
            "send_rps": attempted / elapsed if elapsed > 0 else 0,
            "publish_rps": self.published / elapsed if elapsed > 0 else 0,
            "success_rps": in_window / elapsed if elapsed > 0 else 0,
            "completed_in_window": in_window, "completed_in_drain": counts["completed"] - in_window,
            "success_percent": 100 * counts["completed"] / attempted if attempted else None,
            "mean_ms": statistics.mean(self.latencies) if self.latencies else None,
            **{f"p{p}_ms": percentile(self.latencies, p) if self.latencies else None for p in (50, 95, 99)},
        }


def csv_row(settings, slot, start):
    def relative_ms(value):
        return None if value is None else round((value - start) * 1000, 3)

    latency = slot.latency_ms
    return {
        **settings, "seq": slot.seq, "scheduled_ms": relative_ms(slot.scheduled),
        "send_ms": relative_ms(slot.sent), "finish_ms": relative_ms(slot.finish),
        "scheduler_lag_ms": round((slot.sent - slot.scheduled) * 1000, 3) if slot.sent is not None else None,
        "in_flight_at_send": slot.in_flight, "correlation_id": slot.correlation_id,
        "published": slot.published,
        "publish_ms": round(slot.publish_ms, 3) if slot.publish_ms is not None else None,
        "status": slot.status,
        "latency_ms": round(latency, 3) if latency is not None else None, "error": slot.error,
    }


def print_summary(args, phase, summary, peak, diagnostics):
    def number(value):
        return "n/a" if value is None else f"{value:.3f}"

    print(f"[stress] measurement={phase.end - phase.start:.3f}s requested={args.rate:g} req/s "
          f"attempted={summary['send_rps']:.3f} req/s published={summary['publish_rps']:.3f} req/s "
          f"successful throughput={summary['success_rps']:.3f} req/s")
    print(f"[stress] scheduled={summary['scheduled']} attempted={summary['attempted']} "
          f"published={summary['published']} completed={summary['completed']} "
          f"failed={summary['failed']} (body={summary['body_failed']} publish={summary['publish_errors']}) "
          f"timeouts={summary['timeouts']} skipped={summary['skipped']} "
          f"(scheduler={summary['scheduler_skips']} concurrency={summary['concurrency_skips']})")
    success = summary["success_percent"]
    success_rate = "n/a" if success is None else f"{number(success)}%"
    print(f"[stress] completed in window={summary['completed_in_window']} "
          f"in drain={summary['completed_in_drain']} "
          f"success rate (completed / attempted)={success_rate} "
          f"peak in-flight={peak}")
    print("[stress] successful latency ms (including drain) "
          + " ".join(f"{name}={number(summary[name + '_ms'])}" for name in ("mean", "p50", "p95", "p99")))
    print("[stress] measurement and drain replies "
          + " ".join(f"{name}={diagnostics[name]}" for name in
                     ("duplicate", "late", "unmatched", "wrong_body", "malformed")))
    if phase.reason:
        print(f"[stress] aborted: {phase.reason}")
    print(f"[stress] CSV: {args.output}", flush=True)


def run_trial(args, stopping, phase_changed, backend):
    requests = Requests(args.max_in_flight, args.timeout_seconds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation keeps previous trials intact.
    with args.output.open("x", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        output.flush()
        begin = requests.clock()
        with ExitStack() as stack:
            try:
                stack.enter_context(open_transport(requests, backend))
                # Settle only once, before the bounded verification probe.
                time.sleep(0.5)
                body_id = requests.verify_body(begin + args.setup_timeout_seconds, stopping, args.body_id)
                setup_ms = (requests.clock() - begin) * 1000
                print(f"[stress] verified mock_arm body={body_id} setup={setup_ms:.3f} ms", flush=True)
                phase_changed("warm-up")
                if args.warmup_seconds:
                    warm = Results()
                    warm_phase = run_phase(requests, min(args.rate, 10), args.warmup_seconds,
                                           args.abort_timeouts, stopping, warm.record)
                    warm_summary = warm.summary(warm_phase)
                    print(f"[stress] warm-up attempted={warm_summary['attempted']} "
                          f"completed={warm_summary['completed']} timeouts={warm_summary['timeouts']} "
                          f"failed={warm_summary['failed']}", flush=True)
                    if warm_phase.reason or not warm_summary["completed"] or warm_summary["failed"] or warm_summary["timeouts"]:
                        raise TrialError(f"warm-up failed: {warm_phase.reason or 'check body reliability before measuring'}")

                with requests.changed:
                    before = requests.diagnostics.copy()
                    requests.peak = 0
                settings = {
                    "trial": uuid.uuid4().hex, "brain_platform": args.brain_platform,
                    "body_platform": args.body_platform, "endpoint": args.endpoint,
                    "rate_rps": args.rate, "max_in_flight": args.max_in_flight,
                    "warmup_seconds": args.warmup_seconds, "duration_seconds": args.duration_seconds,
                    "timeout_seconds": args.timeout_seconds, "setup_timeout_seconds": args.setup_timeout_seconds,
                    "abort_timeouts": args.abort_timeouts, "setup_ms": round(setup_ms, 3), "body_id": body_id,
                }
                results = Results()
                last_flush = requests.clock()

                def record(slot):
                    nonlocal last_flush
                    writer.writerow(csv_row(settings, slot, measured_from))
                    results.record(slot)
                    now = requests.clock()
                    if now - last_flush >= 0.25:
                        output.flush()
                        last_flush = now

                phase_changed("measurement")
                measured_from = requests.clock()
                phase = run_phase(requests, args.rate, args.duration_seconds, args.abort_timeouts,
                                  stopping, record, start=measured_from)
                output.flush()
                summary = results.summary(phase)
                with requests.changed:
                    diagnostics = requests.diagnostics - before
                print_summary(args, phase, summary, requests.peak, diagnostics)
                return 1 if phase.reason or summary["failed"] or summary["timeouts"] or not summary["completed"] else 0
            finally:
                phase_changed("cleanup")


def worker(args, stop, connection):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with connection:
        try:
            from pave_runtime.seam_backends import zenoh_seam

            return_code = run_trial(args, stop.is_set, connection.send, zenoh_seam)
        except Exception as exc:
            print(f"[stress] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return_code = 1
    sys.exit(return_code)


def supervise(args):
    """Bound synchronous native setup, publishing and cleanup in one worker per trial."""
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    stop = ctx.Event()
    process = ctx.Process(target=worker, args=(args, stop, writer))
    budgets = {
        "setup": args.setup_timeout_seconds,
        "warm-up": args.warmup_seconds + args.timeout_seconds + 1,
        "measurement": args.duration_seconds + args.timeout_seconds + 2,
        "cleanup": CLEANUP_SECONDS,
    }
    phase = "setup"
    interrupted = False

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        process.start()
        writer.close()
        deadline = time.monotonic() + budgets[phase]
        interrupt_deadline = math.inf
        listening = True
        while process.is_alive():
            if interrupted and not stop.is_set():
                stop.set()
                interrupt_deadline = time.monotonic() + args.timeout_seconds + CLEANUP_SECONDS
            remaining = min(deadline, interrupt_deadline) - time.monotonic()
            if remaining <= 0:
                print(f"[stress] aborted: watchdog expired during {phase}. "
                      "Any flushed CSV rows are partial results.", file=sys.stderr, flush=True)
                break
            wait = min(remaining, HEALTH_CHECK_SECONDS)
            if listening:
                if reader.poll(wait):
                    try:
                        phase = reader.recv()
                    except EOFError:
                        listening = False
                    else:
                        deadline = time.monotonic() + budgets[phase]
            else:
                process.join(wait)
        else:
            return 130 if interrupted else process.exitcode if process.exitcode in (0, 1) else 1
        return 130 if interrupted else 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        reader.close()
        writer.close()
        if process.pid is not None:
            if process.is_alive():
                process.kill()
            process.join(CLEANUP_SECONDS)
            if not process.is_alive():
                process.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rate", type=float, default=1, help="offered requests/second (default 1)")
    parser.add_argument("--max-in-flight", type=int, default=1, help="maximum outstanding requests (default 1)")
    parser.add_argument("--warmup-seconds", type=float, default=5, help="warm-up at up to 10 req/s (default 5)")
    parser.add_argument("--duration-seconds", type=float, default=15, help="measurement window (default 15)")
    parser.add_argument("--timeout-seconds", type=float, default=1, help="per-request deadline (default 1)")
    parser.add_argument("--setup-timeout-seconds", type=float, default=5, help="setup watchdog budget (default 5)")
    parser.add_argument("--abort-timeouts", type=int, default=3, help="abort after this many consecutive timeouts (default 3)")
    parser.add_argument("--body-id", help="require this body ID during verification")
    parser.add_argument("--brain-platform", default="unknown")
    parser.add_argument("--body-platform", default="unknown")
    parser.add_argument("--output", type=Path, required=True, help="new per-trial CSV file")
    args = parser.parse_args(argv)
    args.endpoint = os.environ.get("ZENOH_CONNECT", "")
    if not args.endpoint.startswith("tcp/") or len(args.endpoint) <= len("tcp/"):
        parser.error("set ZENOH_CONNECT to the single mock body TCP endpoint, e.g. tcp/PI5_IP:7447")
    if not (0.001 <= args.rate <= 1000 and 1 <= args.max_in_flight <= 256 and args.abort_timeouts >= 1):
        parser.error("require 0.001 <= --rate <= 1000, 1 <= --max-in-flight <= 256 and --abort-timeouts >= 1")
    if (not 0 <= args.warmup_seconds <= 3600 or not 0 < args.duration_seconds <= 3600
            or not 0 < args.timeout_seconds <= 60 or not 1 <= args.setup_timeout_seconds <= 60):
        parser.error("require warm-up in [0, 3600], duration in (0, 3600], reply timeout in (0, 60], and setup timeout in [1, 60]")
    if args.rate * args.duration_seconds > 1_000_000:
        parser.error("limit measurement to 1,000,000 slots per trial")
    return args


if __name__ == "__main__":
    sys.exit(supervise(parse_args()))
