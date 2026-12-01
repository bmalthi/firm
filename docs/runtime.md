# Runtime configuration and owner operations

> **Quick Reference — Operating a Firm**
> * **Configuration (`firm.toml` & `sandbox.toml`):** Put `mandate.md`, `firm.toml` (provider profiles, accounts, and optional `[staffing]` / `[github]`), and `sandbox.toml` (VM sizing and `[network]` policy) in the firm's directory.
> * **Dedicated Credentials (`~/.config/firm-runtime/credentials/`):** Use a dedicated login per account (`firm start` wizard or `firm save-credentials`) so OAuth refresh-token rotation never signs out your everyday host CLI.
> * **Console & CLI Parity:** Everything in the local Owner Console (`http://127.0.0.1:8766/`) has an equivalent JSON CLI command (`firm status`, `firm analyze`, `firm send`, `firm reply`, `firm done`, `firm requests`, `firm network`, `firm stop`); attaching files to owner mail is console-only.
> * **CLI invocation:** Once installed via `uv tool install`, run commands directly as `firm <subcommand> ...`. Inside a source checkout of this repository, you can equivalently run `uv run firm ...`, which the examples below show.

Install first — see [installation](installation.md), the [Linux VM guide](linux-vm.md),
and, for an optional Mac station, the [Mac station guide](mac-station.md). The
[runtime design](../design/runtime.md) explains why the contracts below behave as they do.

## Contents

