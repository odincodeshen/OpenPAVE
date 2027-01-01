"""Robot adapters for the OpenPAVE control daemon."""

from __future__ import annotations

import base64
import json
import os
import shlex
import signal
import subprocess
import threading
import types
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from pave_runtime.intent_schema import now_iso


CommandRunner = Callable[[str], int]
# (cmd, stdin_text) -> (return_code, stdout); used for the batched gait runner (opt A) which
# needs to feed a script over stdin and read its JSON result back.
CaptureRunner = Callable[[str, str], "tuple[int, str]"]


@dataclass(frozen=True)
class AdapterActionResult:
    success: bool
    steps: list[dict[str, object]]
    error: str | None = None
    # optional payload for capabilities that *return data* rather than act (e.g. a sensor's
    # frame metadata). Actuators leave it empty; the control/data-plane split keeps large
    # payloads (an image) out of here — see CameraSensorAdapter.
    detail: dict[str, object] = field(default_factory=dict)

    @classmethod
    def ok(
        cls,
        steps: list[dict[str, object]] | None = None,
        detail: dict[str, object] | None = None,
    ) -> "AdapterActionResult":
        return cls(success=True, steps=steps or [], detail=detail or {})

    @classmethod
    def failed(
        cls,
        error: str,
        steps: list[dict[str, object]] | None = None,
        detail: dict[str, object] | None = None,
    ) -> "AdapterActionResult":
        return cls(success=False, steps=steps or [], error=error, detail=detail or {})


@runtime_checkable
class CapabilityAdapter(Protocol):
    """Capability-declarative robot interface — the canonical contract.

    An adapter declares which actions it supports (``capabilities``) and executes any of them
    (``execute``). The generic dispatch routes an action to the adapter only if the adapter
    declares it, so a new robot class is a new adapter and nothing else changes.
    """

    name: str
    capabilities: frozenset[str]

    def execute(self, action: str, params: dict[str, Any]) -> AdapterActionResult:
        """Run one declared action with its params."""


class RobotAdapter(Protocol):
    """Legacy locomotion interface (stop/trot/home/move).

    Retained for the locomotion adapters and their tests; the capability layer
    (``LocomotionCapabilityMixin``) exposes these verbs as a ``CapabilityAdapter``.
    """

    name: str

    def stop(self) -> AdapterActionResult:
        """Stop robot motion and return to a safe posture when supported."""

    def trot(self) -> AdapterActionResult:
        """Start the adapter's trot or mark-time behavior."""

    def home(self) -> AdapterActionResult:
        """Return the robot to its home posture."""

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        """Run a short velocity-style movement command."""


class LocomotionCapabilityMixin:
    """Capability layer over the locomotion verbs (stop/trot/home/move).

    Exposes the capability-declarative interface (``capabilities`` + ``execute``) on top of a
    class's ``stop()/trot()/home()/move()`` methods, so a locomotion robot is just another
    ``CapabilityAdapter`` — the transport and generic dispatch stay robot-agnostic. ``estop``
    maps to ``stop`` (which, on ``PuppyPiLocalAdapter``, escalates to a hard-stop when the
    graceful stop times out).
    """

    # common safe verbs + locomotion class-specific verbs
    capabilities = frozenset({"stop", "estop", "home", "trot", "move"})

    # --- cancelling motion that is already running -------------------------------------------
    # A stop cannot reach into a command that is already executing, but it CAN keep that call from issuing
    # its NEXT command (a retry over the fallback path, a further step): ``cancel_motion`` bumps a generation,
    # and a motion call that began before it sees itself cancelled at its next command boundary.
    def _cancel_state(self):
        state = self.__dict__.get("_cancel_state_obj")
        if state is None:
            state = self.__dict__.setdefault(
                "_cancel_state_obj", types.SimpleNamespace(lock=threading.Lock(), gen=0, tls=threading.local()))
        return state

    def cancel_motion(self) -> None:
        st = self._cancel_state()
        with st.lock:
            st.gen += 1

    def motion_cancelled(self) -> bool:
        """True when the motion call running on THIS thread began before the latest ``cancel_motion``."""
        st = self._cancel_state()
        started = getattr(st.tls, "gen", None)
        return started is not None and started != st.gen

    def _is_repeat_stop(self) -> bool:
        return bool(getattr(self._cancel_state().tls, "repeat", False))

    def execute(self, action: str, params: dict[str, Any] | None = None) -> AdapterActionResult:
        params = params or {}
        st = self._cancel_state()
        st.tls.gen = None if action in ("stop", "estop") else st.gen  # a stop is never cancelled
        st.tls.repeat = action in ("stop", "estop") and bool(params.get("repeat"))
        if action in ("stop", "estop"):
            return self.stop()
        if action == "home":
            return self.home()
        if action == "trot":
            return self.trot()
        if action == "move":
            return self.move(
                vx=float(params.get("vx", 0.0)),
                yaw=float(params.get("yaw", 0.0)),
                duration_ms=int(params.get("duration_ms", 500)),
            )
        # generic dispatch checks capabilities first, so this is defensive only
        return AdapterActionResult.failed(f"unsupported action: {action}")


