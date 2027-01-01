"""raw-zenoh seam backend — graduates ②a (experiments/neutral-seam).

Body serves over **raw zenoh** (zenoh-python, not rmw_zenoh) exchanging capability JSON; brain
sends one action and waits for the state reply. The body-endpoint logic is `pave_runtime.seam.dispatch`
(single source) — this backend only moves bytes. Cross-host: `ZENOH_LISTEN` (body) / `ZENOH_CONNECT`
(brain); single host uses zenoh peer multicast.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import zenoh  # lazy: only imported when the raw_zenoh backend is selected

from pave_runtime.body_dispatch import BodyDispatcher
from pave_runtime.lease import BodyLease, check_watcher
from pave_runtime.shutdown import StopUnconfirmed, hold_signals

ACTION_KEY = "openpave/action"        # down: {action, params}
STATE_KEY = "openpave/action_state"   # up: state dict


def _payload_bytes(sample) -> bytes:
    try:
        return sample.payload.to_bytes()
    except AttributeError:
        return bytes(sample.payload)


def _config() -> "zenoh.Config":
    conf = zenoh.Config()
    for key, env in (("connect/endpoints", "ZENOH_CONNECT"), ("listen/endpoints", "ZENOH_LISTEN")):
        val = os.environ.get(env)
        if val:
            conf.insert_json5(key, json.dumps([val]))
    return conf


class ZenohSeam:
    name = "raw_zenoh"

    async def serve(self, adapter) -> None:
        session = zenoh.open(_config())
        pub = session.declare_publisher(STATE_KEY)
        lease = BodyLease()  # dead-man switch: a leased motion the brain stops renewing is STOPped here
        dispatcher = BodyDispatcher(adapter, lease)

        def on_action(sample) -> None:
            try:
                p = json.loads(_payload_bytes(sample))
            except (ValueError, UnicodeDecodeError):  # bad JSON or bad UTF-8: not ours to act on
                return
            if not isinstance(p, dict):
                return
            # zenoh runs one subscriber's callbacks one at a time: never run the action inline, or a hung motion
            # holds this thread and the stop that arrives next waits behind it
            dispatcher.submit(
                p.get("action", ""), p.get("params"),
                lambda state: pub.put(json.dumps(state, ensure_ascii=False).encode("utf-8")),
                request_id=p.get("request_id") if isinstance(p.get("request_id"), str) else None,
            )

        session.declare_subscriber(ACTION_KEY, on_action)
        watcher = asyncio.ensure_future(
            lease.watch(adapter, emit=lambda e: print("[seam:lease]", json.dumps(e, ensure_ascii=False), flush=True))
        )
        print(f"[seam:raw_zenoh] body up · adapter={adapter.name} · caps={sorted(adapter.capabilities)}"
              f" · motion lease {lease.ttl_s:g}s")
        try:
            while True:
                await asyncio.sleep(1)
                check_watcher(watcher)  # no dead-man switch -> stop serving (the caller then STOPs the body)
        finally:
            # off the event loop, watcher still running: STOP now, repeat until no motion call is running
            try:
                stopped = await asyncio.to_thread(dispatcher.close)
            finally:
                watcher.cancel()
                session.close()
            if not stopped:
                hold_signals()  # stay alive (signals ignored) until the late motion call is stopped
                raise StopUnconfirmed({"status": "failed",
                                       "error": "a motion call was still running when the body shut down"})

    async def send(self, action: str, params: dict | None = None,
                   *, target: str | None = None, timeout: float = 5.0) -> dict:
        session = zenoh.open(_config())
        try:
            request_id = uuid.uuid4().hex
            replies: list[dict] = []

            def on_state(sample) -> None:
                try:
                    state = json.loads(_payload_bytes(sample))
                except (ValueError, UnicodeDecodeError):
                    return
                # the state key is shared: only OUR request's reply counts. Another client's `completed` must
                # never confirm our stop.
                if isinstance(state, dict) and state.get("request_id") == request_id:
                    replies.append(state)

            session.declare_subscriber(STATE_KEY, on_state)
            pub = session.declare_publisher(ACTION_KEY)
            await asyncio.sleep(0.5)  # let discovery + subscription match
            pub.put(json.dumps({"action": action, "params": params or {}, "request_id": request_id}).encode("utf-8"))
            deadline = time.time() + timeout
            while time.time() < deadline and not replies:
                await asyncio.sleep(0.05)
        finally:
            session.close()  # also when cancelled mid-send (a shutdown signal), not only on the happy path
        return replies[-1] if replies else {"status": "no_reply", "error": "timeout", "action": action}