- [Firm configuration](#firm-configuration) ([Role guidance](#role-guidance), [Hiring levels](#hiring-levels))
- [Provider credentials](#provider-credentials) ([Claude](#claude), [Codex](#codex), [Renewal](#renewal), [Correspondence summaries](#correspondence-summaries), [LLM CLIs](#llm-clis))
- [GitHub](#github) ([Organization settings](#organization-settings), [Configuration](#configuration), [Registering the App](#registering-the-app), [Repositories on request](#repositories-on-request), [What roles get](#what-roles-get), [Revoking access](#revoking-access))
- [Owner requests](#owner-requests) ([Network hosts](#network-hosts))
- [Start and stop](#start-and-stop) ([Execution boundaries](#execution-boundaries))
- [Accounts, quota and recovery](#accounts-quota-and-recovery) ([Moving a role to another provider](#moving-a-role-to-another-provider))
- [Handoff](#handoff)
- [Context pressure](#context-pressure)
- [Console](#console)
- [Analysis](#analysis) ([Sizing a firm from its resource history](#sizing-a-firm-from-its-resource-history))
- [Firm inventory, export and deletion](#firm-inventory-export-and-deletion) ([Moving a stopped firm](#moving-a-stopped-firm))
- [Inspecting a firm without providers](#inspecting-a-firm-without-providers)
- [Changing the schema](#changing-the-schema)
- [Experimental AGY configuration](#experimental-agy-configuration)

## Firm configuration

From the repository root, create `firms/YYYY-MM-DD_name/mandate.md` and two
configuration files. The `firms/` tree holds local runs and is ignored by Git.
Each independent firm gets a new identity; restart its existing directory to resume.
These three inputs must be regular UTF-8 files, at most 1 MiB each.

`firm.toml`:

```toml
max_active = 6
founder_profile = "codex"

[profiles.codex]
provider = "codex"
model = "gpt-6.1-terra"
effort = "low"
accounts = ["codex-personal"]
context_window = 256000
context_advisory_fraction = 0.60
handoff_reserve = 10000

[accounts.codex-personal]
provider = "codex"
max_active = 6
min_fresh_fraction = 0.1
```

`sandbox.toml`, with an optional `[mac]` table naming an enrolled Mac image (see
the [Mac station guide](mac-station.md)):

```toml
[firm]
id = "2026-09-09_demo"
cpus = 8
memory_gib = 16

[network]
egress = "observe"
allow_hosts = []
```

Network egress defaults to `"observe"`: all public HTTP/HTTPS hosts are allowed,
private/loopback/LAN ranges stay blocked, and per-role traffic is logged. The stricter
opt-in `"enforce"` limits hosts to the baseline, `allow_hosts` and owner grants.
Observe is the default because the baseline already includes GitHub, PyPI, npm and
Docker Hub, which can receive data, so hostname allowlisting offers little protection
while blocking legitimate sites. See [network access](linux-vm.md#network-access-and-cutoff).

Each profile names its provider, model, effort and allowed accounts. Optional
`alternates = ["another_profile"]` join selection for fresh conversations, which go to the
provider, and then the account, holding the fewest conversations per slot; only the profile
and its direct alternates participate. Each account is one subscription login
(see [provider credentials](#provider-credentials)) with a positive `max_active` slot limit.
The firm's own `max_active` must also allow the combined capacity — for two providers with
six account slots each, set the firm to 12 and each account to 6. Slots count role
activations only: isolated hiring-level and summary runs take none, so a full roster never
holds up a role's correspondence context or a hire's assessment. At most four isolated runs
execute at once across the firm, and they still respect account holds.

Editing the configuration applies new execution settings to fresh conversations. A retained
conversation keeps its selected provider, account and captured settings, and runs whatever
its account's slot limit now says; only a hold stops it. Lowering a limit therefore moves new
conversations elsewhere while the ones already there finish. Only context-policy keys are
re-applied to a retained conversation, and only when provider, model and effort still match.

### Role guidance

Standing instructions contain workplace physics, good-worker guidance, selected scope and function guides,
and limits last. The founder gets `firm-leader`; other roles with non-retired direct reports get
`team-leader`. With staffing enabled, one isolated assessment chooses any pending level and guidance
independently, using catalog descriptions rather than guide bodies. Functions and the two non-hierarchical
scopes are selected at initialization, hire and mandate revision. A first work period waits while guidance
is pending when a selector is available; three failures default to the previous selection and notify the
owner. Later work periods reuse guidance without waiting for reassessment.
If staffing is disabled or no isolated runner is available, pending guidance defaults without a chooser
attempt or owner notice; the reason appears in guidance state and history. Reassessment then requires a
mandate revision or `firm guidance --automatic` once a selector is available.

With `staffing = false`, no chooser runs. Only org-chart scopes apply unless the owner sets guidance.
The owner can set exactly a selection, including no guides, or restore automatic behavior:

```sh
firm guidance DIR EMPLOYEE_ID --set --scope specialist-adviser --function legal --request-id R
firm guidance DIR EMPLOYEE_ID --set --request-id R2
firm guidance DIR EMPLOYEE_ID --automatic --request-id R3
```

Repeat `--function` for multiple functions. An owner-set scope overrides the org chart, and persists across
mandate revisions until `--automatic`, which clears the stored scope and functions. Only the org-chart scope
applies until a new automatic assessment succeeds; a failed assessment cannot restore the cleared override.
The console and `firm analyze DIR --section readiness --json` show
state, effective scope and functions, scope source and reason. `guidance_pending` identifies a first-period
wait. Changes do not reset the session or change its model; retained native sessions receive one short
change notice. Prompt resource edits take effect only after restarting the host.

### Hiring levels

`[staffing]` configures the [hiring-level chooser](../design/runtime.md#hiring-levels).
Omitting `[staffing]` enables the chooser automatically. With the Codex configuration
above, Terra at medium effort assesses each hire and selects its effort and model class. The
generated profiles are `staffing-low`, `staffing-medium`, `staffing-high` and
`staffing-chooser`, using the founder's accounts and context policy; alternate routes take
suffixes `-1`, `-2` and so on. If the founder profile lists `alternates`, default staffing
generates matching class and chooser routes for those providers too.

Codex uses Terra (`gpt-6.1-terra`), Sol (`gpt-6.2-sol`) and Astra (`gpt-6.2-astra`) for low,
medium and high; Claude uses Sonnet (`sonnet`), Opus (`opus`) and Fable (`fable`); AGY uses
Hydrogen (`gemini-4-hydrogen`) for low and Neon (`gemini-4-neon`) for medium and high.
Initialization saves the expanded settings in the firm's database. The generated Codex
high-class profile uses medium effort, and the AGY high-class profile is Neon at high effort.
A hire's chosen effort still overrides its profile default.

Explicit profiles, `[summary]`, and `[llm]` may also use family or class aliases in place
of versioned model IDs: Codex resolves `terra`/`sol`/`astra` and `low`/`medium`/`high` to
`gpt-6.1-terra`/`gpt-6.2-sol`/`gpt-6.2-astra`; AGY resolves `hydrogen`/`neon`/`carbon`/`argon` to
`gemini-4-hydrogen`/`gemini-4-neon`/`gemini-4-carbon`/`gemini-4-argon` and `low`/`medium`/`high` to
`gemini-4-hydrogen`/`gemini-4-neon`/`gemini-4-neon`; Claude
resolves `low`/`medium`/`high` to `sonnet`/`opus`/`fable` (which the Claude CLI routes natively).
New Linux VMs install Codex CLI 0.170.0, Claude Code 2.1.327, and AGY CLI 1.5.11. Model
availability still depends on the configured account. See the [OpenAI model guide](https://learn.chatgpt.com/docs/models).

To choose explicitly instead:

```toml
[staffing]
profile = "chooser_codex"

[staffing.classes]
high = "game_high"
medium = "game_medium"
low = "game_low"

[profiles.chooser_codex]
provider = "codex"
model = "gpt-6.1-terra"
effort = "medium"
accounts = ["codex-personal"]
alternates = ["chooser_claude"]
```

The class profiles and accounts named here must also be configured, and every class can name
its own alternates. With staffing enabled, `founder_profile` is optional and defaults to the
high class at high effort; an explicit founder profile keeps its configured model and effort.
`default_profile` does not assign hires.

For fixed-profile hiring, set `staffing = false` at the top level, **before any TOML tables**.
Only this explicit opt-out disables assessment; hires then take `default_profile`, or
`founder_profile` when no default is given. Note that [correspondence summaries](#correspondence-summaries) (`[summary.<provider>]`) and [LLM CLIs](#llm-clis) (`[llm.<provider>]`) have their own default model settings; if your account only exposes a single model, set `model` in those tables as well.

## Provider credentials

Firms run on your personal Claude and Codex subscriptions. Configure one named account per
subscription — several per provider is fine — and give each account its own login to that
subscription, separate from the one your everyday CLI uses. A shared login shares one
refresh token: whichever side renews first can sign the other out, so a firm would break
your CLI session or be broken by it.

Save each account's login with `firm save-credentials <account> --provider claude|codex`.
It validates credentials from stdin (or a paste ended with Ctrl-D) and installs them at
`~/.config/firm-runtime/credentials/<account>.json`, mode `0600` in a mode-`0700` directory,
outside the repository and firm directories. Accounts without `auth_file` use that path;
initialization and `firm configure` record it.

When a provider refuses an account with a structured error Firm recognizes (for Codex,
also its own terminal refusal notice, `workspace routing discovery unauthorized (401)`,
recorded as the code `unauthorized`), or a saved
login can no longer be read or renewed, Firm pauses that account with an `auth` incident
and records the cause on it: the provider's own code, or Firm's credential code such as
`credential_refresh_rejected`. The notice carries the cause known when the incident
opened. `firm accounts`, the console card and guided `firm start` show the incident's
current cause, with the same recovery advice.

* Most causes are repaired by signing in again with
  `firm login ACCOUNT --provider PROVIDER`. The notice and the console print the exact
  command, including `--auth-file PATH` for an account with a custom `auth_file`.
* Claude's `oauth_org_not_allowed` means the account's organization does not allow
  subscription access, and `account_on_hold` means the provider has put the account on
  hold. Signing in again to the same account repairs neither. The organization's
  administrator or the provider has to act, or you sign in with a different provider
  account.

Then resume the account with **Resume work** on its console card or
`firm clear-hold DIR INCIDENT_ID`. Resuming is your decision and tests nothing by itself;
saving credentials never resumes an account. The account's next work period is the test,
over the same guest path every role uses. If the provider refuses the account again with
a recognized error, the pause returns as a new incident with the current cause, and no
role attempt is spent. A refusal Firm cannot classify is not an account pause: it uses the
role's bounded retries and can end as a role hold. AGY reports provider-side failures
only as prose, so a refused AGY login takes that route unless the saved login has also
expired.

For an initialized firm, guided `firm start` walks through this for every account a
profile routes to. It signs in where a saved login is unusable, explains each account
under an authentication hold, asks before signing in when the cause says that will not
help, and asks whether to resume. `server_error` uses Firm's bounded transient retry budget.

An explicit absolute `auth_file` (`~` is expanded) overrides the default. Pointing it at a
CLI's own login, such as `~/.codex/auth.json` or an export of Claude Code's Keychain item,
works but shares that login's refresh token as described above. Firm makes a missing
directory for it owner-only, and refuses to save into one that is a link or that other
users can write, since they could replace the credential.

### Provider differences

Host paths below are relative to `~/.config/firm-runtime/credentials/` unless
`auth_file` overrides them. Model defaults are written as model / effort;
class entries are ordered low, medium, high. Quota and context depend on provider reports.

| Difference | [Codex](#codex) | [Claude](#claude) | [AGY](#experimental-agy-configuration) |
| --- | --- | --- | --- |
| Sign-in | `firm login ACCOUNT --provider codex`: browser login | `firm login ACCOUNT --provider claude`: `setup-token` | `firm login ACCOUNT --provider agy`: native `agy acp --login` |
| Host credentials | `ACCOUNT.json` | `ACCOUNT.json` | `ACCOUNT-agy/home/.gemini/antigravity-cli/antigravity-oauth-token` |
| VM credentials | OAuth access bundle, blank refresh token; or static API key | Setup token as-is; or OAuth access bundle without refresh token | Access-only token file, blank refresh token |
| [Renewal](#renewal) | Host OAuth exchange within 10 min of expiry; API keys static | Repeat setup-token sign-in; OAuth JSON uses host exchange within 10 min | Host `agy models` below 50 min; macOS Keychain sandbox |
| [Model classes](#firm-configuration): low, medium, high | `gpt-6.1-terra` / high; `gpt-6.2-sol` / high; `gpt-6.2-astra` / medium | `sonnet` / high; `opus` / high; `fable` / high | `gemini-4-hydrogen` / medium; `gemini-4-neon` / medium; `gemini-4-neon` / high |
| Chooser / [summary](#correspondence-summaries) default | `gpt-6.1-terra` / medium | `sonnet` / medium | `gemini-4-hydrogen` / low (chooser), medium (summary) |
| [LLM CLI](#llm-clis) default | `gpt-6.2-sol` / medium | `opus` / medium | `gemini-4-neon` / medium |
| Accepted efforts | low, medium, high, xhigh, max, ultra | low, medium, high, xhigh, max | low, medium, high; Firm `xhigh` → `gemini-4-carbon-high` |
| Resume / retained conversation | `exec resume`; private `sessions` tree | `--resume`; private `projects` tree | `--conversation`; private HOME and checked conversation DB |
| [Web search](installation.md#4-default-firewall-web-search-and-network-egress) | Provider-side `web_search` | Provider-side `WebSearch` | Provider-side `search_web` for roles and CLIs |
| Image generation | Native `image_gen` (`gpt-image-2`) for roles and CLIs | None natively; use `codex` / `agy` CLI when configured | Native `generate_image` for roles and CLIs |
| [Page fetch](linux-vm.md#network-access-and-cutoff) | Shell `curl` through firewall | `WebFetch` through firewall | Shell `curl` through firewall; native page fetch denied |
| [Quota](#accounts-quota-and-recovery) / [context](#context-pressure) | Quota polling/stream; context from rollout | Quota stream (OAuth JSON also polling); context from stream | Quota unavailable; context from stream |
| [Provider network hosts](linux-vm.md#network-access-and-cutoff) | `*.openai.com`, `chatgpt.com`, `*.chatgpt.com` | `*.anthropic.com`, `*.claude.com` | `www.googleapis.com`, `daily-cloudcode-pa.googleapis.com` |
| Status | Supported | Supported | Experimental subscription provider |

### Claude

The guided first sign-in uses `claude setup-token` in an isolated configuration and
saves the captured token in Firm's owner-only credential store; see
[installation](installation.md#provider-sign-in-and-model-defaults). A manually
configured Claude Code OAuth JSON is an advanced alternative; do not point Firm at
your everyday CLI's Keychain item unless you intend to share that login and refresh
token. With the setup token, a role's run holds the token, so `firm accounts` and
`firm check` warn about every account saved this way.

Repeat under another account name for each additional subscription, and again when a token
expires. **System → Accounts and capacity** may report subscription readings unavailable for
these tokens; execution does not depend on it.

```toml
[accounts.claude-personal]
provider = "claude"
max_active = 1

[profiles.claude-heavy]
provider = "claude"
model = "opus"
effort = "high"
accounts = ["claude-personal"]
alternates = []
```

`opus` is a Claude Code model alias; the CLI resolves it to the current Opus model. Claude
profiles accept `low`, `medium`, `high`, `xhigh` and `max` effort; Codex profiles accept
those plus `ultra`. Effort is validated per provider, so a value valid for one is not
necessarily valid for the other. The hiring chooser assigns from a narrower set — `low`,
`medium`, `high`, `xhigh`.

At launch, depending on the saved credential's kind, either a one-line token is injected as
`CLAUDE_CODE_OAUTH_TOKEN` or exported credentials JSON is copied into the run's temporary
Claude configuration directory. Only the provider conversation's `projects` transcript tree
persists in the private role home.

References: [Claude Code authentication](https://code.claude.com/docs/en/authentication),
[CLI options](https://code.claude.com/docs/en/cli-reference),
[model configuration](https://code.claude.com/docs/en/model-config).

### Codex

Follow the [guided provider sign-in](installation.md#provider-sign-in-and-model-defaults) to save a dedicated login,
separate from `~/.codex`. Firm renews that saved login from then on.

In the browser, choose the subscription for this account; repeat under another account name
for each additional one. `codex login --with-api-key` in the same steps saves an API key
instead.

```toml
[accounts.codex-personal]
provider = "codex"
max_active = 6
```

### Renewal

Firm owns renewal for each configured OAuth credential file. Before a token is within ten
minutes of expiry, a role's credential request renews it under an account-file lock and
atomically saves the complete token bundle with private permissions. Other Firm hosts using
that file share the lock, and role execution stays concurrent.

Role and summary invocations on the Linux VM receive access credentials only, never the
refresh token. A guest
supervisor updates the private credential file every 30 seconds. Claude uses a JSON credential
file; Codex requires an empty `refresh_token` field in its JSON schema. Explicit raw Claude
tokens and Codex API keys are static credentials with no OAuth renewal.

The `/credentials` endpoint accepts only a live activation token or a started, unexpired
summary token. It resolves the account from the existing binding, never a caller-supplied
account or path, and rechecks authorization after renewal. Responses are not cached.

Expired or revoked refresh credentials create an account authentication hold with the code
`credential_refresh_rejected`; temporary transport failures preserve the last access token.
Sign in again, then resume the account — replacing credentials does not resume it by
itself. Guided sign-in saves the replacement and asks whether to resume; local
validation never clears a hold. The console displays other blockers and the required
owner action.

Only Firm participants honor the account-file lock. Changes made by another CLI are reread
before persistence or after a failed renewal, but unrelated programs using cloned logins
cannot be made mutually exclusive by Firm's lock. A dedicated login avoids that race. The
coordinator does not silently switch accounts or read arbitrary desktop logins.

### Correspondence summaries

Summaries have their own provider settings and do not reuse the calling role's model. Defaults
are Codex `gpt-6.1-terra`, Claude `sonnet`, and AGY `gemini-4-hydrogen`, at medium effort:

```toml
[summary.codex]
model = "gpt-6.1-terra"
effort = "medium"

[summary.claude]
model = "sonnet"
effort = "medium"
```

A summary uses the authenticated caller's retained provider and account, and takes none of that
account's slots. With all four firm-wide isolated slots already busy, or the account held, it
returns an unavailable result rather than switching providers. Its
foreground process receives no MCP server, activation token, workspace or drive.
The four slots reuse dedicated Linux accounts without Docker. Each call gets private
temporary files and IPC, a read-only guest filesystem except its own home and run state,
and a complete wipe before reuse. Unconfirmed process exit or cleanup keeps that slot
unavailable until reconciliation confirms cleanup; other slots remain usable.

An unavailable summary or hiring-level assessment returns a short reason. Pre-reservation
refusals (`busy`, `input_limit`, and unconfigured `provider_unavailable`)
return before inserting a `summary_runs` row, whereas runs that reserved a slot record
their terminal reason in `summary_runs.reason`, such as `timeout`, `output_limit`,
`empty_summary` or `host_restart`.
`output_limit` means a chooser answer exceeded 16 KiB or the provider stream exceeded 256 KiB.
Thread summaries are limited to 16 KiB of text. A longer summary is cut to fit and
ends with the line `[THIS SUMMARY WAS CUT OFF at 16 KiB; the rest was not delivered.]`.
Reported output tokens are recorded as usage. When the
provider turn itself fails, the reason is the provider's failure kind — `process_exit`,
`result_error`, `turn_failed`, `invalid_output`, `activation_gate` or `launcher_setup` — and
`provider_error` only when there is none. For `process_exit`, read the guest log with
`firm-sandbox --config SANDBOX_TOML ps` to find its `s-slot-N` account, then
`firm-sandbox --config SANDBOX_TOML logs s-slot-N --run-id RUN_ID`.

### LLM CLIs

Every role whose firm configures provider accounts receives non-interactive `claude` (`-p`),
`codex` (`exec`) and `agy` (`-p`) wrappers on its Linux `PATH` whenever accounts exist for
those providers. A role calls them from its shell to run focused sub-loops, inspect large
trees, script workflows, or get a fresh-context review without adding noisy intermediate work
to its own conversation. LLM CLIs have their own model and default effort settings,
independent of the role's and of summaries (callers may pass `--effort`, but `--model` and
`--mcp-config` are rejected). These are the defaults, which apply even when the tables are
absent:

```toml
[llm]
enabled = true
max_concurrent = 2          # per role
timeout_seconds = 1800

[llm.codex]
model = "gpt-6.2-sol"
effort = "medium"

[llm.claude]
model = "opus"
effort = "medium"

[llm.agy]
model = "gemini-4-neon"
effort = "medium"
```

Roles can invoke any configured provider regardless of their own provider (cross-provider calls
are allowed). One active CLI call on the role's own bound account borrows the caller's slot;
additional concurrent calls on that account, or calls to other providers/accounts, take a free
account slot or are refused at once (`capacity`), and calls beyond `max_concurrent` are refused
as `busy`. Account and profile holds apply as they do to roles. The host renews the account's
credential before it grants a call: a login refused there pauses the account, and a
configuration error there, or on AGY a CLI model the host cannot map, refuses the call as
`configuration` and pauses nothing; Operations tells you once per model and code so you can
correct `[llm.<provider>]`. A failure the CLI reports from inside the VM (an invalid model,
failed CLI setup, a refused login or a spent allowance) refuses only that call, as
`configuration`, `authentication` or `provider_failure`. `configuration` prints "`<provider>` CLI settings were
rejected; continue directly or try another configured CLI"; `provider_failure` prints
"`<provider>` credentials are currently unavailable; try again later, continue directly or try
another configured CLI" and exits 75; `authentication` (a login the provider refused) prints
"the provider refused the `<provider>` login; retrying will not help; continue directly or try
another configured CLI" and returns the CLI's own exit status. Any other CLI failure settles the call with the
provider's failure kind (`process_exit`, `turn_failed`, `result_error`, `launcher_setup`, ...)
as its stored reason and returns the CLI's own exit status. The role sees no code: a CLI that
exits before any turn prints "`<provider>` stopped before answering; check the command's
arguments, then retry or continue directly", a failed sandbox preparation prints "`<provider>`
CLI could not be prepared in this sandbox; continue directly or try another configured CLI",
and the rest print "`<provider>` did not complete the call; try again later, continue directly
or try another configured CLI". That report comes from the role's own account, so the
host derives no account hold, allowance reading or owner notice from it. The `claude` wrapper
puts the caller's prompt after a single `--`, after all options, so the variadic `--tools` and
`--mcp-config` never read it as a value; each caller option takes one value (comma-separated
lists, not space-separated). The `codex` wrapper drops caller copies of the flags it adds
itself. Each wrapper strips
`FIRM_*`, `CLAUDECODE`, `CLAUDE_CODE_*`, `GH_TOKEN`, `GITHUB_TOKEN`, and raw API key environment variables, sets
`FIRM_LLM_CHILD=1` so a nested wrapper call refuses to start, stages credentials only
transiently on `/run` during the live lease, persists transcripts under
`<sessions_dir>/cli/<provider>`, writes only the answer to `stdout`, and prints the
session ID and waiting-mail cues to `stderr`. These are guardrails against accidents, not a
boundary: the wrapper runs as the role's own account, and a role can run the provider binaries
itself or call the broker with its own token. The host checks the caller, `max_concurrent`,
account holds and free slots, chooses the account whose credential is issued, and renews it
only while the call's lease is live. The wrapper stops the CLI process at the timeout and the
host closes the lease; the end of the work period stops both. `firm analyze` attributes CLI
calls to the calling role, with tokens counted apart from the role's own, from the usage the
wrapper reports.
Changes applied with `firm configure` affect later calls.
[`tools/acceptance/llm_cli.py`](../tools/acceptance/llm_cli.py) checks this live.

## GitHub

Roles can work in repositories of a GitHub organization through a GitHub App that
`firm init` or `firm configure` registers. The runtime keeps the App's private key on the
host and mints one-hour installation tokens, each limited to the repositories a role is
granted and to contents, pull requests and issues. A firm may also let its roles create
private repositories. Nothing a role holds can delete or reconfigure a repository, change
its visibility or edit workflows. The [runtime design](../design/runtime.md#github-access-github)
explains the boundary.

GitHub is off by default: a firm without `[github]` gives roles no credential helper, and
the repository tools answer `github_not_configured`. A firm that names an organization gets
repositories on request with it: `auto_create` defaults to true, and `auto_create = false`
withholds creation, so a role that wants a repository asks you for it.

### Organization settings

Once per organization, in its settings: require two-factor authentication; under Member
privileges set base permissions to *No permission*, allow repository creation for members
and GitHub Apps, restrict visibility changes to owners, turn off deletion and transfer, and
stop members inviting outside collaborators. None of these binds an organization owner, and
the runtime does not change them.

With the GitHub CLI logged in as an organization owner (add the scope with
`gh auth refresh -h github.com -s admin:org` if fields read `null`), check them:

```sh
gh api /orgs/<organization> --jq '{members_can_create_repositories, default_repository_permission, members_can_change_repo_visibility, members_can_delete_repositories, members_can_invite_outside_collaborators, two_factor_requirement_enabled}'
```

and set all but two-factor authentication, which only the web settings change:

```sh
gh api -X PATCH /orgs/<organization> -F members_can_create_repositories=true -f default_repository_permission=none -F members_can_change_repo_visibility=false -F members_can_delete_repositories=false -F members_can_invite_outside_collaborators=false
```

Whether the deletion setting also binds the App is unverified; if it does, a repository
GitHub wrongly created public cannot be deleted by the runtime, which logs an error.

Roles decide their own branching and review practice. On the Free plan, branch protection
and rulesets do not apply to private repositories anyway, so a role with write access can
push or force-push the default branch; constraining that would need GitHub Team and a
ruleset on the default branch.

### Configuration

```toml
[github]
organization = "example-org"
auto_create = false       # withhold repositories on request; default true
max_repositories = 20     # per firm; default 20

[[github.grants]]         # optional: existing repositories
repo = "example-org/website"
address = "founder"
access = "write"          # or "read"
```

A grant covers the address and every role under it; where grants overlap, the widest
access wins. Repositories must belong to `organization`. `firm init` and `firm configure`
look up the App's installation on the organization and its bot account, and mint a probe
token over every granted repository, so a missing installation or an ungranted repository
fails the command and changes nothing. `firm configure` applies grant changes to running
roles: the next request sees them, and the running host revokes tokens a role is no longer
granted on its next tick. A role whose work period started before `[github]` existed gets
its credential helper in its next work period.

### Registering the App

The App belongs to the host and the organization, not the firm: its key is
`~/.config/firm-runtime/credentials/github-<organization>.pem` and its ID and slug are in
`github-<organization>.json` beside it, both mode `0600`. When `firm init` or
`firm configure` meets `[github]` and no App is saved for the organization, it registers
one first, and needs a terminal:

1. It opens the browser on a local page that sends GitHub the App's manifest: name
   `<organization>-roles`, private, webhook inactive, and permissions Administration,
   Contents, Pull requests and Issues at write. Choose **Create GitHub App**.
2. GitHub returns to the local page; the runtime saves the key, ID and slug and discards
   the client and webhook secrets.
3. It opens the App's installation page. Install it on the organization with
   **All repositories**; the command waits up to ten minutes for the installation, then
   continues.

Later firms of the same organization reuse the App. After a lost key, delete both files,
run `firm configure` to register a new App, and delete the old App on GitHub
(organization settings → Developer settings → GitHub Apps).

### Repositories on request

Roles get repositories two ways. Both answer at once when the firm's own policy allows
it, and otherwise open a [request to you](#owner-requests).

A role's `create_repository` tool, with a name and purpose, creates the private repository
`<firm-id>-<name>` with a README and grants the role write access, when `auto_create = true`
and the firm has fewer than `max_repositories`. The runtime reads the repository back and
deletes it if it is not private. With creation off or the cap reached, the tool answers
`pending` with cause `github_auto_create_off` or `github_limit_reached`, and the request
names the repository the role wanted; granting it creates that repository for the role,
past the setting and the cap, since you decided. A name the firm already used, or that
GitHub refuses, is `github_name_taken`.

A role's `request_access` tool with kind `github_repository` and an
`organization/repository` gives it write access at once to a repository its firm created,
one you granted it, or one `firm.toml` grants its address write on. Any other repository
of the organization that the App's installation can reach opens a request with cause
`github_not_this_firm`; granting it gives that role write. A repository outside the
organization, or one the installation cannot reach, is refused `access_resource_invalid`:
add it under the installation's repository access first. Granted answers are immediate;
git and `gh` work in the repository at once. Operations mails you, for information, when
a repository is created. **System → History → GitHub** lists created repositories and
requested access.

```sh
uv run firm github revoke firms/2026-09-09_demo example-org/2026-09-09_demo-app --address founder/web
```

withdraws the repository from that role and the roles under it, or from every role without
`--address`, and withdraws their open requests for it. The revocation lasts until you lift
it: the running host revokes the tokens on its next tick, and a role asking again opens a
request with cause `github_owner_revoked` rather than retrying. Give the access back with

```sh
uv run firm github grant firms/2026-09-09_demo example-org/2026-09-09_demo-app --address founder/web
```

which clears that address's own revocation and grants it write access; without
`--address` it clears every revocation of the repository and the grants the roles already
had apply again. A wider revocation covering the address, the firm-wide one or one on a
parent address, is never lifted for one role, since that would give write back to every
other role it holds, asked or not: the command refuses and names it, and you lift that
one first with `firm github grant` naming its address, or none for every role. Granting a
`github_owner_revoked` request with `firm requests grant` acts on the asking role's
address by the same rule, and the request stays pending until you lift the wider
revocation, which answers it. `grant` takes any repository of the organization the
installation can reach, so it also hands a role a repository the firm did not create. Both
commands print the addresses they changed and the requests they answered, and the console
lists current revocations. `revoke` acts on repositories the firm created or you granted;
a `firm.toml` grant of the same repository is your own standing decision and keeps
working, so remove it there and run `firm configure` if you want it gone. The runtime
never deletes a repository apart from the public-repository check; `firm delete` and
`firm discard-vms` leave GitHub untouched. The App key holds Administration: anyone with
the key could delete the organization's repositories or change their visibility, so keep
it only on this host.

### What roles get

A firm with `[github]` gives each role's run a credential helper. On the Linux VM, plain
`git` over `https://github.com/...` and `gh` fetch tokens from the runtime's
`/github/token` endpoint with the activation token; nothing is stored in the role's home.
Git asks per repository. `gh` uses the repository named by `-R`/`--repo` or `GH_REPO`, else
the checkout's `origin`, and otherwise read access to all the role's repositories. A
refused repository stops git or `gh` with a message naming it. Rootless Docker containers
and the Mac get no GitHub credentials: roles clone and push in their Linux account.

Pushes, pull requests and comments appear as the App's bot. Commits name the role's
address as author and committer with the bot's noreply email, so GitHub links them to the
bot. They are unsigned.

The endpoint accepts only a running activation's token, never a summary token. Tokens are
reused until ten minutes before expiry and revoked when their activation ends. Every mint
and refusal is recorded as a `github.token_minted` or `github.token_refused` analysis event
with repositories, access and expiry, never the token; repository requests are the
`github.repository_created`, `github.access_granted` and `github.request_refused` events.

### Revoking access

| Action | Effect |
| --- | --- |
| Remove a grant, `firm configure` | Next request refused; cached tokens revoked |
| `firm github revoke` | Requested access stops; asking again is a request to you; cached tokens revoked |
| `firm github grant` | Lifts every revocation; with `--address`, lifts that role's own, grants it write access and answers its request; refuses under a wider one |
| Stop the role or the firm | Its tokens revoked when the activation ends |
| Network cutoff | Guests lose egress; tokens already issued stay valid elsewhere until revoked or expired |
| Remove a repository from the installation | No token works on it |
| Suspend the installation (organization settings → GitHub Apps → Configure) | Every token and new mint fails |
| Rotate the key (App settings → Private keys) | Generate the new key, replace `github-<organization>.pem` with it (mode `0600`), then delete the old one |

The running host also revokes every token it issued when it exits. Tokens live only in its
memory, so after a host crash those already issued stay valid until they expire, within an
hour. Deleting the private key may not invalidate tokens already issued; revoke or suspend
as well.

A Linux VM keeps the tools it was created with, so GitHub access needs a firm created
after GitHub support was added.

## Owner requests

A role that needs something only you can give asks through the tool that would have used
it, and the tool answers `pending` with the request's id and a cause instead of refusing:
a network host the firm has not allowed, a GitHub repository the firm did not create or
you revoked, a repository when creation is off or the cap is reached, or the Mac while it
is not enrolled, a desktop awaits your verified cleanup or no desktop account is ready. A
refusal the role can act on — bad input, a name in use, a service down, a Mac that is
busy or full — stays a refusal. The role is told to take up other work or finish
normally to pause with working memory intact, because the answer arrives as mail that
wakes it. Each role holds one open request
per resource; asking again returns it, and another role asking for the same thing gets
its own, so one decision answers everyone waiting. What you declined stays declined: a
later request for the same thing is refused `access_denied` with your reason, so decline
with the reason the role should read. The Mac is the exception, since its state changes:
a Mac denial answers the one role that asked, and its next attempt asks afresh.

You learn about a request three ways. **Overview → Needs your decision** shows every
pending request and unresolved account or profile incident with no end time. The Overview
badge and browser tab title count these decisions; pending owner mail has its own Inbox
count. `firm analyze --section inbox` lists `pending_requests` beside your waiting mail,
and `--section readiness` reports the asking role as blocked with `owner_request_pending`
and `actionable_by: owner_or_manager`. While the firm runs, the host also posts a macOS
notification when a request opens and when mail for you arrives, at most one per role
every ten minutes; `[owner] notifications = false` in `firm.toml` turns that off. Nothing
reaches you by email or outside this Mac.

Decide from the CLI:

```sh
uv run firm requests firms/2026-09-09_demo
uv run firm requests firms/2026-09-09_demo grant q3
uv run firm requests firms/2026-09-09_demo deny q3 --reason "Use the registry mirror instead"
```

The listing shows pending requests first, each with its kind, resource, cause and the
role's purpose, then recent decisions; repositories the firm created or granted on request
appear as granted, so `firm requests` is one history of what roles were given. A grant
does what the kind needs — allows the host, creates the repository or grants write on it,
tells the roles the Mac is ready — and mails each answered role with a wake, so it resumes
on the next admission cycle. Every decision, from `firm requests` or a kind's own command,
prints the same shape: the `resource`, the `status` it recorded, and the request ids it
`answered` or `withdrawn`, plus what the kind adds (the granted hosts; the addresses a
repository was cleared or granted for). GitHub requests are also answered by
`firm github grant` and `revoke` ([repositories on request](#repositories-on-request)).
A Mac request is answered by your grant once the Mac is ready
([Mac station guide](mac-station.md#the-mac-lease)); the runtime also answers the ones
waiting on recovery itself, when it notices the recovery of a lease it recorded as failed.
Requests are the `request.opened`, `request.granted`, `request.denied` and
`request.withdrawn` analysis events.

### Network hosts

With `[network] egress = "enforce"` in `sandbox.toml`, a firm's VMs reach only named
hosts: a built-in baseline (which `tooling_hosts = false` narrows to provider APIs),
`[network] allow_hosts`, and what you grant while the firm runs. Under the default
`egress = "observe"`, all public HTTP/HTTPS hosts are allowed (while private, loopback,
and LAN ranges stay blocked) and `network_host` requests return `granted` at once. How
the proxy and filter work, and `firm network status|on|off`, are in the
[Linux VM guide](linux-vm.md#network-access-and-cutoff). Under `"enforce"`, a role that
finds a host refused asks for it with `request_access`, kind `network_host`, naming the
host and what it is for; a host already allowed answers `granted` at once.

```sh
uv run firm network firms/2026-09-09_demo allow api.example.com
uv run firm network firms/2026-09-09_demo revoke api.example.com
```

A grant writes the whole granted set to the running VMs before it is recorded and answers
every pending request the host covers: a `*.example.com` grant answers requests for its
subdomains, and a `*.example.com` denial declines them. `allow` grants a host nobody asked
for yet; `revoke` takes a granted host away at once and withdraws the requests that asked
for it. Grants hold until revoked and are pushed to the sandbox again at every
`firm start`, so a restarted firm keeps them. `firm network status` lists the granted
hosts, and `--section network` shows the allowlist with each host's source, the pending
requests, and the proxy's record of requests by role and host.

## Start and stop

The shortest path is to install Firm and run `firm start`; the wizard creates or resumes
a firm and handles its first login. See [installation](installation.md). For a manually
prepared or existing firm, the explicit developer workflow remains:

```sh
uv sync --all-packages
uv run firm check firms/2026-09-09_demo
uv run firm init firms/2026-09-09_demo --firm-id 2026-09-09_demo \
  --mandate firms/2026-09-09_demo/mandate.md --config firms/2026-09-09_demo/firm.toml
uv run firm start firms/2026-09-09_demo --sandbox-config firms/2026-09-09_demo/sandbox.toml
```

`firm check DIRECTORY` is safe to run before `init` or against an existing firm. It reads
`mandate.md`, `firm.toml`, `sandbox.toml`, and an existing database through a query-only SQLite
connection. It checks that the file identities agree, `limactl` is on `PATH`, locally configured
provider credentials are private, readable, and well formed, and, before `init`, that loopback
ports 8765 and 8766 are free. `--mcp-port` and `--console-port` check the values intended for
`start`. The bind probes are temporary, so another process can still claim a port after the command
exits. An initialized firm's ports are not probed, because its own running host holds them; a port
conflict on restart is reported by `start`. When the firm directory itself is refused, because it,
its `durable` or its `locks` is open to other users or a link, only that check fails, with the fix:
nothing in the directory is read, and the database, files, credentials and ports are reported as
`skipped` until it passes.
Opening a WAL database may create SQLite's normal `-wal` or `-shm` bookkeeping files; the
query-only connection does not alter logical firm state.

For an initialized firm, credential checks use the saved configuration that `start` uses. A local
`firm.toml` edit is reported as unapplied until it is passed to `firm configure`. Controlled
profiles have no provider credentials, so that capability is reported as `skipped`. The JSON
report uses `good`, `failure`, and `skipped`; any failure makes the command exit nonzero. No VM,
account hold, OAuth renewal, GitHub registration, or provider request is performed. Local
credential validation does not prove that a login or model is accepted remotely.

Use **Results** to read attached files, browse role workspaces and shared deliverables,
preview HTML, Markdown or text, and download files. This does not mount the guest drive
in Finder.
Advanced operators can inspect its connection details with
`firm-sandbox --config PATH data-status` when they need direct SMB access.

`firm start` opens the console and prints its local address, which defaults to
`http://127.0.0.1:8766/`; bookmark it to reconnect. In guided mode it prints the unlock
URL directly, while `firm start DIRECTORY` emits a JSON object containing `url`
(`http://127.0.0.1:8766/`) and `unlock_url` (`http://127.0.0.1:8766/unlock/<key>`).
`reused` says whether it found the firm's host already running, and `request` is `"start"`
when it asked that host to start the stopped firm:

```json
{
  "pid": 12345,
  "mcp_port": 8765,
  "console_port": 8766,
  "url": "http://127.0.0.1:8766/",
  "unlock_url": "http://127.0.0.1:8766/unlock/<key>",
  "reused": false,
  "request": null
}
```

Loopback is reachable by every account on the machine, so the console is not open to whoever
can connect to the port: the unlock URL sets an HttpOnly session cookie holding the firm's
console key, and every other route requires it. The key is `durable/console-key`, created on
first start with mode `0600` and reused afterwards. The console also checks Host and Origin,
refusing DNS-rebinding and cross-origin requests. Its owner actions use the same durable
services as the CLI and are JSON POSTs that must carry the console's exact `Origin` and
`Sec-Fetch-Site: same-origin`; no other marker header is needed. Owners can send and reply to
messages, grant or deny requests, stop or resume the firm, close the stopped host, and
browse, preview or download files under firm workspaces and shared deliverables.

By default, `firm start DIRECTORY` starts a detached host, opens the browser, prints its
console details and returns. That host survives terminal closure and remains available
when the firm is stopped. Repeating the command reconnects to the authenticated console
for the same firm instead of creating a second host. If that firm is stopped, it also asks
the host to start it, the same durable request **Firm → Resume Firm** makes, and returns
once the request is recorded. While a stop is still draining, or VM shutdown after a
failed start is unconfirmed, it refuses, says to wait for `firm status` to show the firm
stopped or to use `firm stop DIRECTORY --force`, and names the console's unlock URL,
where the cause is shown; the browser is not opened for a refusal.

Every start the host makes, its own first start as it launches included, answers that one
durable request, and the start takes it in the transaction that opens it. A `firm stop`
before then cancels the start: nothing boots and no failed start is shown. The console
does not offer **Close host** while a start request waits. Use
`firm start DIRECTORY --foreground`
to keep the host in the terminal for diagnosis; Ctrl-C or SIGTERM requests a drain and
waits for confirmed VM shutdown, then closes the foreground host. Repeated Ctrl-C does not
silently escalate. Choose **Firm → Stop after current work** to drain while keeping its
host available. Use `firm stop DIRECTORY --force` when hard termination is required.

Before admitting activations, startup prepares the workspaces of every active role.
If any workspace preparation fails, startup force-stops the firm, including adopted
runs; this is a firm-wide startup failure, not an isolated role failure.

The console can finish opening while a new VM is still booting. If guest setup fails,
the console remains available and displays the startup cause. A short package-download
retry may recover transient network errors; if setup remains incomplete, Firm keeps the
firm resumable. Use **Firm → Resume Firm** or `firm start DIRECTORY` after the console
confirms VM shutdown. If shutdown
is still in progress, wait for confirmation before trying again.

To close the detached host, stop execution and wait until both firm and VM states are
stopped, then choose **Firm → Close Firm**. The host releases its MCP and console
ports. If a port is occupied during a new host start, choose different `--mcp-port` and
`--console-port` values. The `--no-browser` flag starts or reconnects without opening a
browser.

```sh
uv run firm stop firms/2026-09-09_demo          # drain
uv run firm stop firms/2026-09-09_demo --force  # hard stop
uv run firm status firms/2026-09-09_demo
```

These close admission durably; the running execution host performs and confirms VM shutdown,
then remains available for inspection and resume. A drain releases every Mac lease first and
refuses to finish while any station's release is not verified clean; recover a station with
`firm-sandbox --config PATH mac-recover --station N --confirm-cleanup` or use `--force`. If the host has
crashed, relaunch `firm start` with the same configuration to reconnect and finish a pending
stop before admitting work. Keep the MCP port unchanged across host restarts; existing
invocations retain their original endpoint.

### Execution boundaries

What a drain and a hard stop guarantee is in the
[runtime design](../design/runtime.md#soft-drain-and-hard-stop); how runs are bound to
VM generations, reattached after a host restart and settled is in the
[sandbox design](../design/sandbox.md#roles-on-the-linux-vm). A host unable to verify
engine or process state keeps slots reserved and reports the error instead of
declaring a successful stop.

The default execution inactivity timeout is 1800 seconds; `firm start --timeout` overrides it in
seconds. There is no total activation time limit. New provider output or an authenticated role
tool call resets that role's timer; repeated polling of unchanged logs, console reads and
incoming mail do not. The timer starts at launch and refreshes at the guest's start handshake. A
command producing no observable output or runtime calls for the full interval can time out even
while still computing. Deadlines and observed output fingerprints survive host restart. Owner
hard stop terminates active work regardless of activity.

## Accounts, quota and recovery

Before opening execution and before admitting new work, the host validates local provider
settings and credential readability. Invalid credentials create an account hold before any
activation is reserved; healthy accounts stay eligible. These local checks do not prove remote
login validity or model access — structured provider responses remain authoritative.

Unknown or expired quota readings permit admission unless an explicit shared hold exists. A
recent qualified reading below `min_fresh_fraction` puts that account last for fresh work: it
is used only when nothing else can take the work, so a role with one account runs it to empty.
Retained conversations wait on their account's quota hold instead of silently changing provider.
The owner-supplied observation interface accepts an explicit source and validity period; it does
not scrape provider prose. Structured provider errors supply shared holds and supported retry
times. A provider-reported reset on a refused Claude subscription window times the quota hold;
without an unambiguous reset, the hold remains for owner clearance. A quota hold is on the
account when the allowance is the account's, and on the profile when it is one model's, as
with [AGY](#experimental-agy-configuration). API billing and request-rate
limits are separate from subscription windows and are not assigned a guessed reset.

An account may set `stop_admitting_at` to a fraction from 0 through 1. A streamed subscription
reading at or above that fraction pauses fresh and retained role activations, LLM CLI calls,
summaries and staffing on that account until the latest crossed window resets. The reading
must be no older than five minutes when the pause is created; once created, its hold remains through the reported reset
even after the reading ages. Roles already running finish their turns. The default is unset, which
leaves admission unchanged. Claude's `allowed_warning` status sends one Operations notice per
account, window and reset. Codex rollout windows retain the provider's limit ID; crossing a
reported model-specific Codex bucket pauses the whole account.

```toml
[accounts.claude-personal]
provider = "claude"
auth_file = "/path/to/claude-auth.json"
max_active = 6
stop_admitting_at = 0.9
```

```sh
uv run firm accounts firms/2026-09-09_demo
uv run firm quota firms/2026-09-09_demo codex-personal --remaining-fraction 0.25 \
  --valid-for 300 --source "provider account dashboard"
uv run firm hold firms/2026-09-09_demo account codex-personal --kind quota --until 1789000000
uv run firm configure firms/2026-09-09_demo --config firms/2026-09-09_demo/firm.toml
uv run firm clear-hold firms/2026-09-09_demo INCIDENT_ID
```

`quota` requires either `--remaining-fraction` or `--unknown`, plus `--valid-for` and
`--source`; `--observed-at` defaults to now. `hold` takes a scope of `account` or `profile`
and a `--kind` of `auth`, `config`, `quota` or `outage`, with `--until` omitted when the
incident needs owner intervention rather than expiry.

Shared incidents notify the owner and affected managers through Operations mail, which,
like any mail to you, also posts a macOS notification while the host runs. Repeated
observations do not generate duplicate notices, and an incident keeps the first cause reported
for it. A different kind of hold on the same account or profile replaces the open one, except
that a timed pause never replaces a hold that waits for you: a quota reset cannot end an
authentication hold. Clearing a specific incident does not clear a
newer incident or reset a role's attempt budget. Manager retry releases only an exact isolated
refusal or exhaustion episode and reports when execution remains blocked on a dependency.
During timed backoff, the owner may explicitly run
`firm retry DIR EMPLOYEE --episode EPISODE --request-id ID --immediate`.
This cancels the pending recovery wake and queues an immediate attempt atomically,
while preserving spent attempts, stopped-role state, and shared auth/config/quota holds.
It creates a new recovery revision; repeating the same request ID is idempotent.

On a named account, a transient provider-setup failure before launch consumes one role
attempt and uses the normal retry delay; the fourth failure holds the role with
`attempts_exhausted`. Setup `auth` and `config` failures create account holds without
spending attempts. Without a named account, any setup failure closes admission until
the owner repairs the configuration.

### Moving a role to another provider

Configure the named account and profile, stop the role, wait for confirmed exit, then route
fresh work:

```sh
uv run firm stop-role firms/2026-09-09_demo EMPLOYEE_ID --request-id stop-1
uv run firm status firms/2026-09-09_demo
uv run firm route firms/2026-09-09_demo EMPLOYEE_ID --profile alternate --fresh --request-id route-1
```

This preserves files, mail and previous failure accounting. It starts fresh context; it does not
transfer a provider conversation. `resume-role` reopens a paused role with its retained
conversation instead. Isolated role holds still require an authorized `retry` against the current
recovery episode, and a stopped firm additionally needs an explicit start.
The held-role notice, sent to the role's manager (the owner, for the founder), tells
a non-owner manager to ask the owner to reset the role's retained context if needed
before authorizing retry; for the founder, the notice to the owner names `firm route --fresh`
on the current profile (plus MCP connection details when applicable), which
discards that conversation and resets the role's effort to the profile default.

## Handoff

`handoff` saves notes for fresh working memory. The first successful handoff in a period
wins; another distinct call is refused, and an identical retry must include the same
`clean_up` value. A completed period's `clean_up` requests best-effort disposal shortly
after it ends, while the firm is running (or at the role's next launch, if it is woken
first). The dispatcher attempts one idle role per tick, shared with retirement and
expired temporary appointments. Containers (running ones are stopped first), dangling
images, ordinary build cache and scratch are removed; tagged images and volumes stay.
Returned receipts, including partial cleanup, are logged and record `cleaned_up_at` in SQLite
so cleanup does not repeat across host restarts; exceptions retry after fifteen minutes without preventing the next-launch
fallback. That fallback records `cleanup` in `record.json`. Failed or interrupted
periods do not apply their handoff. Leave cleanup unset when the next period still needs
its state. Design: [Handoff and the next work
period](../design/runtime.md#handoff-and-the-next-work-period).

## Context pressure

Each profile's `context_window`, `context_advisory_fraction` and `handoff_reserve` set its soft
allowance, advisory and handoff gate; none of them changes native model capacity. What each
does, its default and how usage is measured are in the
[runtime design](../design/runtime.md#context-policy); what roles see about themselves and
their reports in the inbox is in [messaging](../design/messaging.md#presentation). Owner
diagnostics are in **Team** role details and **System → History → Model sessions**.

## Console

The console has five destinations, in a left navigation on desktop and a bottom bar on
narrow screens. The browser's Back button returns to the previous destination or file.

| Destination | Contents |
| --- | --- |
| Overview | The first sentence of the founder's mandate (the whole mandate is on Team), current status, Needs your decision, Latest results, From the firm, Team now, and Ask or instruct |
| Inbox | Owner mail by conversation, each read oldest first, with New, Everything and Done views, replies, Mark done and New message; an option includes mail between roles |
| Results | Files attached to messages sent to you, a reader and follow-up composer, and Browse folders for shared deliverables and role workspaces |
| Team | The role tree and search, each role's mandate and status, and details for model, effort, tokens, context and holds |
| System | Health and observation ages, Web access, Accounts and capacity, Diagnostics and History |

Secondary details (identifiers, where a reading came from, standing caveats) sit behind a
small **i** beside the line they belong to: hovering or focusing shows them, and a click or
tap keeps them open so they can be copied. Hovering an age or a time shows its exact date
and time.

Roles often have similar names, so where a role heads a row or card the console shows its
friendly name with its address path beside it in smaller type, or the path alone when the
two are the same. Where a role is only mentioned, in a sentence, a recipient list or a
menu, the console uses its path.

The status headline describes current work, not progress toward the mandate:

| Status Headline | Meaning |
| :--- | :--- |
| **Working** | At least one role work period is admitted or running. |
| **Starting work** | A role is ready, queued for firm capacity, or due a reminder. |
| **Waiting on you** | No work is running/starting and a pending owner decision blocks a role. |
| **Held** | No work is running/starting and an indefinite hold needs owner or manager action. |
| **Waiting until …** | Roles are waiting on a future scheduled reminder or timed hold reset. |
| **Idle, nothing scheduled** | No role has work scheduled (does not automatically mean the mandate is finished; use **Instruct the founder** to send follow-up work). |
| **Not working / Status unknown** | Unrecognized blocker or missing readiness report. |

A decision is a pending [owner request](#owner-requests) of any kind or an unresolved
account or profile incident with no end time. This includes authentication and configuration
holds and indefinite quota or outage holds. Timed holds and pending mail do not count.
The Overview badge and browser tab title count decisions; Inbox separately counts pending
mail to you. A request explains who asked, their stated purpose, why it is waiting and
what approving or declining does. Declining requires a reason.

Incident cards give recovery steps. An authentication card states the recorded cause. For a
rejected or unrenewable login it shows the `firm login` command for that account; for an
organization restriction or a provider account hold it says that signing in again to the
same account will not help, and what will. Credentials never pass through the
browser. For a configuration hold, fix the named entry; for an indefinite quota or outage
hold, resume when ready. Clearing reports **Hold cleared**, then **Work started** once a
work period is admitted on that account; it does not claim sign-in succeeded. If the
provider refuses the account again with a recognized error, a new card appears with the
current cause.

Overview's **From the firm** lists the ten newest new messages, one line each, and says
how many more wait; a line opens that message in the Inbox, where **Reply** and
**Mark done** are. Reading mail changes nothing. **Mark done** sets aside that pending delivery to you; it
does not complete the role's work or decide a request. Sending a reply also marks the
replied-to message done; other messages in the conversation stay new. **Ask or instruct**
sends a new message to the selected role. Runtime notices take no reply; mark them done.

From the CLI, `firm analyze <dir> --section inbox` lists the mail waiting for you with
each `message_id`. `firm reply <dir> <message_id> --body TEXT --request-id ID` answers in
that message's thread and marks it done, as **Reply** does (replying to your own message
marks nothing); `firm done <dir>
<message_id>... --request-id ID` marks messages done without replying, as **Mark done**
does (the result says `dismissed`), and changes nothing unless every one is still new.
`firm send` sends a new message: it answers nothing and marks nothing done.
Failed sends retain the draft and reuse the same in-memory `operation_id` when the
unchanged message is resubmitted in that tab, so the server deduplicates interrupted
sends without creating a second message. Runtime
notices have no Reply action: notices about the same incident are grouped together, and
request notices appear with the decision they refer to. Their status follows the current
incident or request record; the message text stays unchanged.

Every role message states who is asked to act and who is FYI. `send` takes `action`
and `fyi`, and `reply` and `introduce` take `action`; the lists may not overlap, and a
`send` needs at least one recipient. Everyone still receives the message; body mentions
have no scheduling effect. The choice belongs to that one message and is never inherited
from the thread or an earlier message. Receipts label each recipient Action or FYI; a
message that is read shows the reader's own designation and who else was asked to act;
`peek` entries show Action when any unread message in the thread asks the reader to act. Owner notifications are unchanged. In group console replies, select who
should act; none selected means all FYI. `firm send` and `firm reply` support repeatable
`--action-to` or `--fyi`; a `firm reply` without either asks a sole other participant to
act and leaves a group thread all FYI.

When the firm is running with no active work periods and no admissible ordinary work,
an eligible role can receive an `idle_inbox_review` for previously unoffered pending mail.
Each review offers a bounded chronological prefix. Mail already offered does not keep
triggering reviews, even if left pending; a large backlog can take several reviews.
Ordinary admission and role peek record only the thread entries actually returned.
A conservative durable frontier stops at unseen unread gaps, so an out-of-order
ordinary peek may leave some previously shown mail eligible to reappear.
Counts, summaries and new-mail sender notices do not record an offer. The frontier
survives session replacement and restart. Pre-start launch failure restores the reserved
frontier; after the start handshake an offer is consumed under normal recovery rules.
Future scheduled wakes remain scheduled and idle review does not cross them early.

Review useful mail and read or dismiss it without acknowledgment-only replies or repeated
status updates. Reading records receipt, not completion: preserve unfinished commitments
in working memory or handoff notes. An idle snapshot lists only newly offered mail;
`peek` shows the whole inbox. New FYI content can still lead to later reviews.
The runtime status `waiting` count continues to count ordinary scheduling opportunities,
excluding these conditional idle reviews.

Roles send deliverables with `send` or `reply` attachments (up to 10 per message; `introduce`
carries none), using absolute paths under their drive mount. Attached files appear in
**Latest results**, **Results** and Inbox's
**Read** and **Download** links. The reader previews HTML, Markdown and text up to 2 MiB
in an isolated frame; other types can be downloaded. HTML can run its own scripts, with
no console access, cookies, local storage or network; Markdown and text run no scripts.
**About this file** shows its folder and delivering messages. **Write a follow-up** replies
in the delivering thread with the file attached. Attachments refer to the current
file, not a saved version. Browse folders remains available below the reader; its
**Read** links open the same reader, without a follow-up when no message delivered the
file. Reading guest files requires the Linux VM to be running and never starts it
automatically.

The **Firm** menu is on every page. **Stop after current work** closes admission, lets
current work finish and shuts down the VMs. **Force stop now** interrupts work.
**Resume Firm** starts the VMs and accepts work again after confirmed shutdown; idle roles
may review previously unoffered mail when the firm is idle. **Close Firm** closes the stopped local host and
releases its ports; reopen it with `firm start DIRECTORY`. Each action explains its effect
and asks for confirmation. Closing the browser does not stop the firm.

Live views refresh every three seconds. The header shows when the console last updated;
a reading that is stale or failed to refresh shows its own age. If the firm cannot be reached, the console keeps the last observations, labels them stale and
disables actions that change the firm until the connection returns.

**System → Diagnostics** holds the [analysis views](#analysis). **System → History** is
collapsed by default and holds decisions, incidents, stops and drains, failed work periods,
GitHub records and model sessions. Historical failures do not imply a current failure.
Session details keep last reported and peak context separate from cumulative token usage;
missing measurements say unavailable.

**System → Accounts and capacity** shows slots, holds and subscription allowance. OAuth
allowance readings are collected every five minutes; cards show window usage, reset times
and observation age, with failed refreshes marked stale. Token usage is not an account
quota reading. This collector is display-only; admission uses recorded provider-stream
readings, and the owner-entered `quota` command remains separate.

Claude OAuth JSON and Codex subscription logins support polling. Claude setup tokens
use execution streams; Codex API-key logins have no subscription polling endpoint.
The card identifies these capabilities without reading credentials during a console
request. Experimental AGY has no subscription observation capability.

The latest usable whole observation is displayed, with execution streams winning ties.
If a stream at least as recent as the retained poll contains no usable allowance, the
card shows the poll as stale **Last recorded allowance**, with its original source,
observation time and age, and separately identifies the unavailable stream and its time.
Without a usable poll in the console's cache, the stream is shown as unavailable;
earlier stream readings are not retained for display. Windows are never merged across
sources. Failed polls retain the last successful poll's original observation time and
show the failed refresh time separately. Ordinary display readings
become stale after ten minutes. Admission uses its separate five-minute freshness
rule, and existing timed holds continue until their recorded reset.

## Analysis

Open **System → Diagnostics** for execution timelines (each work period with what woke it and
what it called), usage by role, model, workload, session and tool, conversations, delivery delays,
readiness evidence, Mac leases (leases overlapping the
window with their durations, outcomes and stations, the roles turned away when no
station could be granted and at least one was held, and what each desktop operation
cost: calls, median and longest time, and refusals) and **Resources**: what each machine
and each work period used. Choose the latest 24 hours, all time, or a custom window;
filter by stable employee ID. Load
additional rows on demand. Live console views refresh automatically; **Apply / refresh**
reloads the selected historical view. The timeline also has a table with original timestamps
and observation details.

Read the same evidence as JSON without starting a host, VM or provider:

```sh
uv run firm analyze /path/to/firm --json
uv run firm analyze /path/to/firm --from 2026-09-10T00:00:00Z \
  --until 2026-09-11T00:00:00Z --employee-id founder --section usage --json
uv run firm analyze /path/to/firm --section timeline --cursor 'RETURNED_CURSOR' --json
uv run firm analyze /path/to/firm --section inbox --json
```

The default output includes the overview and initial pages of every section. Pages default to 100
rows, maximum 500 (`--limit`). Continue with the returned `next_cursor`, the same section and the
same employee filter; cursors retain the window and initial source-row cutoffs. Each page takes a
new short read transaction, so outcomes and counters may update between pages. Totals cover the
entire selection, not just the page. Immutable IDs order pages; usage and traffic sorting in the
console applies to loaded rows. CLI timestamps require a timezone; HTTP uses finite UTC epoch
seconds.

The same read-only reader serves authenticated GET routes at
`/api/analysis/{overview,timeline,usage,conversations,inbox,readiness,mac,resources,network}`,
`/api/analysis/conversations/{conversation_id}` and `/api/analysis/roles/{employee_id}/readiness`.
It uses
SQLite `mode=ro` and `query_only`, never initializes schema, and excludes credentials and
invocation contexts. A missing database is an error. Analysis has no release-marker or compatibility-generation
gate. Older schemas are not supported through migrations or fallback shims; use matching
code to inspect older data if the current reader cannot read it. Export integrity
verification checks the exported files and database independently of release versions.

`firm analyze` is the diagnostic surface for "what has the firm done" and "what is waiting"
questions, including for an assistant answering them on your behalf. Querying
`durable/firm.sqlite3` by hand is not the way: it silently drops the `coverage` block and the
`role_labels` identities, which belong in any answer drawn from this evidence.

| `--section` | Scope | What It Reports |
| :--- | :--- | :--- |
| **`overview`** | Window + current | High-level firm status, active/waiting counts, and machine disk/health flags. |
| **`inbox`** | Current (`sampled_at`) | All waiting mail to `owner` (oldest first, full body) plus `pending_requests` (`needs_owner_count`). |
| **`readiness`** | Current (`sampled_at`) | Per-role scheduling readiness, blockers, retained session bindings, and unreleased reminders. |
| **`timeline`** | Window | Every work period in the window with `wake_reasons`, `tool_calls` (by name), `operations`, and `failure` classification. |
| **`usage`** | Admitted in window | Token usage by role, model, workload, session, and tool, plus provider-reported `resolved_models`. |
| **`conversations`** | Window (or `--conversation-id`) | Message traffic edges, delivery counts, and read delays (`while_running`, `before_work_period`, `after_notice`). |
| **`mac`** | Window | Mac station leases, durations, release check outcomes, busy refusals, and desktop tool timings. |
| **`resources`** | Window | 1-minute host/Linux/Mac CPU, memory, and disk samples, plus per-run cgroup peak memory and CPU usage. |
| **`network`** | Current / last run | Egress mode (`enforce` vs `observe`), active allowlist by source, pending host requests, and per-role proxy byte/request tallies. |

Interpret the evidence by its scope:

- Usage selects executions **admitted in the window** and reports their observed counters through
  `sampled_at`; it is not tokens consumed during the window. Session counters are lifetime totals,
  separate from activation totals. Cached input is included in input, and reasoning output
  overlaps output. Incomplete counters show a known subtotal and measured and eligible counts.
  Summary usage uses measured output tokens, with the captured summary model and caller.
- Usage model labels remain `[provider, configured model]`. `resolved_models` lists the
  distinct provider-reported models for each model, role, workload and session row, including
  summaries in the aggregate rows. Session rows also identify the captured `model` alias and
  `execution_profile`. These identities cover executions admitted in the selected window,
  just like the token totals. Each execution records its last non-empty reported model:
  Claude's assistant `message.model` or result `model`, Codex's rollout
  `turn_context.payload.model` forwarded by the launcher, and AGY's `init.model`. This is
  provider-reported identity,
  not per-request token attribution or a promise about the next run. No alias is expanded or
  guessed. `null` in `resolved_models` means unknown; `missing_resolved_model_identity` counts
  executions without a report, including runs without usage. `missing_model_identity` still
  counts missing **configured** model identity. Old unmeasured runs remain unknown; analysis
  does not backfill logs. The console renders unknown identities as “Unknown”.
  A database created by older code is not upgraded; see
  [Changing the schema](#changing-the-schema).
- Timelines include overlapping executions. Open or interrupted intervals have uncertain ends, and
  observed concurrency may overstate overlap across host gaps. Clock anomalies produce unknown
  durations. Process exits do not prove task completion. Each work period includes its
  recorded `failure` reason alongside `failure_category`, so an `unknown` category can
  still distinguish an inactivity timeout from a provider process exit. The dispatcher
  records bounded provider classifications here, not raw provider error text.
- Each work period also carries `wake_reasons`, `tool_calls` and `operations`. `wake_reasons` is
  what admission saw, not the role's own reason for what it then did: a role woken by mail may
  spend the period on something else. `tool_calls` counts what the provider's log shows the period
  called, by name, with no arguments, results or file paths; it is the fact that separates a period
  that built something from one re-reading its own documents, but names alone cannot tell a product
  build from a doc build. An empty tally means the period was not measured — a lost log, or a
  provider whose shape changed — as much as it means a period that called nothing, and the
  `usage` section's `tool` breakdown reports how many periods were tallied out of how many were
  eligible. Names are provider-shaped: Claude reports `Bash` and `Edit`, Codex reports
  `command_execution` and `file_change`, AGY reports its native tool names (normalizing
  `mcp_firm_…` to `mcp__firm__…`), and all three report runtime tools as `mcp__firm__…`,
  which is how the `by_group` split separates runtime work from building in the guest.
  `operations` is
  exact rather than parsed, but covers only mutating runtime operations that carry a request ID:
  peeks, discovery, desktop calls and everything inside the guest are not in it.
- Messages count once; each recipient delivery counts separately. A role filter selects messages
  authored or received by that employee; delivery totals and read delays include all deliveries
  of those messages, and traffic edges are limited to that employee. Read delay excludes
  dismissals and undeliverable mail. `reads_by_arrival` splits those reads by whether the
  reading work period had already started when the message arrived: `while_running` is mail a
  role noticed mid-period, `before_work_period` is mail that waited for a wake. Those measure from
  arrival; `after_notice` measures from the
  [waiting-mail notice](../design/messaging.md#presentation) that first named the message, and
  `read_without_notice` counts mail read with no such notice — seen at wake or through the
  role's own peek. A peek leaves no trace beyond its count in the period's
  `tool_calls`. `undeliverable_reasons` groups the window's undeliverable deliveries by why they
  failed. Current older backlog shows pending deliveries to the selected role. A conversation
  drill-down (`--conversation-id`) reads stored messages across the conversation's lifetime
  without a summary call.
- The inbox section is your own waiting mail: every delivery to you still pending now, oldest
  first, with author, age and full body. It is sampled at `sampled_at`, so the window does not
  bound it and read or dismissed mail is not in it; a role filter selects mail from that
  author. Reading it changes no disposition; `firm reply` or `firm done` takes a message out
  of it. `pending_requests` lists what roles are waiting
  on you for, each with its kind, resource and cause, and `needs_owner_count` is mail plus
  requests.
- The network section is current, like the inbox: the mode, whether egress is on, the
  allowlist with each host's source, the granted hosts and pending requests, and the proxy's
  record by role and host. It reads the firm's sandbox, so an export has none and a stopped
  firm's record is historical; `coverage.limits` says when the proxy was not live or its
  bounded table overflowed.
- Readiness describes current persisted evidence, including unreleased reminders, retained
  bindings, primary and alternate constraints and summary account occupancy. "No observed
  blocker" does not promise admission, select an account or verify host liveness.
- Keep inbox residence age separate from time waiting for compute: old mail does not show that a
  role lacked capacity, and activation or read counts alone do not establish useful work
  completed.
- Resources report the host Mac, the Linux VM and the firm's Mac VM from samples taken once a minute
  while it runs, and each work period from the counters its slice held when it stopped. The
  machine rows are deltas of cumulative counters, so nothing is lost between samples except
  short dips in available memory; a reboot resets them and is not counted across. A run's peak
  memory includes page cache, so it bounds demand from above, and the concurrent bound assumes
  every measured peak at once. Host footprints never shrink: a VM keeps the memory it has
  touched, whatever its guest has freed. Runs before this history existed, and runs whose slice
  was already gone, have no reading rather than a zero.
  Isolated summaries appear as `summary_run` resource rows without an employee and
  are omitted when filtering by employee.

Linux roles check out and build in their supplied `scratch` directory and keep shared
deliverables on the drive. Settlement stops background processes and containers, waits
for the slice stop and the kernel's recursive empty signal (or an absent slice), and a
failed slice inspection leaves execution unresolved; it removes nothing. Scratch and
Docker state go only when the role deletes them, when the owner runs `firm-sandbox
--config PATH dispose ROLE`, before the dispatcher retires an idle fired role, when a
temporary employee's last allocated work period finishes (completed, or failed by a
refusal or an unclassified failure, not by a runtime stop — inactivity timeout, owner stop
or host restart — or a transient, quota, auth or configuration failure), or shortly after
a completed [handoff](#handoff) with `clean_up` (or at the role's next launch, if it is
woken first). A temporary employee whose last period finished stays employed, with
identity, drive files and working memory unchanged; its manager can still renew or promote
it, and a renewed role
starts its next period with an empty scratch. `firm-sandbox --config PATH storage
[ROLE]` estimates usage with `du` on demand; its readings are not part of run receipts
or analysis history.

The dispatcher prunes finished guest run journals after seven days, checked hourly and at startup,
only once the host has recorded completion and committed tool-call tallies, available
provider usage and slice usage from a complete log snapshot.
Failed evidence collection keeps the journal. Logs missed at completion backfill
the old activation without changing live session or subscription state; restarting
the host also does not refresh old subscription windows. Host history and
captured prompts stay; exact provider stdout then disappears from `firm-sandbox
logs`. Read or save it within the week when investigating a provider exit. See the
[Linux guide](linux-vm.md#roles-on-the-linux-vm) for settlement, storage measurement and disposal.

How analysis facts are recorded, and what they cannot show, is in the
[runtime design](../design/runtime.md#analysis).

### Sizing a firm from its resource history

The CPU and memory sizes in `sandbox.toml` are judgement calls until the history says
otherwise. Edit them and the stopped guest is resized on its next boot, keeping its disk: for the Linux VM that is
the firm's next start, and for the Mac, `firm-sandbox --config PATH mac-restart` cycles it
while the roles on Linux keep working, refusing while any station's lease is held. These
thresholds
are starting points, to confirm after a week of normal use in which observed concurrency
actually reached `max_active`:

- **Linux memory:** shrink only with no OOM kills, full memory stall ≈ 0 and memory stall under
  about a second an hour; the new size should be at least
  (total − lowest available) × 1.25 + 2 GiB, cross-checked against the concurrent peak bound.
  Any OOM kill, or more than about ten seconds of full stall an hour, argues for keeping or
  growing it.
- **Linux CPU:** 6 vCPU if CPU p95 stays under 0.5 of capacity and CPU stall under about 5% in
  the busiest hour; keep or grow above about 20%.
- **Disk:** choose `[firm] disk_gib` for a new Linux VM (default 60 GiB); editing it
  never resizes an existing firm's disk. Act above 70% used: read the machine-wide view in
  `firm analyze PATH --section overview` or `--section resources` or **System → Health**,
  attribute usage with `firm-sandbox --config PATH storage [ROLE]`, then ask roles to
  remove work or caches they no longer need, dispose of an idle role's state with
  `firm-sandbox --config PATH dispose ROLE` (`firm stop-role` first if it might be running
  or woken), or move selected work to a larger new firm. At 85% used every role gets a
  low-disk notice and Operations mails you with those commands; a recovery mail follows
  below 80%, readings in between change nothing, and sampling continues while the VMs run
  even with admissions stopped (details in the
  [Linux guide](linux-vm.md#roles-on-the-linux-vm)).
  The runtime itself reports `low_disk` at 85% used, or for the host (the owner's own large
  disk) below 100 GB free: per machine in the overview and resources
  sections and in the console. It is a fact about the firm, not a reason on a role, since a
  low disk blocks nobody until it is full. A window also reports its own last sample, so a
  firm that ended low still reads as low afterwards. Current disk views include only
  `host`, `linux` and `mac` (one VM for all stations), when sampled; retired machine
  names remain available in historical resource windows.
- **Mac guest:** 24 GiB is the default for a Mac carrying several stations. Size memory
  and CPUs from resource pressure during the intended workload: reduce memory only if
  pressure stays low and swapouts barely move during leases. Leave host headroom for
  both VM allocations and the owner's applications; a 64 GiB host with 24 GiB assigned
  to the Mac and 16 GiB to Linux has 24 GiB left before other host overhead.

## Firm inventory, export and deletion

```sh
uv run firm list firms
uv run firm export firms/2026-09-09_demo
uv run firm discard-vms firms/2026-09-09_demo --confirm 2026-09-09_demo
uv run firm delete firms/2026-09-09_demo --confirm 2026-09-09_demo
```

`firm list` lists the same firms guided `firm start` offers to resume: each immediate
subdirectory that is an initialized firm (`state` `initialized`, so it appears before its
first start) or a setup not yet initialized (`incomplete`), with its sandbox state and
durable size once it has a database. The size, `durable_bytes`, is the disk space
allocated to `durable/`, not its files' apparent sizes, so a sparse VM disk counts what it
holds. It still counts blocks a VM disk shares with the base image it was cloned from, so
removing a firm can free less than it shows, a Mac firm most of all. A subdirectory with a
`durable` entry or setup files that Firm refuses as a firm directory, because it, its `durable` or its `locks` is open to
other users or a link, or that cannot be inspected, is listed as `needs attention` with
`needs_attention` saying what to do; nothing in it is read or written.

`firm export` saves what is worth keeping from a run in `firms/<id>/export/`: the runtime
database as `firm.sqlite3`, `events.jsonl`, the captured `inputs/`, the Mac lease records and
command logs under `mac/stations/<n>/leases/`, the shared trees under `drive/`, and `manifest.json` with
every file's size and SHA-256. `--homes` adds each role's private `work/` and provider
sessions under `homes/<role>/`; leave it off when the export may be shared, because they can
hold sensitive text. A second argument writes the export to another directory instead; Firm
refuses to replace a directory that is not an export. A stopped firm boots only its Linux VM
for the copy and stops it again; a firm running under `firm start` is copied from its running
VM. The detached host remains available while a firm is stopped; close it from the console
when you want to release its ports. Each export is
verified and then replaces the previous one whole. Only files, directories and links leave the
VM, and nothing is ever overwritten: a link that could point outside the export, a special
file, a name the host volume cannot store, and a later entry whose name the volume takes as an
earlier one's (on a case-insensitive volume, `makefile` after `Makefile`) are skipped and
listed under `refused` in the manifest, each with a reason. So is everything under a skipped
link or file; what lies under a skipped directory lands in the earlier directory of that name.

`firm discard-vms` keeps a finished run without its VMs. It requires what deletion requires,
exports afresh, and only after the export verifies discards both VMs and every guest disk. Its
export includes role homes by default, because they are lost with the disks; `--no-homes`
leaves them out. The firm directory keeps its runtime database, host records and `export/`;
`status` and `list` report sandbox state `discarded`, and the firm can no longer start, be
replaced or be exported again. If it is interrupted, run it again: it verifies the existing
export and finishes. A rerun that asks for homes the kept export lacks is refused, since
nothing can be exported any more; finish it with `--no-homes`.

`firm analyze firms/<id>/export` reads an export's database like a firm's. The console is not
served from an export.

Deletion requires a stopped database, no admitted or running activations, its VMs stopped or
discarded, a free execution host lock and the typed firm ID, and holds the firm's lifecycle
lock while it checks the VMs and removes the directory. It removes the complete firm
directory, including retained guest disks and the export; use `discard-vms` to keep the run.

Stopping retains the guest disks. Before backup or relocation, stop the runtime and VMs and copy
the complete firm directory with sparse-file support. Run only one copy of a firm identity. For a
clean replacement, move selected work through the shared trees into a new firm; do not replace
guest disks underneath an existing runtime database.

### Moving a stopped firm

Keep the complete firm directory together, including its runtime database and
`durable/firm.json`. The execution host records that stable sandbox identity and firm ID. It
accepts a changed directory path only after the old path is gone, the runtime is stopped with no
unresolved activations, and the host confirms the firm VMs are stopped. A copied firm cannot run alongside
its original, and replacing the sandbox identity — even at the same path — is rejected. After a
verified relocation the host updates the saved path; identity and runtime history remain intact.

## Inspecting a firm without providers

The runtime tests' offline simulation dispatcher (`packages/firm-runtime/tests/simulation_support.py`)
exercises the durable contracts without providers or a VM; it is not a sandbox. To inspect a persistent
stopped firm, create a mandate file and this minimal configuration — `staffing = false` is
required, since staffing defaults otherwise demand a provider-backed founder profile:

```toml
staffing = false
max_active = 2
founder_profile = "controlled"

[profiles.controlled]
```

```sh
uv run firm init firms/example --firm-id example \
  --mandate firms/example-mandate.md --config firms/example-firm.toml
uv run firm send firms/example founder --body "Prepare an initial plan." \
  --request-id first-owner-message
uv run firm status firms/example
```

Initialization is repeatable with identical inputs and creates only the founder, in a stopped firm.
Owner mail queues work without starting execution. `firm_id` and role slugs use lowercase letters,
digits, underscores and hyphens.

## Changing the schema

The firm database's tables, indexes and views are defined in
`packages/firm-runtime/src/firm_runtime/schema.py`. `Store` runs every script there, each
`CREATE ... IF NOT EXISTS`, whenever it opens a database, so a new table, index or view appears
in an existing firm, but a change to one that already exists, such as an added column, does not.
Firm is in development and allows breaking changes ([AGENTS.md](../AGENTS.md)):

1. Change the DDL in `schema.py` and the code that reads and writes it in the same change.
2. Add no migration, version marker or fallback for databases made by older code.
3. Test against fresh state: the tests build new databases, and a live check uses a new
   disposable firm (`firm init`), not one created before the change.
4. To read an older firm the current code cannot open, use the code it was made with.

## Experimental AGY configuration

`agy` is an experimental subscription provider; see [host setup and login](installation.md#experimental-agy-integration).

```toml
staffing = false
founder_profile = "agy"

[profiles.agy]
provider = "agy"
model = "gemini-4-neon"
effort = "medium"
accounts = ["agy-personal"]

[accounts.agy-personal]
provider = "agy"
max_active = 1
```

Firm stores model and effort separately. Low selects `gemini-4-hydrogen` (medium effort),
medium selects `gemini-4-neon` (medium effort), and high selects `gemini-4-neon` (high
effort); the family aliases `hydrogen`, `neon`, `carbon`, `argon` map to their base IDs, while class
aliases `low`, `medium`, `high` map to `gemini-4-hydrogen`, `gemini-4-neon`,
`gemini-4-neon`. The founder's high/high override selects Neon high. Chooser defaults to
Hydrogen low, summary defaults to Hydrogen medium, and `[llm.agy]` defaults to Neon
medium. Efforts low, medium and high append a suffix to the base model. **Firm xhigh selects
`gemini-4-carbon-high` regardless of class**; native xhigh is unsupported.
The command passes only `--model`. Console diagnostics report native `init.model`;
the retained binding separately stores the configured base identity.

Role and guest CLI agents declare bounded file/shell tools plus provider-side `search_web`
and `generate_image`,
using `toolPermission: "always-proceed"` and `agentMode: "accept-edits"` with VM/UID
isolation. Firm denies `read_url(*)` and `execute_url(*)`, plus `mcp(*)` outside
roles. Search needs no extra permission namespace or page-fetch allowance.
Every agent sets `inheritCustomizations: false`; workspace instructions can reach
role and guest CLI runs. Tool-free runs declare `tools: []` and explicitly deny native
names/namespaces, including search, `manage_task` and `mcp(*)`, under strict
permissions. Empty declarations alone do not enforce isolation: implicit native
tools, delegation, browser and scheduler exclusion are unproven, and an implicit
`manage_task` step can occur. Summaries have no shares or role authority.
Firm rejects summary/chooser results containing a structured native tool step,
including the captured implicit `manage_task` case. Role and guest CLI tool-step names
remain visible in execution telemetry, including names outside the declared catalog.
This detects reported contract violations after execution; it does not undo tool
effects or prove that native reporting includes every execution.

Only roles get eager authenticated Firm MCP, with an activation bearer and the
120-second transport timeout (`MCP_TIMEOUT_SECONDS`). Guest LLM CLIs and summaries get no MCP config. A tool ERROR
does not fail an otherwise successful activation: the protocol cannot distinguish
ordinary tool errors from transport/auth failures. Missing MCP without a structured
failure cannot be reliably inferred from prose. Before an AGY role activation
completes, Firm requires its own authenticated `tools/list` receipt for that exact
activation. A previous activation's receipt does not satisfy a resume. Missing
discovery is a transient failure with normal bounded retries; exhaustion records
`mcp_connection_unavailable` in runtime diagnostics while keeping manager mail
provider-neutral. Live fresh/resumed catalog-only checks establish the
supported AGY client's eager listing behavior without requesting model tool use.
Codex and Claude do not use this gate because their discovery/cache behavior needs
separate verification.

Each Firm session retains a private native HOME under `$FIRM_SESSIONS_DIR/sessions/SESSION_UUID`
for `.gemini/` conversations, summaries, and cache, while role `XDG_*` directories and
`TMPDIR` stay in the role's ordinary home and scratch. Settings/agents are rewritten per activation;
access credentials and role MCP headers link to ephemeral credentials, with stale
links removed before preparation and links removed at exit. Resume requires an
existing regular, non-symlink `conversations/ID.db`; a returned ID mismatch kills
the child and fails. Only a valid SUCCESS with exit zero completes a turn.

AGY reads credentials once. Firm requests native renewal below 50 minutes of
token lifetime and bounds print timeout by the staged lifetime minus 300 seconds
(with a one-second guard), independently of the activity-extended inactivity
deadline. Long turns yield after roughly 45–55 minutes and resume the same
conversation with fresh credentials, without a dependency hold or spending the
failure budget. The launcher forwards signals, kills process-group children and
reaps its child; sandbox cgroup cleanup provides the final execution boundary.
Terminal ERROR and transient pre-launch failures use the ordinary four-attempt
role budget/backoff and role-scoped hold; local resume/settings failures do not
create shared account/profile holds. One terminal ERROR is recognized: the CLI's own
`Individual quota reached. ... Resets in 106h1m57s.` refusal, matched exactly in the
result's error field. AGY allowances are per model, so when a role's turn is refused this
way Firm pauses the profile that names the model until the stated reset, spends no
attempt, and leaves the account's other profiles running; a refusal with no usable reset
time waits for you. The reset permits one more attempt, so a refusal after it is a new
pause until the reset it states. The pause is the profile's: it also holds a role on that
profile whose effort selects another model (`xhigh` always selects Carbon), and it is not
opened by such a role, which keeps the ordinary retries because no profile stands for the
model it ran. Summaries and staffing assessments refused this way only fail that turn. See [expiry recovery and clock requirements](installation.md#experimental-agy-integration).

Terminal `result.usage` supplies cumulative per-conversation session counters (input,
output, cache-read, and thinking, with thinking included in output), while
`agent_response` `step_update` events supply per-activation token totals and live/peak
context occupancy against the soft `context_window` default of `500,000`. Native context
window, compactions, and subscription quota remain unknown. Fresh summary, chooser and
guest CLI sessions also report session totals as run totals, without double counting.
Summary/chooser `output_tokens` use the raw reported total; reasoning is also
reported separately. Summary turns time out after 30 seconds and chooser turns after
120 seconds; both use configured effort, brevity instructions, a 256 KiB stream cap and 16 KiB answer-text cap. Overlong
summaries are cut with a visible marker; overlong chooser answers are rejected.
These byte caps do not cap generation cost.