@dataclass(frozen=True)
class RosCliConfig:
    ros_domain_id: str
    rmw_implementation: str
    ros_svc_image: str
    ros_pub_image: str

    @classmethod
    def from_env(cls) -> "RosCliConfig":
        return cls(
            ros_domain_id=os.environ.get("ROS_DOMAIN_ID", "0"),
            # PUPPY_RMW_IMPLEMENTATION lets the adapter's ROS 2 CLI use a different RMW than
            # the host process — e.g. when the brain-body seam runs on rmw_zenoh but
            # puppy_control speaks FastDDS. Falls back to RMW_IMPLEMENTATION, then the
            # FastDDS default, so existing single-RMW deployments are unchanged.
            rmw_implementation=os.environ.get(
                "PUPPY_RMW_IMPLEMENTATION",
                os.environ.get("RMW_IMPLEMENTATION", "rmw_fastrtps_cpp"),
            ),
            ros_svc_image=os.environ.get("ROS_SVC_IMAGE", "ros:humble"),
            ros_pub_image=os.environ.get("ROS_PUB_IMAGE", "puppy-ros2-cli:humble"),
        )


TIMEOUT_RC = 124
CANCELLED_RC = 125  # a motion command was not launched because a stop began first  # same code coreutils `timeout` uses; reads as a failed command to every caller


def _cmd_timeout_s() -> float:
    """Hard ceiling for any one shell command: a hung docker/ROS call must not hold the body forever."""
    try:
        value = float(os.environ.get("OPENPAVE_CMD_TIMEOUT_S", "60"))
    except ValueError:
        return 60.0
    return value if 0 < value < float("inf") else 60.0


