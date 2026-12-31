"""Run body actions so that a stop never waits behind a motion.

A transport callback (raw_zenoh) or RPC handler (device_connect) must not run ``guarded_dispatch`` inline: a
hung motion call would hold the callback thread, and the stop that arrives next would sit in the same queue.
This runs stop-class verbs on their own workers at once and everything else on one ordered worker.

Two things happen when a request ARRIVES, not when a worker gets to it:

- the stop epoch is read (so a motion queued before a stop is preempted by it), and
- a stop announces itself (``begin_stop``: epoch bump, renewals refused) even if every stop worker is busy.

``renew`` never waits for a worker at all: it only touches lease state.
"""

from __future__ import annotations

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pave_runtime.capability_schema import now_iso
from pave_runtime.lease import (
    RELEASING_ACTIONS,
    RENEW_ACTION,
    BodyLease,
    _action_name,
    _cancel_motion,
    guarded_dispatch,
)

# How long close() keeps STOPping a body whose motion call has not returned before it gives up and reports it.
# (A motion call can legitimately run for minutes on a real adapter; shutdown has to outlast it or say so.)
CLOSE_WAIT_S = float(os.environ.get("OPENPAVE_CLOSE_WAIT_S", "30") or 30)
CLOSE_REPEAT_S = 1.0


