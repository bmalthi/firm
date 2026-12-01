# Running a firm on the Linux VM

> **Quick Reference — Linux VM & Sandbox**
> * **One Persistent Ubuntu VM per Firm:** Every role runs as a dedicated Linux user (`firmrole-<hash>`) with its own `0700` home, `systemd` slice (`user-<uid>.slice`), and **rootless Docker daemon**.
> * **Scratch vs. Durable Storage:** Build and check out code in `~/scratch` (preserved between work periods). Save durable deliverables on `~/drive` (`/srv/firm`, served via internal Samba with reporting-line POSIX ACLs). Installed tools and language caches (`uv`, `npm`, `Cargo`, `Go`) in `~` persist across runs.
> * **Two CLIs:** Use `firm` for everyday firm lifecycle and network grants (`firm start`, `firm stop`, `firm network`). Use `firm-sandbox --config PATH` for low-level guest diagnostics (`ps`, `logs`, `storage`, `data-status`), explicit cleanup (`dispose`) and Mac image maintenance. (Invoke directly when installed via `uv tool install`, or prefix with `uv run` inside a repo checkout.)

The [sandbox design](../design/sandbox.md) describes what the model guarantees,
why, and what it does not.

## Contents

- [Create and start a firm](#create-and-start-a-firm)
- [Roles on the Linux VM](#roles-on-the-linux-vm) ([Lifecycle and diagnostics](#lifecycle-and-diagnostics))
- [Retained files](#retained-files)
- [File server](#file-server)
- [Docker inside a role](#docker-inside-a-role)
- [Network access and cutoff](#network-access-and-cutoff)
- [Development limits](#development-limits)

The base image trusts the pinned Ubuntu cloud image, Ubuntu package repositories,
Docker's apt repository, checked against Docker's published signing-key fingerprint,
nodejs.org's newest Node 24, and the Chromium that the pinned Playwright release
downloads. Every other download `assets/linux-base.yaml` installs as guest root is
pinned by content digest: uv's release tarball by SHA-256, and the Claude Code and
Codex npm tarballs with their arm64 platform packages, and the AGY CLI, by SHA-512.

## Create and start a firm

Use the ordinary `firm.toml` provider and account configuration from the
[runtime guide](runtime.md). Create a dated firm directory and its `sandbox.toml`:

```toml
[firm]
id = "2026-09-14_development"
cpus = 8
memory_gib = 16
disk_gib = 60

[network]
egress = "observe"
allow_hosts = []
```

`[firm]` sizes the Linux VM. Edit `cpus` or
`memory_gib` later and the stopped VM takes the new size on its next boot, keeping its
disk; size them from
[its resource history](runtime.md#sizing-a-firm-from-its-resource-history) after a week
of real use. `disk_gib` is an integer in GiB, at least 20 (the base image's size), default 60, used only when
creating the Linux VM. Editing it leaves an existing firm's disk unchanged.

New VMs clone a shared software base image cached at
`~/Library/Caches/firm/linux-base/`. Firm builds it once per Mac on ordinary Apple
Virtualization networking, outside the firm's network and egress proxy. The base
contains Docker, Samba, cifs-utils, uv, the newest Node 24, the pinned Claude Code,
Codex and AGY CLIs, a `python` command for `python3`, and tools roles cannot install
without sudo: poppler's PDF tools, ImageMagick, `rsvg-convert`, ffmpeg, pandoc, jq,
ripgrep, zip, and LibreOffice without a display (with metric-compatible Calibri and
Cambria fonts).

The build also installs the pinned Playwright release's Chromium, with the OS libraries
that version needs, into `/opt/firm/ms-playwright`, owned by root and read-only to roles,
and records its minor version as `X.Y.0` in `/opt/firm/playwright-version`. Each new
role's own Playwright cache, `~/.cache/ms-playwright`, links to those browsers.
`PLAYWRIGHT_BROWSERS_PATH` names that cache, so guest LLM CLI sessions and AGY sessions, which have
their own homes, find it, and `PLAYWRIGHT_SKIP_BROWSER_GC=1` stops installing another
Playwright version from deleting the links. A role that adds the matching Playwright
(`uv add "playwright~=$(cat /opt/firm/playwright-version)"`) launches Chromium without
a download; any other version downloads into the role's own cache as before, and the
role removes downloads it no longer needs. Roles never write to the shared folder. A VM
cloned from an older base has no shared browsers, and its roles download their own.
Native rendering of trusted local HTML uses Playwright's default
`chromium_sandbox=False`. Ubuntu's AppArmor restriction on unprivileged user
namespaces remains enabled, so `chromium_sandbox=True` can fail with "No usable
sandbox"; the dependency installation does not change this security policy.
The [browser acceptance tool](../tools/acceptance/README.md) measures SDK and
browser setup separately, supports warm setup in the same role, and checks offline
reuse with Linux egress disabled. Download failures, missing OS libraries and
Chromium sandbox refusals need separate diagnoses; observe-mode downloads do not
establish that a CDN is allowed in enforce mode.
Each firm's boot performs only offline configuration behind its sandbox network and creates
its own machine ID, SSH host keys, Samba SID and certificate.

Firm builds a new base when there is none or its recipe or generalize script
changed, and then deletes images from earlier recipes. It never rebuilds an image
just because it is old: once the image is over 30 days old, `firm check` on a firm
without a VM yet says so, and you choose when to rebuild by deleting
`~/Library/Caches/firm/linux-base/`. The next new firm then builds a fresh image with
current updates. Existing VMs keep the tool versions they were created with; discard
the VM or create a new firm to get newer versions. Build failures keep cloud-init and Lima logs in
`~/Library/Caches/firm/linux-base/build-logs/`.

If a firm's first boot fails, Firm copies the end of `cloud-init-output.log` and
`cloud-init.log` to `durable/linux/provision.log` before powering off; the error
names that file.

The guest has no time source (Lima's plain mode runs no guest agent, and no time
server is reachable), so each run's launch sets the guest clock to the host's when
they differ by more than 2 seconds, for example after the host slept.
`[network]` defaults to `egress = "observe"`, allowing all public HTTP/HTTPS hosts
and logging per-role traffic while blocking private/loopback/LAN ranges. The stricter
opt-in `egress = "enforce"` restricts hosts to the baseline, `allow_hosts` and owner grants,
and `tooling_hosts = false` (default `true`) narrows that baseline to the model
providers; see [network access](#network-access-and-cutoff). An optional `[mac]` table names an enrolled
Mac image; that image records its one to eight station accounts (see
[the Mac station guide](mac-station.md)); without it the firm has one VM.

```sh
uv run firm init firms/2026-09-14_development \
  --firm-id 2026-09-14_development \
  --mandate firms/2026-09-14_development/mandate.md \
  --config firms/2026-09-14_development/firm.toml
uv run firm start firms/2026-09-14_development \
  --sandbox-config firms/2026-09-14_development/sandbox.toml
```

`up` boots the Linux VM and installs its guest controller, boots its Mac VM when
the firm has Mac stations, starts the file server, then forwards the runtime's MCP
port narrowly into the Linux guest's loopback over the host-owned management SSH
connection. Role tokens still authenticate every MCP request.

## Roles on the Linux VM

Every role is a Linux account `firmrole-<hash>` (UID 2000 to 49999, allocated
deterministically and never reused) with a private home `/home/<account>`, its
private `work/` directory, `scratch/` for checkouts and builds, and its `drive/` mount
point, all `0700`. Scratch is created on launch, including in an existing home.
Its path is supplied with the role's other paths through `Layout`. Provisioning also
reserves a subordinate UID and GID range of 65536 IDs at
`100000 + index * 65536`, written to `/etc/subuid` and `/etc/subgid`, and writes
the unit for the account's standard slice `user-<uid>.slice`. Rootless Docker is
installed for the account once, and the role home is flushed to disk before the role is
recorded, so an emergency power-off cannot leave an empty, and therefore masked,
`docker.service` user unit. How the slice, user manager and daemon are started
and settled is in the [sandbox design](../design/sandbox.md#roles-on-the-linux-vm).

A run starts inside the slice: the guest controller starts the user manager and the
rootless daemon, then launches the command with
`setpriv --clear-groups -- systemd-run --scope --slice=user-<uid>.slice --uid=<uid> --gid=<gid>`.
In scope mode systemd-run changes only the user and primary group, so `setpriv` first
drops root's supplementary groups: the run holds only its account's own group. The
environment carries `HOME`, `DOCKER_HOST=unix:///run/user/<uid>/docker.sock`,
`XDG_RUNTIME_DIR`, `FIRM_CREDENTIALS_DIR`, `FIRM_RUN_ID` and `FIRM_STATE_DIR`.
State and credentials live under `/run/firm/<role>/`, a tmpfs that vanishes on
reboot; secrets are written there as the account, create-only and `0600`.
Settlement writes `exit.json` last, including the slice's `usage`: peak memory, CPU
time and OOM kills for the whole run, read just before the slice stops. The runtime
stores them on the run and **System → Diagnostics → Resources** shows them; the peak
counts page cache, so it is an upper bound on what the run needed.

Tool-free summaries, choosers and staffing calls use four reusable `s-slot-N` accounts.
These accounts have no subordinate IDs, Docker daemon or user manager. Their commands
run as restricted systemd services: other homes and shared `/run` are hidden, temporary
directories and shared memory are private, and persistent writes are confined to the
slot's home and its call state. New namespaces and privilege escalation are disabled.
Only IPv4/IPv6 sockets may be created. Internal socketpairs support provider event loops,
but message syscalls that can send or receive file descriptors and `io_uring` are denied.
Kernel keyring syscalls are also denied because per-UID keys can outlive a call.
The controller confirms the slice is empty, removes the whole home and run state with
a bounded descriptor-relative worker, and verifies cleanup before publishing resolved
exit or starting another call. Cleanup failure leaves the run unresolved and its slot
unavailable; it does not retire or silently reuse the account. Run logs remain separate
in root-owned journals and can be selected with `logs s-slot-N --run-id RUN_ID`.
Power-off still completes even with quarantined slots. Their reservations survive it;
after restart, guest cleanup must succeed before those slots become available again.

Keep deliverables and work colleagues need on the drive. Scratch and Docker state persist between work periods. When an activation ends, settlement runs under a 20-second deadline:
1. **Stop the slice & verify quiescence:** Signals slice child processes, captures slice usage, stops the rootless daemon and `user-<uid>.slice`, then confirms the kernel's recursive `cgroup.events` reads `populated 0` (or the slice cgroup is gone).
2. **Unmount `~/drive`** and remove temporary run credentials. Settlement neither deletes nor walks retained storage.

A failed slice stop or emptiness check keeps execution reserved until resolved. Owners
inspect machine-wide disk state with `firm analyze PATH --section overview` or
`--section resources`, or **System → Health**. For per-role attribution, use `firm-sandbox --config PATH storage [ROLE]`: without ROLE it includes every account, including
retired roles. ROLE is the sandbox role ID, `r-` followed by the employee ID (`r-e3`);
`storage` lists them as keys. Its JSON `roles` map reports `retired`, plus `du -s -x
-B1` allocated-byte estimates under `scratch`, `docker` (the rootless Docker data
root, `~/.local/share/docker`), `work` and `.firm`. Each root is opened descriptor-by-descriptor
(`_open_relative_dir(..., same_device=True)` with `O_NOFOLLOW`) without following symlinks
or crossing filesystem boundaries before running `du -s -x -B1 /proc/self/fd/{fd}/.`;
`du` does not follow symlinks inside the measured trees or cross filesystem boundaries,
and `storage` reports `unknown` if a component along `~/.local/share/docker` is a symlink
or mount. Both forms share one 60-second deadline across sorted roles and
categories, without execution locks. Timeouts or missing totals report unknown, with
`completed`, `timed_out` and `skipped` reasons; a nonzero `du` exit with a total marks
it incomplete. Retry unknown roles individually. Measurements are returned on demand,
not recorded in run receipts or analysis history.

Roles remove unwanted scratch files with `rm` and inspect Docker usage
with `docker system df`; `docker container prune`, `docker image prune` and
`docker builder prune` remove state they no longer need. At 85% Linux disk usage,
every role receives a low-disk notice from the latest fresh machine sample.
Every twentieth work period also carries a housekeeping reminder. Operations mails
the owner when Linux first reaches 85% used and on recovery below 80%; readings in
between do not change the alert state, nor do sampling gaps or host restarts.
Only known new readings send mail. Nothing is removed by age or quota.

Owners explicitly dispose of an idle role's state with `firm-sandbox --config PATH
dispose ROLE`. It refuses running or unresolved runs, works for active and retired
accounts, does not change retirement, and does not tell the role; if the role might be
running or woken meanwhile, pause it first with
`firm stop-role DIRECTORY EMPLOYEE_ID --request-id ID` (the employee ID, such as `e3`, not
the sandbox role ID), wait for its run to finish, and resume it with `firm resume-role`
afterwards. It starts the role's user manager and rootless Docker daemon, stops running
containers, then prunes stopped containers, dangling images and ordinary build cache, then stops and verifies
the slice and recreates scratch empty (`0700`, role-owned). Tagged images, volumes, `work` and `.firm` stay. It returns `reclaim.categories`
(`scratch`, `docker_containers`, `docker_image_deletion_records`, `docker_build_cache`), each with
removed `count` and `bytes`, `skipped` reasons, `completed` and `timed_out`; image
counts are untagging and layer records, not distinct images; if Docker is unavailable
its categories say so and scratch is still cleared. Containers with a restart policy may
come back up with the daemon; disposal stops them before pruning. Stopping is best-effort;
a failure is reported as `stop_failed` under `docker_containers`. A role without
an account is a no-op.

Handoff preserves files by default. A completed period's `clean_up` requests disposal
shortly after it ends, while the firm is running (or at the role's next launch, if it is
woken first). The idle-role loop attempts cleanup for at most one role per tick, shared
with retirement and expired temporary appointments. Cleanup receipts are logged,
including partial results; exceptions wait fifteen minutes before another idle attempt,
with next-launch cleanup still available. Next-launch cleanup is recorded as `cleanup`
in `record.json` and proceeds if scratch can be prepared and the slice is empty. Tagged
images and volumes stay. Failed or interrupted periods do not apply their handoff.

Disposal has separate budgets: 15 seconds for user-manager/daemon startup and socket
wait, 30 seconds shared by Docker stopping and pruning, 20 seconds for slice shutdown,
and 30 seconds for scratch. Ordinary settlement retains its 20-second budget.

At launch, a symlinked or file scratch is replaced without following it, and a
foreign-owned scratch directory is re-owned to the role.

`stop(run, timeout)` terminates the slice and bounds the guest acknowledgement and exit
wait (default 30 seconds). It returns only a settled run: one still running at the
deadline, or whose cleanup the guest could not finish, fails as unsettled and is held
while other runs carry on; a VM or control channel that does not answer fails as
unavailable, which says nothing about the run. `run` follows output live; `logs` pages through retained
output (up to 64 MiB per run). Finished guest journals are retained for **7 days** and
swept hourly once the host has committed tool-call tallies, provider usage, and slice
usage to SQLite (after pruning, `firm analyze` keeps the recorded history while raw
stdout is removed from `firm-sandbox logs`).

While the firm is running, the dispatcher disposes then retires idle fired roles,
retrying failures after fifteen minutes.
`firm-sandbox --config PATH retire ROLE` only retires the identity and preserves its files;
it refuses running or unresolved runs. Summary roles retire without disposal. `firm-sandbox
--config PATH purge ROLE [--home | --workspace]` permanently deletes an already-retired or
archived role's drive workspace tree (once its child workspaces have been purged) and,
for retired guest accounts, clears `work`, `.firm`, tagged images, build cache and volumes
while keeping UID tombstones intact.

When a temporary employee's last allocated work period finishes (completed, or failed by a
refusal or an unclassified failure, not by a runtime stop — inactivity timeout, owner stop
or host restart — or a transient, quota, auth or configuration failure), the dispatcher
disposes of its scratch and disposable Docker state the same way, without retiring it: the
role stays employed, keeps its home, drive files and working memory, and can still be
renewed or promoted; a renewed role starts its next period with an empty scratch.

### Lifecycle and diagnostics

While a start, a stop or a replacement holds the firm's VMs, `firm status` and
`firm list` report the sandbox state `changing` rather than read a VM part-way through
it. Status reports `recovery_required` when Lima cannot establish a normal VM state. An
unknown `running` value is not evidence of shutdown. Force stop can act on a broken
instance and verifies shutdown before releasing execution ownership; it preserves
every guest disk.

`down` on a Linux VM whose state Lima cannot establish powers that VM off and
shuts down the rest normally, whether or not the caller supplied expected runs.

A running Linux VM whose network boundary is not ready cannot be shut down
gracefully. An ordinary `down` flushes guest writes and powers off every resource.
When the caller supplied expected runs, as a runtime-managed shutdown that must
account for active execution does, this is an error instead, and `force-down` is
the explicit path. With a ready boundary, expected runs make `down` refuse while any
other run is active.

A runtime restart interrupts its owned active runs: the new runtime process
stops them before admitting fresh work. Existing owner-stop and timeout causes
stay intact.

The guest controller is installed root-owned at `/usr/local/libexec/firm-controller.py`,
with the sandbox's strict JSON decoder beside it as `strict_json.py`, which the
controller loads by path to read anything a role can shape. It is reached through
`sudo -n` from the Lima user; a change to either file is reinstalled on the next `up`,
which refuses while a role is running.

Every host call is one such sudo, so the install also writes an rsyslog rule,
`/etc/rsyslog.d/10-firm.conf`, that keeps two things out of `/var/log/auth.log`: the
Lima user's successful controller call, matched as the whole message, and the PAM
session lines around every sudo, which name no command. A denied call, extra arguments,
another command, a terminal or another user still logs its `COMMAND` line. The install
validates the rule with `rsyslogd -N1` and removes it if rsyslog refuses it, because one
bad rule stops `auth.log` altogether. The journal keeps every line and is capped at
500 MB.

Use `firm-sandbox` for normal lifecycle operations. A direct `limactl` restart can
attach Lima's own network instead of Firm's filter. On the next `up`, Firm stops
that VM, verifies shutdown, and boots it again with its filter.

## Retained files

VM disks live under `durable/linux/` and, with a Mac, `durable/mac/`, whose
`stations/<n>/` holds each station's lease records. On the
Linux disk, `/home/<account>` holds each role's private home and provider
conversations, `/srv/firm` the shared trees, and each role's rootless Docker
images and volumes stay in its home. Scratch, stopped containers, images and ordinary
build cache persist until explicitly removed. Stopping retains the disks.
Retiring a role keeps its home inaccessible to later roles until the firm is
replaced.

Sockets and Lima runtime state for a firm with a long directory path live under
`/private/tmp/firm-<uid>/lima/`. Stopping copies its `*.log` files into
`durable/.../lima/<instance>/logs/` first, best effort, keeping the previous stop's
copy in `logs.previous/`, so the runtime directory can then be removed; the next
start rebuilds it.

`firm-sandbox replace` discards every guest disk, homes, daemons, images, volumes
and the shared trees included, and starts a fresh Linux VM; with `[mac]` it also
clones `mac.image` again for the firm's shared Mac VM, so edit that setting first to select a
different image.
Do not use it on a runtime-managed firm: back up and replace a firm as a whole, as
[runtime operations](runtime.md#firm-inventory-export-and-deletion) describe.

To keep a finished run without its disks, `firm export` copies the shared trees, and
optionally each role's `work/` and provider sessions, out of the Linux VM into the
firm's `export/` directory, and `firm discard-vms` exports, homes included, and then
discards both VMs for good. The copy streams through the guest controller over the management channel,
not over the file server, and boots only the Linux VM when the firm is stopped.

## File server

The Linux VM serves `/srv/firm` as the SMB share `firm` from `smbd` bound to its own
loopback. Every role has a file server login there (`firmfile-<hash>`, in group
`firmfiles`) with a password the sandbox generates once and keeps in
`durable/file-server.json`. No account is created on the host. Who can read and
write what is set by ACLs described in the
[sandbox design](../design/sandbox.md#the-file-server); they are recomputed from the
org chart at every firm start.

Each organizational run mounts `//127.0.0.1/firm` at `<home>/drive` with
`mount.cifs`, run as root with the account's `uid` and `gid`, the password in the
mount helper's environment and never on a command line, works in
`<drive>/org/<address>/work`, and unmounts at settlement. A failed mount fails the
launch with the reason. The mount options are SMB 3.1.1 with NTLMSSP, `forceuid`,
`forcegid`, `file_mode=0700`, `dir_mode=0700`, `noperm`, `mfsymlinks` and
`actimeo=1`: the account owns what it sees locally and the server's ACLs decide
access. Samba disables multichannel for the loopback connection, and the `fruit`
and `streams_xattr` modules keep the Mac station's mount working.

The sandbox forwards port 445 to one per-firm loopback port on the host, and,
when the firm has Mac stations, on into the Mac VM's loopback, over its own SSH
channels, so the share never crosses a network interface or the packet filter. The
owner login `firmowner` is a Samba admin user. Use **Results** in the console to
browse and download deliverables directly, or inspect the SMB URL and password with
`firm-sandbox --config PATH data-status` and run
`mount_smbfs //firmowner@firm-<port>.localhost:<port>/firm <directory>` (or open the
URL in Finder) when you want a host mount; see
[runtime operations](runtime.md#start-and-stop). The URL names the host as
`firm-<port>.localhost`, which macOS resolves to loopback, rather than `127.0.0.1`:
macOS keeps one SMB session per server name and user, so with a shared name a second
firm's drive is refused with "Authentication error" while another firm's is mounted.
Mount each firm with its own URL and several can be open at once.
The port and password are chosen once per firm and survive stop, start and host
restarts; only discarding the VMs replaces them.

## Docker inside a role

Docker is each role's own rootless daemon, started at run start under the role's
slice and stopped at settlement. `docker`, Compose and Buildx come from the image.
Bind mounts from the role's home and from its drive work as on any Linux host;
container users map into the role's subordinate range, so a file a root container
writes is owned by the role's account on the host and a uid-1000 container's file
by the corresponding subordinate ID. Named volumes live in the role's home across
restarts and are gone with the firm's replacement.

Disposal (`dispose`, fired-role cleanup, a temporary appointment's finished final
period, handoff `clean_up`) never uses `-a`, prunes volumes or removes tagged images;
anonymous volumes stay too, and separate Buildx builders are not swept. Container
writable layers go with disposal, and the owner may dispose without telling the role, so
keep container data in a volume or on the drive. Expect some rebuild cost after
disposal.

A published port is bound on the Linux VM's loopback and reachable from the role
itself; nothing forwards it to the host. **Guest loopback is shared by every role**:
other roles can reach published ports and compete to bind them.

## Network access and cutoff

A guest reaches the internet only by name, through a proxy the host runs beside each
VM's packet filter. The filter lets nothing else out: no direct connection to any
address, no UDP, no DNS. The proxy resolves names itself and defaults to
`egress = "observe"`: all public HTTP/HTTPS hosts are allowed, private/loopback/LAN
ranges stay blocked, and per-role traffic is logged. Observe is the default because
the baseline already includes GitHub, PyPI, npm and Docker Hub, which can receive
data, so hostname allowlisting offers little protection while blocking legitimate sites.

The stricter opt-in `egress = "enforce"` admits a request when
its host is on the firm's allowlist: the built-in baseline (the provider APIs, GitHub,
the package registries, Ubuntu and Debian package mirrors, `astral.sh` and its installer
redirect host `releases.astral.sh`, and, for a Mac, Apple's download hosts),
`[network] allow_hosts` in `sandbox.toml`, and the hosts the owner granted while the
firm ran. An entry is an exact lower-case name or `*.example.com` for every subdomain.
The baseline is the model providers' hosts plus a developer tooling tranche (GitHub,
the registries, the mirrors and Apple's hosts), both listed in the
[sandbox design](../design/sandbox.md#network-filter--egress-proxy-egress_proxypy).
`[network] tooling_hosts = false` drops the tooling tranche from the proxies of both the
Linux VM and the Mac VM, leaving the providers, `allow_hosts` and grants; like the mode,
it changes on the next VM start.
Anything else is refused with `403`, which a role reads as a host the firm has not
allowed yet and asks for with `request_access`; see
[owner requests](runtime.md#owner-requests).

Every role's run carries `http://<role>@<gateway>:<port>` in its proxy environment
variables, so `curl`, `git`, `uv`, `npm`, `apt`, Claude Code, Codex and AGY go through
it unchanged and label their requests with the role; clients that omit userinfo, such
as Chromium, go through the proxy under the same firm-wide rules and are logged as
`unknown`. The role's rootless Docker daemon pulls
through it, and its Docker client configuration passes the same settings into every
container and build. A tool that resolves names itself fails fast, because the guest's
resolver points nowhere. Web search needs none of this: Claude Code's WebSearch,
Codex's web search and AGY's `search_web` run on the provider's side, so only the
provider API has to be reachable. WebFetch and `curl` reach public hosts, subject to the allowlist in enforce mode.

When opting into enforce, read the hosts a workload uses from
`firm analyze --section network` and put the ones it needs in `allow_hosts`.
The mode is recorded in the filter's policy
and changes on the next VM start. In observe mode, host-access requests return granted
without asking the owner; hostname, port and public-address checks still apply. This
mode permits outbound actions as well as reads.

The owner can inspect the record and cut every VM off:

```sh
uv run firm network /absolute/firm status
uv run firm network /absolute/firm off
uv run firm network /absolute/firm on
uv run firm network /absolute/firm allow api.example.com
uv run firm network /absolute/firm revoke api.example.com
```

`allow` and `revoke` change the granted list on the running VMs at once; nothing
restarts, and a stopped VM takes the list on its next boot. `revoke` acts on granted
hosts only; baseline and `allow_hosts` entries are changed in `sandbox.toml`. Status
reports the allowlist with each host's source, the proxy's summary of requests by role
and host (requests, refusals and bytes each way, bounded at 512 role-host pairs with an
overflow count), and each VM's filter counters. It marks current observations with
`live: true`; after stop, a saved observation is historical and includes its timestamp.
The proxy writes one JSON line per request to the VM's `scratch/egress.jsonl` with the
role, host, port, outcome and byte counts, never request bodies or URLs beyond the
host. The filter's own counters still record outbound bytes by destination address;
with egress closed, bytes blocked there are a role trying to go around the proxy.
What a cutoff keeps open and what the records do not prove are in the
[sandbox design](../design/sandbox.md#security-boundaries).

## Development limits

Ordinary Linux accounts, one slice per role and per-role rootless daemons provide
filesystem and process separation within one shared kernel. Anything that needs
macOS, Xcode, a simulator or a desktop app happens on a
[leased Mac station](mac-station.md). Keep owner credentials and unrelated host
files outside the guests.

Verify a configured environment with the [acceptance tools](../tools/acceptance/README.md)
on disposable firms.
