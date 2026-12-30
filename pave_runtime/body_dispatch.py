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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pave_runtime.capability_schema import now_iso
from pave_runtime.lease import (
    RELEASING_ACTIONS,
    RENEW_ACTION,
    BodyLease,
    _action_name,
    guarded_dispatch,
)

# How long close() waits for a motion call that is still running before the caller's final STOP.
CLOSE_WAIT_S = 5.0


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

    def _refuse_when_closed(self, name: str, action: str) -> dict | None:
        """After close() only stops (and renewals) run: a late motion would restart the body we just stopped."""
        if self._closed and name not in RELEASING_ACTIONS and name != RENEW_ACTION:
            return {"status": "rejected", "action": str(action), "updated_at": now_iso(),
                    "error": "body is shutting down"}
        return None

    def _arrive(self, name: str):
        """Per-request bookkeeping done on arrival: the epoch to preempt against, and a stop's announcement."""
        epoch = self.lease.stop_epoch()
        captured = self.lease.begin_stop() if name in RELEASING_ACTIONS else None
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

        def job() -> None:
            reply(self._run(action, params, epoch, captured, request_id))

        try:
            self._pool(name).submit(job)
        except RuntimeError:  # workers already shut down (the body is closing): run it here, never drop a stop
            job()

    async def call(self, action: str, params: dict | None, *, request_id: str | None = None) -> dict:
        """Await the reply (RPC transports)."""
        name = _action_name(action)
        refused = self._refuse_when_closed(name, action)
        if refused is not None:
            return refused
        if name == RENEW_ACTION:
            return self._run(action, params, self.lease.stop_epoch(), None, request_id)
        epoch, captured = self._arrive(name)
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._pool(name), self._run, action, params, epoch, captured, request_id)
        except RuntimeError:  # workers already shut down (the body is closing): run it, never drop a stop
            return await asyncio.to_thread(self._run, action, params, epoch, captured, request_id)

    # --- shutdown ----------------------------------------------------------------------------
    def close(self, wait_s: float = CLOSE_WAIT_S) -> None:
        """Stop accepting motion, preempt any in flight, and give a running motion call a bounded time to return.

        The caller's final ``safe_stop`` runs after this. A motion call that is still running when it does is
        preempted (it sends its own STOP when it returns) and the guard keeps re-sending STOP meanwhile.
        """
        self._closed = True
        self.lease.begin_stop()  # a motion that lands from now on preempts itself
        for pool in (self._motion, self._stop, self._estop):
            pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + max(0.0, wait_s)
        while self.lease.motion_in_flight() and time.monotonic() < deadline:
            time.sleep(0.05)
