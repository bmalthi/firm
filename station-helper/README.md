# Station helper

The station helper is a signed app, installed as `Firm Station Helper.app`, that
runs as each station account in the firm's Mac VM. It accepts one authenticated Unix
socket connection at a time, binds itself to a firm, role and lease, and launches applications,
tracking each one. `launch_app` defaults to `launch_mode:"launch_services"`, so each app
owns its protected data access. `launch_mode:"direct"` deliberately spawns a child that
inherits the helper's TCC grants and fixed environment, for tools opening the shared
drive. Direct mode is refused for Apple platform apps, which macOS kills when spawned
that way. The lease
binding survives connections: a connection that ends closes nothing, and the next
connection presenting the same binding adopts the lease's applications, ledger and
element handles. A different binding is refused while that lease still has applications
open. A release clears the binding and closes its applications; ledger and process
identity checks must confirm cleanup before another lease can bind. What a release cannot verify
gone stays in the ledger, across connections and helper restarts: the helper keeps
accepting connections, reports not ready and refuses new bindings until a later release
verifies those applications have stopped. It never terminates an application an
earlier helper process left. The helper is signed
with the hardened runtime; how it and the station relay authenticate each other is
in the [sandbox design](../design/sandbox.md#the-mac-lease).

`bind_lease` accepts `firm_id`, `role_id`, `lease_id`, and an optional `duration_seconds`
(`1–3600`, default `1800`, after which the helper ends the connection while keeping the
lease binding), and replies with `lease_bound:true` and `adopted` (whether the binding
already existed). Status reports
`lease_bound` beside `session`, which describes the macOS login session. In Swift,
`LeaseState` holds the `LeaseBinding` and launch policy; `LeaseLedger` records the
applications that must be verified gone on release.

Launch verifies the returned PID, station UID, kernel start time and executable authority,
then waits for an activatable AppKit registration.
It does not require `isFinishedLaunching`, which some applications never report.
An executable directly inside the requested bundle's `Contents/MacOS`, including a
sibling reached by in-place exec, retains tool access. A relocation outside that
directory requires dynamic signature validation against the original
executable's exact CodeDirectory hash, as production Chrome makes a temporary signed
clone. An unrelated executable or reused PID cannot gain control. The pending launch's
kernel identity is persisted before GUI registration; release and failed-launch cleanup
still find the original process after relocation or an unauthorized exec.

Besides `status`, `bind_lease`, `launch_app`, `release`, and `list_apps`, it serves the
desktop operations: `list_windows`, `capture_window`, `inspect_ax` (default `depth` `3`,
range `0–8`; default `max_elements` `100`, range `1–500`), `action`, `focus`, `type_text`,
`press_key`, `click`, `drag`, `scroll`, and `tap_sequence`. The pointer operations take
`modifiers`, held as real key presses for the length of the call and released however it
ends; `click` and `drag` take `hold_ms`, `drag` takes `duration_ms` to pace its steps,
and `tap_sequence` posts up to 64 taps, each with an optional `after_ms` delay (`0–5000`
ms), and reports the offsets it achieved. One request may intend at most
20 seconds of input, inside the relay's 30-second request deadline.
Input requests use a scoped macOS interactive activity so a windowless helper's
timers and WindowServer calls are not treated as discretionary background work.
Posting offsets remain observations, not guarantees of application receipt timing.
`type_text` keeps to the same 20-second budget, and posts a character longer than a
keyboard event's 20 UTF-16 units as several events split between Unicode scalars.
`list_apps` replies with the lease's tracked applications that are still running, each
with `pid`, `bundle_id`, `name` and `active`.

Arguments follow one rule. A required argument has its exact type, and JSON null is
not a value. An optional argument that is absent or null takes its default; present,
it is checked like a required one and refused when wrong, never replaced by the
default or clamped. Integers are whole JSON numbers, so `4.0` and `true` are refused.

`inspect_ax` accepts an optional `handle` from an earlier inspection of the same PID
and lease. Its `depth` (`0–8`, default `3`) is relative to that element; omitted handles
start at the application. Inspections batch attribute reads, cap elements by
`max_elements` (`1–500`, default `100`) and time at three seconds, and return the useful
partial tree with `truncated` and `truncation_reasons`.
Continue from a returned branch handle to reach deeper controls or avoid a slow subtree.
The walk runs off the main actor, so a slow application does not hold up cancellation
or the connection's other events. Handles last five minutes, and the helper keeps at
most 4096, dropping the oldest first.

A relocated executable keeps tool access only while its signature matches the
original's CodeDirectory hash for the helper's own architecture. An application run
translated under Rosetta has a different hash, so a relocation there loses access: the
check fails closed.

`Main.swift` serves the socket protocol. Its accept thread owns each connection,
closing the descriptor only once that connection's server and reader thread are done.
`StationHelper.swift` implements the operations, behind the `StationHelperServing`
protocol; `StationRuntime.swift` holds the session, process and sleep operations its
lease lifecycle uses, so tests can substitute a process table. `HandleStore.swift`
keeps element handles, and `LaunchReply.swift` bounds a LaunchServices launch by its
deadline and its request's cancellation. `Ledger.swift` writes each change to an
owner-only file, replaced whole and never through a link, before it takes effect.

The executable has two modes. `--socket <path>` serves a station.
`--verify-peer <descriptor> <station-uid>` is what the control account's relay runs on
the socket it has just connected: it exits 0 only when the peer runs as that station UID
and the process behind its kernel audit token satisfies the installed helper's
designated requirement, signed with the hardened runtime. Otherwise it exits non-zero,
and the relay ends before it reports `connected`.

Build the VM helper with Xcode and a signing identity:

```sh
DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
FIRM_HELPER_SIGN_IDENTITY='Developer ID Application: Example' \
sh station-helper/build.sh "$PWD/firms/.build/station-helper" 501 502
```

Use `-` as the identity for disposable compile checks. Install and enroll the
signed helper through the
[station enrollment guide](../docs/mac-vm-images.md#station-enrollment).

`build.sh` refuses a version that is not one to three dot-separated numbers, and UIDs
the helper would refuse at launch: values that are not positive 32-bit decimal integers
without leading zeros, a first station UID too high to leave room for eight station
accounts (`> 4294967288`), or a control UID inside those eight station UIDs.

On macOS with Xcode selected, run every helper check from the repository root:

```sh
for script in station-helper/tests/test-*.sh; do sh "$script"; done
```

Each script runs one focused suite: it sources the shared `tests/suite.sh`, which makes a
temporary build directory and compiles the suite's own source list, and then runs the
result. `build.sh` and `test-station-helper.sh` compile every top-level `.swift` file, and
`tools/tests/test_station_helper_suites.py` fails when a helper or test source is
compiled by no suite. `test-main.sh` serves the socket
protocol from a stand-in helper, `test-station-helper.sh` runs the lease lifecycle
against a substitute process table, and `test-build.sh` checks a disposable build and
the arguments `build.sh` refuses. `test_signing.py` checks `signing.py` against
stand-ins for openssl and security; the workspace's default pytest paths do not include
it, and `uv run --locked tools/check.py` runs it by path.
