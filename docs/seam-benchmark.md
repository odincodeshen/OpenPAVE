# Communication seam benchmark

Run from the repository root in a Python environment with `requirements-seam.txt`
installed on each host. Use the same current OpenPAVE source on brain and body:
the updated raw Zenoh client requires the body to echo request correlation IDs.
Replies from older bodies without that support are ignored. No hardware validation
is implied by the automated tests.

On the Raspberry Pi 5 (body), explicitly select the software-only adapter:

```sh
python3 -m pip install -r requirements-seam.txt
SEAM_TRANSPORT=raw_zenoh ROBOT_ADAPTER=mock_arm \
  ZENOH_LISTEN=tcp/0.0.0.0:7447 python3 scripts/seam_cli.py serve
```

Confirm the startup log says `adapter=mock_arm`. Stop other OpenPAVE seam bodies
on the reachable Zenoh network: raw Zenoh uses shared action/state keys and does
not select or verify a particular adapter. Allow TCP port 7447 between the hosts.

On the DGX Spark (brain), replace `<RPI5_IP>` with the Pi's reachable IP:

```sh
python3 -m pip install -r requirements-seam.txt
export PI5_IP='<RPI5_IP>'
SEAM_TRANSPORT=raw_zenoh ZENOH_CONNECT="tcp/${PI5_IP}:7447" \
  BENCH_ACTION=stop BENCH_PARAMS='{}' BENCH_N=20 BENCH_TIMEOUT_SECONDS=15 \
  BENCH_BRAIN_PLATFORM='DGX Spark' BENCH_BODY_PLATFORM='Raspberry Pi 5' \
  BENCH_OUTPUT=benchmark-results/dgx-spark-rpi5-raw-zenoh.csv \
  python3 scripts/seam_bench.py
```

`stop` is the default action. To exercise the previous `move_joint` workload,
first verify that the only reachable body is `mock_arm`, then set
`BENCH_ACTION=move_joint BENCH_PARAMS='{"joint":1,"position":0.2}'
BENCH_ALLOW_MOTION=1` on the brain command. `move_joint` can move real hardware;
setting `ROBOT_ADAPTER=mock_arm` on the brain does not configure the remote body.
The opt-in is required for every action except `stop` and `estop`.
Real servo adapter behavior is unchanged.

The benchmark retains `BENCH_N`, `BENCH_ACTION`, `BENCH_PARAMS`, `SEAM_TRANSPORT`
(`raw_zenoh` or `device_connect`), and `BENCH_OUTPUT` (default
`benchmark-results/seam-benchmark.csv`). Optional `BENCH_BRAIN_PLATFORM` and
`BENCH_BODY_PLATFORM` are user-supplied labels, defaulting to `unknown`; they are
not detected remotely.

`BENCH_TIMEOUT_SECONDS` defaults to 15 seconds to allow connection and discovery,
including raw Zenoh's fixed 0.5 second settle. It must be finite and positive.
The deadline includes worker startup, SDK imports, connection, discovery and the
request. Total latency times `send()` inside the worker, excluding worker startup
and backend import. Each send creates fresh transport state, so these are
per-call measurements with setup overhead, not pure network latency or
steady-state performance. The seam segment subtracts only body-reported
execution latency; it still includes connection/discovery and other overhead.
`mock_arm` logs actions without hardware and does **not** supply `latency_ms`,
so its execution and seam segment columns remain blank rather than claiming zero.

Each request runs in an isolated spawned process. This is necessary because
`device_connect.send()` synchronously calls connect/discover/invoke and ignores
its timeout argument: asyncio cancellation or a thread cannot enforce a deadline.
Raw Zenoh closes its session on cooperative cancellation, but its open/close and
publish calls can also block. On deadline the worker is terminated and reaped
(with a bounded terminate wait then kill); OS process resources are released.
This cannot retract a command already received by the body. It also cannot
promise SDK-specific graceful deregistration after forced termination.

Device-connect attempts continue after failures/timeouts using new workers and
RPC invocations. Raw Zenoh continues after explicit failed body responses,
but conservatively stops when no valid response is received (including exceptions
and timeouts). Check body availability, matching current code and connectivity
before restarting. This is a diagnostic policy: correlation IDs already prevent
delayed replies from being accepted for another request. Normal raw Zenoh runs
still require exclusive use of the shared action/state keys because T4 does not
select a body instance and other publishers can send commands to the same body.
The reported attempted count can therefore be smaller than `BENCH_N`.

