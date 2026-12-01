# Development checks

Run commands from the repository root on macOS, using the shared uv environment:

```sh
uv sync --locked --all-packages
uv run ruff check .
uv run pytest -q -m "not integration"
uv build --all-packages
```

Run the same local checks with one command:

```sh
uv run --locked tools/check.py
```

This runs Ruff, the package and developer-tools Python tests without integration
tests, Node's console tests, all package builds, and the station-helper tests.
Package builds go to a temporary directory that is removed afterwards, so the check
never writes the repository's `dist/`; `tools/release_check.py` builds its own
candidate archives. Local checks skip unavailable Node/Swift tools;
`uv run --locked tools/check.py --required` makes missing tools fail and is required
for local release validation. Missing repository test files
always fail. There is no GitHub CI; run this batch locally before preparing a release.
The Swift portion runs every `test-*.sh` script in `station-helper/tests/` when
`xcrun --find swiftc` succeeds; the check fails if it finds no such scripts. Among
them, `test-build.sh` makes a full ad-hoc signed helper build in a temporary directory
without a configured signing identity or keychain. Any `test_*.py` or `test-*.py`
files there run under pytest.
Live acceptance checks are excluded.

`uv run --locked tools/check.py --browser` adds the console browser acceptance, the same as
running `uv run --locked --offline --with playwright python -m tools.acceptance.console_browser
--evidence DIR` with a new temporary evidence directory.
It is skipped (or fails with `--required`) when Playwright or its Chromium is not
already cached, because the check runs offline.