class BodyDispatcher:
    def __init__(self, adapter, lease: BodyLease, *, stop_workers: int = 4) -> None:
        self.adapter = adapter
        self.lease = lease
        self._closed = False
        self._motion = ThreadPoolExecutor(max_workers=1, thread_name_prefix="seam-motion")
        self._stop = ThreadPoolExecutor(max_workers=max(1, stop_workers), thread_name_prefix="seam-stop")
        self._estop = ThreadPoolExecutor(max_workers=2, thread_name_prefix="seam-estop")  # estop never shares

    # --- routing -----------------------------------------------------------------------------
    def _pool(self, name: str) -> ThreadPoolExecutor:
        if name == "estop":
            return self._estop
        return self._stop if name in RELEASING_ACTIONS or name == RENEW_ACTION else self._motion

    def _refuse_closed(self, action: str, request_id: str | None = None) -> dict:
        state = {"status": "rejected", "action": str(action), "updated_at": now_iso(),
                 "error": "body is shutting down"}
        return {**state, "request_id": request_id} if request_id else state

    def _refuse_when_closed(self, name: str, action: str, request_id: str | None = None) -> dict | None:
        """After close() only stops (and renewals) run: a late motion would restart the body we just stopped."""
        if self._closed and name not in RELEASING_ACTIONS and name != RENEW_ACTION:
            return self._refuse_closed(action, request_id)
        return None

    def _arrive(self, name: str):
        """Per-request bookkeeping done on arrival: the epoch to preempt against, and a stop's announcement."""
        epoch = self.lease.stop_epoch()
        captured = None
        if name in RELEASING_ACTIONS:
            captured = self.lease.begin_stop()
            _cancel_motion(self.adapter)  # a motion call already running must not issue its next command
        return epoch, captured

    def _run(self, action: str, params: dict | None, epoch: int, captured, request_id: str | None) -> dict:
        name = _action_name(action)
        try:
            if name in RELEASING_ACTIONS:
                state = guarded_dispatch(self.adapter, self.lease, action, params,
                                         epoch=epoch, stop_captured=captured)
            else:
                state = guarded_dispatch(self.adapter, self.lease, action, params, epoch=epoch)
        except Exception as exc:  # noqa: BLE001  a bug must become a state, not a silently dropped request
            state = {"status": "failed", "action": str(action), "updated_at": now_iso(),
                     "error": f"{type(exc).__name__}: {exc}"}
        if request_id:
            state = {**state, "request_id": request_id}  # the brain matches replies to requests by this id
        return state

    # --- entry points ------------------------------------------------------------------------
    def submit(self, action: str, params: dict | None, on_state: Callable[[dict], None],
               *, request_id: str | None = None) -> None:
        """Fire and forget (callback transports). ``on_state`` receives the reply, on a worker thread."""
        name = _action_name(action)

        def reply(state: dict) -> None:
            try:
                on_state({**state, "request_id": request_id} if request_id else state)
            except Exception as exc:  # noqa: BLE001
                print(f"[seam] reply for {action!r} could not be sent: {type(exc).__name__}: {exc}", flush=True)

        refused = self._refuse_when_closed(name, action)
        if refused is not None:
            reply(refused)
            return
        if name == RENEW_ACTION:  # lease-state only: answer now, on the caller's thread
            reply(self._run(action, params, self.lease.stop_epoch(), None, request_id))
            return
        epoch, captured = self._arrive(name)
        refused = self._refuse_when_closed(name, action)  # close() may have run between the check and the read
        if refused is not None:
            reply(refused)
            return

        def job() -> None:
            reply(self._run(action, params, epoch, captured, request_id))

        try:
            self._pool(name).submit(job)
        except RuntimeError:  # workers already shut down (the body is closing)
            if name in RELEASING_ACTIONS:
                job()  # never drop a stop: run it here
            else:
                reply(self._refuse_closed(action))  # a motion must not run now

    async def call(self, action: str, params: dict | None, *, request_id: str | None = None) -> dict:
        """Await the reply (RPC transports)."""
        name = _action_name(action)
        refused = self._refuse_when_closed(name, action, request_id)
        if refused is not None:
            return refused
        if name == RENEW_ACTION:
            return self._run(action, params, self.lease.stop_epoch(), None, request_id)
        epoch, captured = self._arrive(name)
        refused = self._refuse_when_closed(name, action)
        if refused is not None:
            return refused
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._pool(name), self._run, action, params, epoch, captured, request_id)
        except RuntimeError:  # workers already shut down (the body is closing)
            if name in RELEASING_ACTIONS:
                return await asyncio.to_thread(self._run, action, params, epoch, captured, request_id)
            return self._refuse_closed(action, request_id)

    # --- shutdown ----------------------------------------------------------------------------
    def close(self, wait_s: float | None = None) -> bool:
        """Stop accepting motion, STOP the body now, and keep STOPping until no motion call is running.

        Blocking: call it off the event loop (``asyncio.to_thread``). Returns True when the body is stopped and
        no motion call is still running; False when ``wait_s`` ran out first (the caller must report that: a
        motion call that lands later is still stopped by its own preempt-STOP, but only if the process lives).
        The caller's own final ``safe_stop`` runs after this.
        """
        wait_s = CLOSE_WAIT_S if wait_s is None else wait_s
        self._closed = True
        self.lease.begin_stop()  # a motion that lands from now on preempts itself
        _cancel_motion(self.adapter)
        for pool in (self._motion, self._stop, self._estop):
            pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + max(0.0, wait_s)
        confirmed = False
        first = True
        # estop takes no lock wait: the first STOP must not sit a second behind the hung motion call
        verb = "estop" if "estop" in getattr(self.adapter, "capabilities", ()) else "stop"
        while True:
            # the STOP goes out at once, then again every CLOSE_REPEAT_S while a motion call is still running
            # (it can land a late start after any one STOP)
            try:
                state = guarded_dispatch(self.adapter, self.lease, verb, {} if first else {"repeat": True})
                confirmed = state.get("status") == "completed" or state.get("status") == "unsupported"
            except Exception as exc:  # noqa: BLE001
                print(f"[seam] shutdown STOP raised {type(exc).__name__}: {exc}", flush=True)
                confirmed = False
            first = False
            if not self.lease.motion_in_flight() and confirmed:
                return True
            if time.monotonic() >= deadline:
                return False
            end = min(deadline, time.monotonic() + CLOSE_REPEAT_S)
            while self.lease.motion_in_flight() and time.monotonic() < end:
                time.sleep(0.05)
            if not self.lease.motion_in_flight() and confirmed:
                return True