CSV rows are flushed after every attempt. `completed`, `failed`, and `timeout`
are mutually exclusive statuses; backend `no_reply` responses count as timeouts.
Exceptions, missing responses, and timeouts leave latency fields blank. Valid
unsuccessful body responses retain observed round-trip timing, and body timing
only when supplied as a finite nonnegative number. Invalid responses are failures.
Timeouts and failures include error details. Success rate uses all attempts;
mean, P50, P95 and minimum latency use successful attempts only. Missing body
timing is excluded from execution and seam statistics. With no successes,
statistics are explicitly unavailable. Failed and timed-out summary counts are
separate categories.

## Sustained communication stress test

`seam_stress_bench.py` measures the raw Zenoh request-response path through the
brain, network and Raspberry Pi 5 software body. Use `seam_bench.py` for per-call
latency with session setup. The stress test opens one session per trial, verifies
the remote `mock_arm` via `lease_status`, and uses its body ID for every `stop {}`
request. Setup, warm-up (at up to 10 requests/s) and the warm-up drain are excluded
from measured latency and throughput.

Use the same OpenPAVE checkout, Python version where practical, and
`requirements-seam.txt` on all three hosts. Start the mock body on the Pi.

```sh
SEAM_TRANSPORT=raw_zenoh ROBOT_ADAPTER=mock_arm \
  ZENOH_LISTEN=tcp/0.0.0.0:7447 python3 scripts/seam_cli.py serve
```

Confirm `adapter=mock_arm` in the body log. Keep only this body reachable on the
test Zenoh network and stop competing request publishers. The client uses the
specified TCP endpoint and aborts if it observes multiple body IDs during its
bounded verification window. Verification covers the bodies that reply during
that window. The body ID changes when the server restarts.

On DGX Spark, substitute the Pi's IP and start at 1 request/s.

```sh
PI5_IP='<RPI_IP>'
ZENOH_CONNECT="tcp/${PI5_IP}:7447" python3 scripts/seam_stress_bench.py \
  --rate 1 --max-in-flight 1 --warmup-seconds 5 --duration-seconds 15 \
  --timeout-seconds 1 --brain-platform "DGX Spark" --body-platform "Raspberry Pi 5" \
  --output benchmark-results/dgx-stress-r1-trial01.csv
head -n 6 benchmark-results/dgx-stress-r1-trial01.csv
```

On Orion O6, use the same command after the Spark pilot finishes. Set
`--brain-platform "Radxa Orion O6"` and use
`--output benchmark-results/orion-stress-r1-trial01.csv`. Compare the pilots
before moving to 10, 25, 50 and 100 requests/s. These are candidate rates.
Advance only while both hosts sustain the offered rate without recurring
timeouts, rising tail latency or Pi resource pressure. Compare in-flight caps
of 1, 4 and 8 at the same offered rate. Use comparable wired links and repeat
trials in alternating host order against the same body process and log sink.

Each trial requires a new CSV filename. Rows represent scheduled measurement
slots and can be sorted by `seq`, since replies can complete out of order.
`skipped_scheduler` means the send missed its slot and
`skipped_concurrency` means the outstanding limit was full. The sender resumes
at the next eligible slot. Save the console summary with the CSV for setup time, outcomes,
peak in-flight and diagnostic reply counts. The summary reports achieved
attempt and publish rates separately. A publish that returned can still lack
a body reply. Successful throughput uses replies received during the active
measurement window. Success rate divides completed requests (including the
drain) by publish attempts (including failures and timeouts). Mean and
P50/P95/P99 use successful round trips only. The CSV includes scheduler lag
and publish duration for diagnosing client-side delays.

Press Ctrl+C on the brain to stop scheduling and drain outstanding requests
through their deadlines. The default is to abort after three consecutive
timeouts (`--abort-timeouts`) or a local publish error. A separate watchdog
can terminate a stalled SDK worker, in which case only flushed CSV rows are
retained. Each scheduled request gets a single attempt. A request the Pi
already received can continue after a client timeout. When both trials finish, Ctrl+C on the
Pi ends the body service.

Round-trip latency includes Zenoh, network transit, serialized body dispatch
and the mock adapter's per-action logging. Measuring isolated network
latency, GPU speed, inference or physical robot performance requires separate
experiments. Duplicate and late classifications use a bounded history and
count only replies seen while the subscriber is open. Locating the cause of
a timeout requires separate client, transport or body diagnostics.
