"""Run body actions so that a stop never waits behind a motion.

A transport callback (raw_zenoh) or RPC handler (device_connect) must not run ``guarded_dispatch`` inline: a
hung motion call would hold the callback thread, and the stop that arrives next would sit in the same queue.
This runs stop-class verbs and renewals on their own workers at once, and everything else on one ordered
worker. The stop epoch is read when the request ARRIVES (not when a worker gets to it), so a motion that was
queued before a stop is preempted by it.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pave_runtime.capability_schema import now_iso
from pave_runtime.lease import BodyLease, guarded_dispatch, is_priority_action


class BodyDispatcher:
    def __init__(self, adapter, lease: BodyLease, *, priority_workers: int = 4) -> None:
        self.adapter = adapter
        self.lease = lease
        self._motion = ThreadPoolExecutor(max_workers=1, thread_name_prefix="seam-motion")
        self._priority = ThreadPoolExecutor(max_workers=max(1, priority_workers), thread_name_prefix="seam-stop")

    def _pool(self, action: str) -> ThreadPoolExecutor:
        return self._priority if is_priority_action(action) else self._motion

    def _run(self, action: str, params: dict | None, epoch: int) -> dict:
        try:
            return guarded_dispatch(self.adapter, self.lease, action, params, epoch=epoch)
        except Exception as exc:  # noqa: BLE001  a bug must become a state, not a silently dropped request
            return {"status": "failed", "action": str(action), "updated_at": now_iso(),
                    "error": f"{type(exc).__name__}: {exc}"}

    def submit(self, action: str, params: dict | None, on_state: Callable[[dict], None]) -> None:
        """Fire and forget (callback transports). ``on_state`` receives the reply, on a worker thread."""
        epoch = self.lease.stop_epoch()

        def job() -> None:
            state = self._run(action, params, epoch)
            try:
                on_state(state)
            except Exception as exc:  # noqa: BLE001
                print(f"[seam] reply for {action!r} could not be sent: {type(exc).__name__}: {exc}", flush=True)

        try:
            self._pool(action).submit(job)
        except RuntimeError:  # workers already shut down (the body is closing): run it here, never drop a stop
            job()

    async def call(self, action: str, params: dict | None) -> dict:
        """Await the reply (RPC transports)."""
        epoch = self.lease.stop_epoch()
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._pool(action), self._run, action, params, epoch)
        except RuntimeError:  # workers already shut down (the body is closing): run it, never drop a stop
            return await asyncio.to_thread(self._run, action, params, epoch)

    def close(self) -> None:
        self._motion.shutdown(wait=False, cancel_futures=True)
        self._priority.shutdown(wait=False, cancel_futures=True)