The Python suite needs no provider login, enrolled image or running VM. Some tests
bind loopback sockets or use macOS process/filesystem facilities: a restricted
execution sandbox can refuse these even when the code is correct. Run the suite
from an ordinary terminal with local socket access. Swift checks skip if their
compiler is unavailable; use the [helper's test scripts](../station-helper/tests/)
when changing Swift code.

The independent developer-tools suite is not included by the root pytest paths:

```sh
uv run pytest -q tools/tests
```

Console JS tests use Node's built-in runner (verified with Node 26), with no npm
dependencies. One test module per console module lives in
`packages/firm-runtime/tests/web_console/`; they run the real modules against the real
`index.html` through a small fake DOM (`web_console_fake_dom.mjs`) with recorded
`fetch`, a manual clock, and `location`/`history` fakes. The entrypoint runs them all:

```sh
node --test packages/firm-runtime/tests/web_console.test.mjs
```

`app.js` and `analysis.js` export `createApp(env)` and `createAnalysis(env)`. In a browser
they boot themselves; tests set `__FIRM_WEB_CONSOLE_MANUAL_BOOT__` (the fake DOM does this
on import) and build them over a fake window instead.

For a targeted edit, run its test module and related boundary tests first. Run the
full suite before handing over changes spanning components. The
[acceptance tools](../tools/acceptance/README.md) use disposable real firms and
exercise actual VM, provider and optional Mac behavior. Unit tests cannot prove
provider login, VM provisioning, desktop consent, or guest cleanup on a live machine.

## macOS imports fail after a successful sync

If `uv sync` succeeds but Python cannot import `firm_runtime` or `firm_sandbox`,
check the editable-install path files with `ls -lO .venv/lib/python*/site-packages/*.pth`.
Python skips `.pth` files carrying the macOS `hidden` flag. This can recur in
synced Documents/Desktop folders; see [uv issue #16977](https://github.com/astral-sh/uv/issues/16977).
Clearing flags with `chflags -R nohidden .venv` may only fix it temporarily.

To keep uv's environment project-local while excluding it from iCloud storage,
create it in `venv.nosync` and link uv's default `.venv` path to it. First move an
existing `.venv` out of the repository for safekeeping, then run:

```sh
UV_PROJECT_ENVIRONMENT=venv.nosync uv sync --locked --all-packages
ln -s venv.nosync .venv
uv run --locked tools/check.py --required
```

After this one-time setup, use the normal `uv sync` and `uv run` commands above.
Both environment paths are ignored by Git. The `.nosync` suffix is an
[Apple-documented exclusion](https://developer.apple.com/library/archive/documentation/General/Conceptual/iCloudDesignGuide/Chapters/iCloudFundametals.html).

## Test boundaries

- Test observable transitions, permissions, persistence, retries and failure cleanup.
  Keep exact assertions for structured contracts such as event fields, command
  arguments, credentials and protocol schemas.
- For prompts, test resource selection, one-pass substitution, literal user content,
  tool exposure and privacy boundaries. Avoid duplicating paragraphs or checking
  synonyms merely to freeze their wording. Review instruction quality as prose.
- Execute generated scripts with controlled dependencies where possible. Searching
  source code for a function call does not prove the call happens or is ordered safely.
- Give shared test doubles their own support module; test modules should not import
  each other's tests or private setup functions. Share stable domain setup, while
  keeping scenario-specific state visible in the test.
- Use temporary directories and synthetic credentials. Tests must not inspect the
  operator's real firms or contact a live provider by default.
- Test support lives in `tools/test_support/`, outside both packages, so no installed
  package carries test code; the root pytest configuration puts the repository on every
  suite's path.
- Every suite's `conftest.py` imports the process isolation in
  `tools.test_support.isolation`. Each test starts from an allowlisted environment (`PATH`, `TMPDIR`, the locale and a
  fresh `HOME`) at umask 022, so proxy, provider and Firm variables in the developer's
  shell never reach it. A test that leaves the umask, working directory or environment
  changed fails by name: change them through `monkeypatch` or the `umask` fixture.
  Integration tests keep the developer's environment.
- One stand-in per real component. Every suite reaches the Linux VM through
  `tools.test_support.linux_stand_in`: the real guest controller over a simulated guest, the
  real `LinuxVM` driver with only Lima, the packet filter and the host's SSH forwards
  simulated, and a real `Sandbox` over them, its file server included. Lima's power and
  the filter are kept per firm outside any driver, so a sandbox a later command opens
  finds the VM as the last one left it. The Mac VM's is `tools.test_support.mac_stand_in`: the
  real Mac guest controller over a simulated Mac (its station accounts, their processes
  and desktops, each station's helper), the real `MacVM` and `MacStation` with only
  Lima, the packet filter and the host's SSH forwards simulated, and `simulated_firm`, a
  real `Sandbox` over both VMs. `test_sandbox_conformance.py` holds the runtime's `FakeSandbox` and
  `FakeMacs` to the same contract as those real `Sandbox`es.

## Repository map

| Location | Responsibility |
| --- | --- |
| `packages/firm-runtime/src/firm_runtime/` | Durable roles, mail, scheduling, provider adapters, CLI and console |
| `packages/firm-sandbox/src/firm_sandbox/` | VM lifecycle, role isolation, file access and optional Mac stations |
| `packages/*/tests/` | Automated package and boundary tests |
| `station-helper/` | Swift desktop helper and standalone tests |
| `examples/` | Mandates, runnable results, complete messages, and QA work |
| `firms/` | Local firm runs and durable state (ignored by Git) |
| `images/` | Tracked Mac VM image recipes |
| `images/.images/` | Built VM images (ignored by Git) |
| `tools/acceptance/` | Live checks requiring disposable infrastructure |
| `tools/test_support/` | Process isolation and VM stand-ins shared by every test suite |
| `docs/` | Installation and operator instructions |
| `design/` | Implemented contracts and explicit deferred proposals |

Breaking persisted-state and guest-contract changes are allowed during development.
There are no compatibility gates, generation markers, migrations, or fallback shims.
Use fresh disposable state when a change needs it; never automatically reset existing
data. Both packages ship as one version, with the runtime pinning its matching sandbox.
The [release guide](releases.md) covers archive/install checks, browser acceptance and
live first-run evidence.