def _run_bounded(cmd: str, stdin_text: str | None = None, capture: bool = False) -> "tuple[int, str]":
    """Run a shell command with a hard ceiling; on timeout kill its whole process group, not just the shell."""
    limit = _cmd_timeout_s()
    proc = subprocess.Popen(
        cmd, shell=True, start_new_session=True, text=True,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    try:
        out, _ = proc.communicate(stdin_text, timeout=limit)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        print(f"[{now_iso()}] command timed out after {limit:g}s: {cmd[:120]}")
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return TIMEOUT_RC, ""


def default_runner(cmd: str) -> int:
    return _run_bounded(cmd)[0]


def default_capture_runner(cmd: str, stdin_text: str) -> "tuple[int, str]":
    return _run_bounded(cmd, stdin_text, capture=True)


class PuppyPiAdapter(LocomotionCapabilityMixin):
    """PuppyPi robot adapter backed by Dockerized ROS2 CLI calls."""

    name = "puppypi"

    def __init__(self, config: RosCliConfig | None = None, runner: CommandRunner | None = None):
        self.config = config or RosCliConfig.from_env()
        self.runner = runner or default_runner

    def _run(self, cmd: str) -> int:
        if self.motion_cancelled():
            return CANCELLED_RC  # a stop began after this motion started: launch no further command of it
        return self.runner(cmd)

    def _step(self, name: str, rc: int) -> dict[str, object]:
        return {"name": name, "return_code": rc}

    def _result(self, steps: list[dict[str, object]]) -> AdapterActionResult:
        failed_steps = [step for step in steps if step.get("return_code") != 0]
        if failed_steps:
            return AdapterActionResult.failed("one or more adapter steps failed", steps)
        return AdapterActionResult.ok(steps)

    def _ros2_service_call(self, service: str, srv_type: str, payload: str) -> int:
        cmd = (
            f"docker run --rm --net=host "
            f"-e ROS_DOMAIN_ID={self.config.ros_domain_id} "
            f"-e RMW_IMPLEMENTATION={self.config.rmw_implementation} "
            f"{self.config.ros_svc_image} bash -lc "
            f"\"source /opt/ros/humble/setup.bash && "
            f"ros2 service call {service} {srv_type} '{payload}' >/dev/null 2>&1\""
        )
        return self._run(cmd)

    def _ros2_topic_pub_velocity_move(self, vx: float, yaw: float) -> int:
        cmd = (
            f"docker run --rm --net=host "
            f"-e ROS_DOMAIN_ID={self.config.ros_domain_id} "
            f"-e RMW_IMPLEMENTATION={self.config.rmw_implementation} "
            f"{self.config.ros_pub_image} bash -lc "
            f"\"source /opt/ros/humble/setup.bash && source /ws/install/setup.bash && "
            f"ros2 topic pub -1 /puppy_control/velocity_move puppy_control_msgs/msg/Velocity "
            f"'{{x: {vx}, y: 0.0, yaw_rate: {yaw}}}'\""
        )
        return self._run(cmd)

    def trot(self) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=TROT adapter={self.name}")
        steps = [
            self._step(
                "set_running:true",
                self._ros2_service_call(
                    "/puppy_control/set_running",
                    "std_srvs/srv/SetBool",
                    "{data: true}",
                ),
            ),
            self._step(
                "set_mark_time:true",
                self._ros2_service_call(
                    "/puppy_control/set_mark_time",
                    "std_srvs/srv/SetBool",
                    "{data: true}",
                ),
            ),
        ]
        return self._result(steps)

    def stop(self) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=STOP adapter={self.name}")
        steps = [
            self._step(
                "set_mark_time:false",
                self._ros2_service_call(
                    "/puppy_control/set_mark_time",
                    "std_srvs/srv/SetBool",
                    "{data: false}",
                ),
            ),
            self._step(
                "set_running:false",
                self._ros2_service_call(
                    "/puppy_control/set_running",
                    "std_srvs/srv/SetBool",
                    "{data: false}",
                ),
            ),
        ]
        if not self._is_repeat_stop():  # a repeat STOP must not pose the (already stopped) body again
            steps.append(self._step(
                "go_home",
                self._ros2_service_call("/puppy_control/go_home", "std_srvs/srv/Empty", "{}"),
            ))
        time.sleep(0.3)
        return self._result(steps)

    def home(self) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=HOME adapter={self.name}")
        steps = [
            self._step(
                "go_home",
                self._ros2_service_call("/puppy_control/go_home", "std_srvs/srv/Empty", "{}"),
            )
        ]
        return self._result(steps)

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=MOVE adapter={self.name} vx={vx} yaw={yaw} duration_ms={duration_ms}")
        steps = [
            self._step(
                "go_home",
                self._ros2_service_call("/puppy_control/go_home", "std_srvs/srv/Empty", "{}"),
            ),
            self._step(
                "set_mark_time:false",
                self._ros2_service_call(
                    "/puppy_control/set_mark_time",
                    "std_srvs/srv/SetBool",
                    "{data: false}",
                ),
            ),
            self._step(
                "set_running:true",
                self._ros2_service_call(
                    "/puppy_control/set_running",
                    "std_srvs/srv/SetBool",
                    "{data: true}",
                ),
            ),
        ]
        time.sleep(0.3)
        rc = self._ros2_topic_pub_velocity_move(vx=vx, yaw=yaw)
        steps.append(self._step("velocity_move", rc))
        if rc != 0:
            print(f"[{now_iso()}] WARN: velocity_move pub rc={rc}")
        return self._result(steps)


class PuppyPiLocalAdapter(PuppyPiAdapter):
    """PuppyPi adapter for a body node co-located with puppy_control on the robot.

    Same actions as ``PuppyPiAdapter``, but instead of ``docker run`` (a fresh container that
    cannot reach puppy_control's FastDDS shared-memory segment across IPC namespaces), it
    ``docker exec``s into the already-running puppy_control container. The ROS 2 CLI then
    shares that container's IPC namespace (so same-host SHM works) and its workspace (which
    provides ``puppy_control_msgs`` for velocity_move — no separate ``puppy-ros2-cli`` image
    needed).

    Use it when the body runs ON the robot (brain-body-zenoh deployment). The original
    ``PuppyPiAdapter`` (``docker run``, for a remote control host) is unchanged.

    Env config:
    - ``PUPPY_EXEC_CONTAINER`` (default ``puppypi_ros2``): container running puppy_control
    - ``PUPPY_EXEC_USER`` (default ``ubuntu``): user to exec as
    - ``PUPPY_ROS_WS_SETUP`` (default ``/home/ubuntu/ros2_ws/install/setup.bash``): workspace setup
    """

    name = "puppypi_local"

    # service/message types reused across the step lists below
    _SETBOOL = "std_srvs/srv/SetBool"
    _EMPTY = "std_srvs/srv/Empty"

    def __init__(
        self,
        config: RosCliConfig | None = None,
        runner: CommandRunner | None = None,
        capture_runner: CaptureRunner | None = None,
    ):
        super().__init__(config=config, runner=runner)
        # captures stdout (the gait runner's JSON result); default shells out, injectable in tests
        self.capture_runner = capture_runner or default_capture_runner
        self.exec_container = os.environ.get("PUPPY_EXEC_CONTAINER", "puppypi_ros2")
        self.exec_user = os.environ.get("PUPPY_EXEC_USER", "ubuntu")
        self.ros_ws_setup = os.environ.get(
            "PUPPY_ROS_WS_SETUP", "/home/ubuntu/ros2_ws/install/setup.bash"
        )
        # pause between set_running and set_mark_time so the robot starts running before it
        # marks time (marking time immediately — e.g. right after go_home/rest — can leave it
        # not visibly stepping). Set 0 to disable.
        self.trot_settle_sec = float(os.environ.get("PUPPY_TROT_SETTLE_SEC", "0.5"))
        # cap each service call so a hung call fails fast instead of blocking the body's
        # (synchronous) on_intent forever. Note: a timed-out STOP does NOT stop the robot —
        # see the STOP-while-moving safety note in experiments/zenoh-mve/puppypi_test.md.
        self.call_timeout_sec = float(os.environ.get("PUPPY_CALL_TIMEOUT_SEC", "10"))
        # shorter timeout for the motion-stopping STOP calls so escalation to the hard-stop is
        # fast when the gait loop is starving the service callback.
        self.stop_timeout_sec = float(os.environ.get("PUPPY_STOP_TIMEOUT_SEC", "3"))
        self._runner_path = Path(__file__).resolve().parent / "puppy_gait_runner.py"

    # ---- batched gait runner (opt A) --------------------------------------------------------
    # One action = one ``docker exec`` running the rclpy gait runner ONCE (one node, service
    # clients reused across the steps), instead of one exec + one ros2 CLI per call. That pays
    # ``source`` + node startup + service discovery once per action rather than per call.
    def _run_gait(
        self, steps: list[dict], node_timeout: float | None = None
    ) -> "tuple[int, list[dict]]":
        if node_timeout is None and self.motion_cancelled():
            # a stop began after this motion started: do not launch (or re-launch) its commands
            return CANCELLED_RC, [{"name": "cancelled_by_stop", "return_code": CANCELLED_RC}]
        payload = base64.b64encode(json.dumps({"steps": steps}).encode()).decode()
        # each step carries its own service timeout; the outer `timeout` is a backstop for a
        # wedged runner, so give it slack over the longest step.
        backstop = (node_timeout or self.call_timeout_sec) + 2
        inner = (
            f"source /opt/ros/humble/setup.bash && source {self.ros_ws_setup} && "
            f"timeout {backstop} python3 - {payload}"
        )
        cmd = (
            f"docker exec -i -u {self.exec_user} "
            f"-e ROS_DOMAIN_ID={self.config.ros_domain_id} "
            f"-e RMW_IMPLEMENTATION={self.config.rmw_implementation} "
            f"{self.exec_container} bash -lc {shlex.quote(inner)}"
        )
        rc, out = self.capture_runner(cmd, self._runner_path.read_text())
        parsed: list[dict] = []
        for line in reversed((out or "").strip().splitlines()):
            try:
                parsed = json.loads(line).get("steps", [])
                break
            except (json.JSONDecodeError, AttributeError):
                continue
        steps_out = [
            {"name": r.get("name", "step"), "return_code": r.get("rc", 1)} for r in parsed
        ]
        if not steps_out:  # no parseable result -> synthesize a failure carrying the exec rc
            steps_out = [{"name": "gait_runner", "return_code": rc or 1}]
        return rc, steps_out

    def _svc(self, service: str, srv_type: str, data: dict, timeout: float) -> dict:
        return {"op": "service", "service": service, "type": srv_type,
                "data": data, "timeout": timeout}

    def trot(self) -> AdapterActionResult:
        # set_running, then settle, then set_mark_time — all in one exec.
        print(f"[{now_iso()}] ACTION=TROT adapter={self.name}")
        _, steps = self._run_gait([
            self._svc("/puppy_control/set_running", self._SETBOOL, {"data": True}, self.call_timeout_sec),
            {"op": "sleep", "sec": self.trot_settle_sec},
            self._svc("/puppy_control/set_mark_time", self._SETBOOL, {"data": True}, self.call_timeout_sec),
        ])
        return self._result(steps)

    def home(self) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=HOME adapter={self.name}")
        _, steps = self._run_gait([
            self._svc("/puppy_control/go_home", self._EMPTY, {}, self.call_timeout_sec),
        ])
        return self._result(steps)

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=MOVE adapter={self.name} vx={vx} yaw={yaw} duration_ms={duration_ms}")
        _, steps = self._run_gait([
            self._svc("/puppy_control/go_home", self._EMPTY, {}, self.call_timeout_sec),
            self._svc("/puppy_control/set_mark_time", self._SETBOOL, {"data": False}, self.call_timeout_sec),
            self._svc("/puppy_control/set_running", self._SETBOOL, {"data": True}, self.call_timeout_sec),
            {"op": "sleep", "sec": 0.3},
            {"op": "velocity", "x": vx, "y": 0.0, "yaw_rate": yaw},
        ])
        return self._result(steps)

    def _hard_stop(self) -> int:
        # Guaranteed stop: kill the gait loop directly. Needed because puppy_control's service
        # callbacks are starved while it is running, so set_mark_time:false / set_running:false
        # can hang exactly when the robot is moving. Recovery: relaunch puppy_control afterwards.
        cmd = (
            f"docker exec {self.exec_container} bash -lc "
            f"\"pkill -9 -f 'puppy_control/lib/puppy_control/puppy_control'\""
        )
        rc = self._run(cmd)
        if rc == 1:
            # pkill finds nothing to kill: either the gait is already dead (an earlier hard-stop worked, so
            # this repeat has nothing to do) or the name did not match. Only a process check tells them apart.
            # `[p]uppy...` keeps pgrep from matching its own command line.
            check = (
                f"docker exec {self.exec_container} bash -lc "
                f"\"pgrep -f '[p]uppy_control/lib/puppy_control/puppy_control'\""
            )
            if self._run(check) == 1:  # pgrep: no such process -> the gait is not running
                return 0
        return rc

    def stop(self) -> AdapterActionResult:
        print(f"[{now_iso()}] ACTION=STOP adapter={self.name}")
        # motion-stop first (both calls in one exec). If it doesn't succeed the robot is likely
        # still moving (the gait loop starved the service callback) -> escalate to the guaranteed
        # hard-stop, and skip the graceful go_home.
        _, motion = self._run_gait(
            [
                self._svc("/puppy_control/set_mark_time", self._SETBOOL, {"data": False}, self.stop_timeout_sec),
                self._svc("/puppy_control/set_running", self._SETBOOL, {"data": False}, self.stop_timeout_sec),
            ],
            node_timeout=self.stop_timeout_sec,
        )
        if any(step["return_code"] != 0 for step in motion):
            print(f"[{now_iso()}] WARN: STOP motion-stop calls failed -> hard-stop (kill gait)")
            hard = self._step("hard_stop:kill_gait", self._hard_stop())
            steps = motion + [hard]
            if hard["return_code"] == 0:
                return AdapterActionResult.ok(steps)  # robot stopped despite the failed STOP
            return AdapterActionResult.failed("hard-stop failed", steps)

        if self._is_repeat_stop():
            return self._result(motion)  # the body is already stopped: a repeat must not pose it again
        _, home = self._run_gait(
            [self._svc("/puppy_control/go_home", self._EMPTY, {}, self.call_timeout_sec)]
        )
        return self._result(motion + home)


class PuppyPiBridgeAdapter(PuppyPiLocalAdapter):
    """B2: PuppyPi over the persistent bridge, with automatic fallback to A (docker exec).

    Overrides only ``_run_gait``: try the bridge (socket + already-connected call()); on any bridge
    error, fall back to ``PuppyPiLocalAdapter``'s docker-exec runner (A) and enter a cooldown so we
    stop paying the bridge timeout for a while. ``stop/trot/home/move`` and the hard-stop
    escalation in ``stop()`` are inherited **unchanged** — so bridge and fallback go through the
    same actions, and hard-stop stays independent of the bridge.

    Experimental (``ROBOT_ADAPTER=puppypi_bridge``), **not a default**; the validated path is
    ``puppypi_local``. Env:
    - ``PUPPY_BRIDGE_SOCKET`` (unix path) OR ``PUPPY_BRIDGE_HOST`` / ``PUPPY_BRIDGE_PORT`` (tcp,
      default 127.0.0.1:8787) — picked per the socket-namespace decision.
    - ``PUPPY_BRIDGE_RETRY_SEC`` (cooldown after a failure, default 10)
    - ``PUPPY_BRIDGE_CALL_TIMEOUT_SEC`` (default 5) / ``PUPPY_BRIDGE_STOP_TIMEOUT_SEC`` (short,
      default 1 — STOP must not wait long on the bridge before falling back)
    - ``PUPPY_BRIDGE_PING_TIMEOUT_SEC`` (default 2)
    """

    name = "puppypi_bridge"

    def __init__(self, config=None, runner=None, capture_runner=None, bridge_client=None):
        super().__init__(config=config, runner=runner, capture_runner=capture_runner)
        self._client_obj = bridge_client  # injectable for tests
        self.retry_sec = float(os.environ.get("PUPPY_BRIDGE_RETRY_SEC", "10"))
        self.bridge_call_timeout = float(os.environ.get("PUPPY_BRIDGE_CALL_TIMEOUT_SEC", "5"))
        self.bridge_stop_timeout = float(os.environ.get("PUPPY_BRIDGE_STOP_TIMEOUT_SEC", "1"))
        self.bridge_ping_timeout = float(os.environ.get("PUPPY_BRIDGE_PING_TIMEOUT_SEC", "2"))
        self._bridge_ready: bool | None = None  # None=unprobed, True=usable, False=down/cooldown
        self._cooldown_until = 0.0
        self._last_reason = "bridge_unavailable"
        self._path_log: list[dict] = []

    def _client(self):
        if self._client_obj is None:
            from control_daemon.bridge_client import BridgeClient
            self._client_obj = BridgeClient(self._bridge_endpoint())
        return self._client_obj

    def _bridge_endpoint(self) -> tuple:
        sock = os.environ.get("PUPPY_BRIDGE_SOCKET")
        if sock:
            return ("unix", sock)
        return ("tcp", os.environ.get("PUPPY_BRIDGE_HOST", "127.0.0.1"),
                int(os.environ.get("PUPPY_BRIDGE_PORT", "8787")))

    # ---- readiness gate + cooldown (design §3.3) ----
    def _bridge_usable(self) -> bool:
        if time.monotonic() < self._cooldown_until:
            return False
        if self._bridge_ready:
            return True
        # probe (first use / after cooldown): usable only if ready AND services_ready (review #4)
        try:
            ready, detail = self._client().ping(timeout=self.bridge_ping_timeout)
        except (ConnectionError, OSError):
            self._bridge_down("bridge_unavailable")
            return False
        if ready and detail.get("services_ready"):
            self._bridge_ready = True
            return True
        self._bridge_down("bridge_not_ready")
        return False

    def _bridge_down(self, reason: str) -> None:
        self._bridge_ready = False
        self._cooldown_until = time.monotonic() + self.retry_sec
        self._last_reason = reason
        print(f"[{now_iso()}] bridge unavailable ({reason}) -> fallback A, cooldown {self.retry_sec}s")

    # ---- the one override: try bridge, else fall back to A ----
    def _run_gait(self, steps, node_timeout=None):
        is_stop = node_timeout is not None  # stop() passes its short stop_timeout_sec
        if not is_stop and self.motion_cancelled():
            return CANCELLED_RC, [{"name": "cancelled_by_stop", "return_code": CANCELLED_RC}]
        if self._bridge_usable():
            timeout = self.bridge_stop_timeout if is_stop else self.bridge_call_timeout
            t0 = time.perf_counter()
            try:
                from control_daemon.bridge_client import BridgeError
                ok, out = self._client().run_steps(steps, timeout=timeout)
                steps_out = [{"name": r.get("name", "step"), "return_code": r.get("rc", 1)} for r in out]
                self._path_log.append({"path": "bridge", "latency_ms": (time.perf_counter() - t0) * 1000})
                return (0 if ok else 1), steps_out
            except BridgeError as exc:
                self._bridge_down(exc.code or "bridge_error")
            except (ConnectionError, OSError):
                self._bridge_down("bridge_error")
        t0 = time.perf_counter()
        rc, out = super()._run_gait(steps, node_timeout)  # A path (docker exec runner)
        self._path_log.append({"path": "fallback_a", "latency_ms": (time.perf_counter() - t0) * 1000,
                               "reason": self._last_reason})
        return rc, out

    # ---- record which path each action used (review #3) ----
    def execute(self, action: str, params: "dict | None" = None) -> AdapterActionResult:
        self._path_log = []
        result = super().execute(action, params)
        if self._path_log:
            used_fallback = any(p["path"] == "fallback_a" for p in self._path_log)
            result.detail["path"] = "fallback_a" if used_fallback else "bridge"
            result.detail["latency_ms"] = round(sum(p["latency_ms"] for p in self._path_log), 1)
            if used_fallback:
                reasons = [p.get("reason") for p in self._path_log if p["path"] == "fallback_a"]
                result.detail["fallback_reason"] = next((r for r in reasons if r), "bridge_unavailable")
        return result


class MockAdapter(LocomotionCapabilityMixin):
    """Dry-run adapter for local development without robot hardware."""

    name = "mock"

    def stop(self) -> AdapterActionResult:
        print(f"[{now_iso()}] MOCK ACTION=STOP")
        return AdapterActionResult.ok([{"name": "mock_stop", "return_code": 0}])

    def trot(self) -> AdapterActionResult:
        print(f"[{now_iso()}] MOCK ACTION=TROT")
        return AdapterActionResult.ok([{"name": "mock_trot", "return_code": 0}])

    def home(self) -> AdapterActionResult:
        print(f"[{now_iso()}] MOCK ACTION=HOME")
        return AdapterActionResult.ok([{"name": "mock_home", "return_code": 0}])

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        print(f"[{now_iso()}] MOCK ACTION=MOVE vx={vx} yaw={yaw} duration_ms={duration_ms}")
        return AdapterActionResult.ok([{"name": "mock_move", "return_code": 0}])


class MockArmAdapter:
    """Manipulation-class mock adapter (graduated from experiments/capability-mve).

    Proves the capability model spans a *different robot class* (an arm) over the same seam and
    dispatch with only a new adapter + capability set. It declares manipulation capabilities
    (not locomotion) and logs each action; no hardware. Swap for a real arm adapter later — the
    transport and dispatch do not change.
    """

    name = "mock_arm"
    # manipulation capabilities + the common safe verbs (stop/estop/home)
    capabilities = frozenset({"estop", "stop", "home", "grasp", "release", "move_joint"})
    # per-capability required params (the adapter's own contract; absent = no params required)
    _required: dict[str, tuple[str, ...]] = {"move_joint": ("joint", "position")}

    def execute(self, action: str, params: dict[str, Any] | None = None) -> AdapterActionResult:
        params = params or {}
        missing = [k for k in self._required.get(action, ()) if k not in params]
        if missing:
            return AdapterActionResult.failed(
                f"'{action}' requires params {missing}", detail={"action": action}
            )
        print(f"[{now_iso()}] [mock_arm] {action} params={params}")
        return AdapterActionResult.ok(detail={"action": action, "params": params})


class _DryRunLed:
    """LED stand-in that records state instead of driving GPIO (no hardware / gpiozero missing)."""

    def __init__(self) -> None:
        self.state = "off"
        self.brightness = 0.0
        self.animation: tuple | None = None

    def on(self) -> None:
        self.state, self.brightness, self.animation = "on", 1.0, None

    def off(self) -> None:
        self.state, self.brightness, self.animation = "off", 0.0, None

    def pulse(self, fade_in_time: float = 1.0, fade_out_time: float = 1.0,
              n: int | None = None, background: bool = True) -> None:
        self.state, self.animation = "pulse", ("pulse", fade_in_time)

    def blink(self, on_time: float = 1.0, off_time: float = 1.0,
              n: int | None = None, background: bool = True) -> None:
        self.state, self.animation = "blink", ("blink", on_time)

    @property
    def value(self) -> float:
        return self.brightness

    @value.setter
    def value(self, v: float) -> None:
        self.brightness = float(v)
        self.state = "dim" if 0.0 < v < 1.0 else ("on" if v >= 1.0 else "off")
        self.animation = None

    def close(self) -> None:
        self.off()


class LedAdapter(LocomotionCapabilityMixin):
    """A single PWM LED as a general, ROS-free status body.

    The commanded capability shows as light: ``stop``/``estop`` = solid on, ``home`` = dim,
    ``trot`` = continuous pulse, ``move`` = pulse whose rate rises with ``|vx|``. gpiozero drives
    the animation in its own background thread, so each call returns immediately. With no hardware
    (``LED_DRYRUN=1``, or gpiozero not installed) it runs dry — importable and testable anywhere.

    Env: ``LED_PIN`` (BCM, default 17), ``LED_BLINK_HZ`` (default 2), ``LED_DRYRUN``.
    """

    name = "led"

    def __init__(self, led: Any = None, *, dry_run: bool | None = None,
                 pin: int | None = None, blink_hz: float | None = None) -> None:
        self.blink_hz = float(
            blink_hz if blink_hz is not None else os.environ.get("LED_BLINK_HZ", "2")
        )
        if led is not None:
            self.led, self.dry_run = led, False
        else:
            want_dry = (
                dry_run
                if dry_run is not None
                else os.environ.get("LED_DRYRUN", "").strip().lower() in ("1", "true", "yes")
            )
            self.led, self.dry_run = self._make_led(pin, want_dry)

    @staticmethod
    def _make_led(pin: int | None, want_dry: bool) -> "tuple[Any, bool]":
        if not want_dry:
            try:
                from gpiozero import PWMLED  # lazy: no GPIO dep unless a real LED is used

                p = int(pin if pin is not None else os.environ.get("LED_PIN", "17"))
                return PWMLED(p), False
            except Exception as exc:  # ImportError, or no GPIO on this host
                print(f"[{now_iso()}] [led] gpiozero unavailable ({exc}); running dry")
        return _DryRunLed(), True

    def _ok(self, step: str, detail: dict[str, object]) -> AdapterActionResult:
        return AdapterActionResult.ok([{"name": step, "return_code": 0}], detail=detail)

    def _pulse(self, hz: float) -> None:
        half = max(0.05, 0.5 / max(hz, 0.1))
        self.led.pulse(fade_in_time=half, fade_out_time=half, n=None, background=True)

    def home(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [led] HOME (dim)")
        self.led.value = 0.15
        return self._ok("led_home", {"led": "dim"})

    def stop(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [led] STOP (solid on)")
        self.led.on()
        return self._ok("led_stop", {"led": "on"})

    def trot(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [led] TROT (pulse {self.blink_hz} Hz)")
        self._pulse(self.blink_hz)
        return self._ok("led_trot", {"led": "pulse", "hz": self.blink_hz})

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        hz = self.blink_hz * (0.5 + min(1.0, abs(vx)))
        print(f"[{now_iso()}] [led] MOVE (pulse {hz:.2f} Hz) vx={vx} yaw={yaw}")
        self._pulse(hz)
        return self._ok("led_move", {"led": "pulse", "hz": hz, "yaw": yaw})


class _DryRunServo:
    """Servo stand-in that records angle instead of driving GPIO (no hardware / gpiozero missing)."""

    def __init__(self) -> None:
        self.angles: list[float] = []
        self.detached = False

    @property
    def angle(self) -> float | None:
        return self.angles[-1] if self.angles else None

    @angle.setter
    def angle(self, v: float) -> None:
        self.detached = False
        self.angles.append(float(v))

    def detach(self) -> None:
        self.detached = True

    def close(self) -> None:
        self.detach()


class GpioServoAdapter(LocomotionCapabilityMixin):
    """A hobby servo as a general, ROS-free actuator body.

    ``home``/``stop`` center the horn (``stop`` also detaches to relax), ``trot`` sweeps it back and
    forth continuously in a background thread (mirroring PuppyPi's "running" state — dispatched once,
    held until ``stop``), and ``move`` steers to an angle from ``params.yaw``. Just another
    ``CapabilityAdapter`` behind ``{action, params}`` — same seam, same dispatch, no ROS 2. gpiozero
    is lazy-imported and falls back to dry-run (``SERVO_DRYRUN=1``, or gpiozero missing / no GPIO),
    so this stays importable and testable anywhere.

    Env: ``SERVO_PIN`` (BCM, default 18), ``SERVO_HOME_DEG`` (0), ``SERVO_SWEEP_DEG`` (40),
    ``SERVO_SWEEP_HZ`` (2), ``SERVO_DRYRUN``.
    """

    name = "gpio_servo"

    def __init__(self, servo: Any = None, *, dry_run: bool | None = None, pin: int | None = None,
                 home_deg: float | None = None, sweep_deg: float | None = None,
                 sweep_hz: float | None = None) -> None:
        self.home_deg = float(home_deg if home_deg is not None else os.environ.get("SERVO_HOME_DEG", "0"))
        self.sweep_deg = float(sweep_deg if sweep_deg is not None else os.environ.get("SERVO_SWEEP_DEG", "40"))
        self.sweep_hz = float(sweep_hz if sweep_hz is not None else os.environ.get("SERVO_SWEEP_HZ", "2"))
        if servo is not None:
            self.servo, self.dry_run = servo, False
        else:
            want_dry = (
                dry_run
                if dry_run is not None
                else os.environ.get("SERVO_DRYRUN", "").strip().lower() in ("1", "true", "yes")
            )
            self.servo, self.dry_run = self._make_servo(pin, want_dry)
        self._running = False
        self._thread: threading.Thread | None = None

    @staticmethod
    def _make_servo(pin: int | None, want_dry: bool) -> "tuple[Any, bool]":
        if not want_dry:
            try:
                from gpiozero import AngularServo  # lazy: no GPIO dep unless a real servo is used

                p = int(pin if pin is not None else os.environ.get("SERVO_PIN", "18"))
                return AngularServo(p, min_angle=-90, max_angle=90), False
            except Exception as exc:  # ImportError, or no GPIO on this host
                print(f"[{now_iso()}] [gpio_servo] gpiozero unavailable ({exc}); running dry")
        return _DryRunServo(), True

    def _ok(self, step: str, detail: dict[str, object]) -> AdapterActionResult:
        return AdapterActionResult.ok([{"name": step, "return_code": 0}], detail=detail)

    @staticmethod
    def _clamp(deg: float) -> float:
        return max(-90.0, min(90.0, deg))

    def _goto(self, deg: float) -> None:
        self.servo.angle = self._clamp(deg)

    def _start_sweep(self) -> None:
        if self._running:
            return
        self._running = True
        hi = self._clamp(self.home_deg + self.sweep_deg)
        lo = self._clamp(self.home_deg - self.sweep_deg)
        half = max(0.05, 0.5 / max(self.sweep_hz, 0.1))

        def worker() -> None:
            toggle = True
            while self._running:
                self._goto(hi if toggle else lo)
                toggle = not toggle
                time.sleep(half)

        self._thread = threading.Thread(target=worker, name="gpio_servo_sweep", daemon=True)
        self._thread.start()

    def _stop_sweep(self) -> None:
        self._running = False
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1.0)

    def home(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [gpio_servo] HOME ({self.home_deg}°)")
        self._stop_sweep()
        self._goto(self.home_deg)
        return self._ok("servo_home", {"angle": self.home_deg})

    def stop(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [gpio_servo] STOP (center + relax)")
        self._stop_sweep()
        self._goto(self.home_deg)
        try:
            self.servo.detach()
        except Exception:
            pass
        return self._ok("servo_stop", {"angle": self.home_deg, "detached": True})

    def trot(self) -> AdapterActionResult:
        print(f"[{now_iso()}] [gpio_servo] TROT (sweep ±{self.sweep_deg}° @ {self.sweep_hz} Hz)")
        self._start_sweep()
        return self._ok("servo_trot", {"sweep_deg": self.sweep_deg, "hz": self.sweep_hz})

    def move(self, vx: float, yaw: float, duration_ms: int) -> AdapterActionResult:
        self._stop_sweep()
        deg = self._clamp(self.home_deg + 90.0 * max(-1.0, min(1.0, yaw)))
        print(f"[{now_iso()}] [gpio_servo] MOVE (angle {deg:.1f}°) vx={vx} yaw={yaw}")
        self._goto(deg)
        return self._ok("servo_move", {"angle": deg, "yaw": yaw})


def create_robot_adapter(name: str | None = None) -> CapabilityAdapter:
    adapter_name = (name or os.environ.get("ROBOT_ADAPTER", "puppypi")).strip().lower()

    if adapter_name in {"mock", "dry-run", "dry_run"}:
        return MockAdapter()
    if adapter_name == "puppypi":
        return PuppyPiAdapter()
    if adapter_name in {"puppypi_local", "puppypi-local"}:
        return PuppyPiLocalAdapter()
    if adapter_name in {"puppypi_bridge", "puppypi-bridge"}:
        return PuppyPiBridgeAdapter()  # experimental (B2): bridge with fallback to puppypi_local
    if adapter_name in {"mock_arm", "mock-arm"}:
        return MockArmAdapter()
    if adapter_name == "led":
        return LedAdapter()
    if adapter_name in {"gpio_servo", "gpio-servo", "servo"}:
        return GpioServoAdapter()
    # camera adapters are lazy-imported: control_daemon.camera_adapter pulls in OpenCV only when
    # a frame is actually grabbed, and this keeps adapters.py free of that dependency at import.
    if adapter_name in {"camera_mock", "camera-mock", "camera"}:
        from control_daemon.camera_adapter import CameraSensorAdapter, MockCameraSource

        return CameraSensorAdapter(MockCameraSource(), name="camera_mock")
    if adapter_name in {"camera_usb", "camera-usb"}:
        from control_daemon.camera_adapter import CameraSensorAdapter, UsbCameraSource

        device = os.environ.get("CAMERA_DEVICE", "/dev/video0")
        return CameraSensorAdapter(UsbCameraSource(device), name="camera_usb")

    raise ValueError(f"unsupported ROBOT_ADAPTER: {adapter_name}")
