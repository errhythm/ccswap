# Codex CLI accounts

## Model preferences for launchers

Save a default model and reasoning effort, then override them for a named workload.

```bash
ccswap codex model set default gpt-5.4 medium
ccswap codex model set review gpt-5.4 high
ccswap codex model get review
ccswap codex model list
ccswap codex model unset review
```

The first lookup prints `{"effort": "high", "model": "gpt-5.4", "source": "review"}`.
After you remove the override, the same lookup returns the default. If neither
entry exists, the command exits with status 2. Use `get review --plain` to
read the model and effort as two space-separated fields.

These preferences live in `codex-models.json` under the ccswap backup root
and apply across accounts. Launchers opt in by reading the settings before
each job. Saved preferences leave Codex configuration and existing sessions
alone. Choose a model and effort your account supports.

## Save and switch accounts

`ccswap` can also save and switch Codex CLI logins. Log into each account with `codex login`, then save it before logging into the next one:

```bash
codex login
ccswap codex add

# Log in to the next Codex account, then save it too.
codex login
ccswap codex add

ccswap codex list                 # accounts tagged by plan, e.g. [Codex Team]
ccswap codex usage                # Quota, credit allowance, and banked resets
ccswap codex switch 1
ccswap codex switch                 # rotate to the next saved account
ccswap codex switch --strategy best
ccswap codex switch --strategy next-available
ccswap codex switch --strategy consume-first
ccswap codex auto --once            # switch when active quota reaches the threshold
ccswap codex check                  # exit 0 if Codex can start on plan quota, 75 if it would spend credits
ccswap codex remove 2
ccswap codex disable 2              # skip account 2 when switching; `enable 2` undoes it
ccswap codex standby 2              # use account 2 only when no regular one has room; `--unset` undoes it, bare `standby` lists
```

Usage-aware strategies consider switchable, enabled ChatGPT accounts only; API-key accounts have no subscription quota and are skipped.

Codex switching preserves the rest of `CODEX_HOME` (configuration, skills, sessions, and history) and replaces only `auth.json`. Recent Codex releases run a shared background server (`codex app-server --managed-daemon`) that new `codex` sessions attach to; it reads `auth.json` once at startup and keeps that login in memory, so without a restart every new session keeps the previous account and its usage. After a switch, ccswap therefore restarts that server (`codex app-server daemon restart`) when no Codex session is running. If one is running, or ccswap can't tell, it leaves the server alone so in-flight work isn't interrupted and tells you to quit Codex and run `ccswap codex resume`. When it was a running session that stopped the restart, ccswap remembers it for up to a day: it restarts the server as soon as the sessions that blocked it exit, whether you switched by hand or auto-switch did. Auto-switch and the menu bar watch for that while they run; after a switch from the command line or the ccswap window, a small background process does, and ends once the restart is done. If that process is gone (after a reboot, say), the next `ccswap` command starts it again. `ccswap codex switch` to the account that is already active retries too. ccswap drops the retry if the server was restarted some other way meanwhile. To quit and carry on straight away, use `ccswap codex resume`: it finishes the restart first, then runs `codex resume` with whatever arguments you gave it (`ccswap codex resume --last`). If the server can't be moved, for example because another Codex session is open, it says why and opens the session anyway. A Codex session started in the second between ccswap's checks and the restart is cut off by it; an unattended retry runs those checks more often than a manual switch, so the window comes up more. With Codex remote control on (`remoteControlEnabled` in `app-server-daemon/settings.json`), remote sessions run inside the server where ccswap can't see them, so it never restarts it. The restart works on macOS and Linux (it needs `pgrep`, `ps` and `lsof`); on Windows ccswap always leaves it to you. Until that server restarts, `codex auto` watches the account it is really using as well as the selected one: it logs `codex-not-restarted` while that account has room and sends `codex-restart-needed` once it reaches the switch line. A Codex process started with `--no-daemon` still needs a restart of its own. For ChatGPT-backed file logins, the dashboard reads the same read-only Codex rate-limit endpoints used by Codex and shows the weekly window with a live reset countdown, the workspace/purchased credit balance, the per-user credit allowance when the service reports one, plus the number of banked resets and the earliest available reset's expiry. Credits, per-user allowances, and banked resets are shown separately because they are different resources. Window labels are derived from the duration reported by Codex, so older accounts that still return a 5-hour window remain correctly labelled. Each account is labelled by its ChatGPT plan (`Codex Team`, `Codex Pro`, `Codex Plus`, …) — read from the login token, the closest local equivalent to Claude Code's org name, since Codex stores no workspace name on disk. API-key accounts have no ChatGPT subscription quota, so they remain status-only. `ccswap codex auto` honors `autoswitch.strategy` (`best` or `consume-first`) and the per-window thresholds `autoswitch.threshold5h` and `autoswitch.threshold7d` (Codex Weekly; `autoswitch.codexThreshold` sets Codex Weekly on its own, so a high `threshold7d` tuned for Claude doesn't leave Codex too little room), and uses the same threshold, cooldown, `--once`, `--dry-run`, and JSON event controls as Claude auto-switching; it switches the same way, restarting Codex's background server unless a Codex session is running, and reports when a restart is still needed. Usage is read about every three minutes, or every minute for an account in use that is within 15 points of its switch line. When an account's usage checks fail, `codex auto` stops trusting its last numbers after five minutes: it won't switch onto that account until a check succeeds, and it leaves the active one only if its last reading already had a window at a switch line and that window hasn't reset since. An account marked with `ccswap codex standby` is a target for `codex auto` and `codex switch --strategy` only when no regular account has room; a regular account with room ranks ahead of it even at the at-limit escape (see [auto-switching](auto-switching.md)).

Set `autoswitch.codexWarmup true` to let `ccswap codex auto` start idle 5h windows early with one small request, so they reset sooner. It is off by default, separate from Claude's `autoswitch.warmupFiveHour`, spends real Codex quota, never refreshes a token, and skips API-key logins. `--dry-run` reports `would warm five-hour window` without sending. `autoswitch.codexWarmupWeekly true` does the same for a weekly window that hasn't started. See [window warming](auto-switching.md#codex-accounts) for the full rules.

Banked resets show a countdown and the earliest expiry in this machine's local time, including its date, timezone and UTC offset. During the last 24 hours the dashboard highlights the expiry, with stronger emphasis in the last hour; compact accounts put it first. An elapsed expiry asks you to refresh usage rather than assuming the card is still available. Known expiry warnings remain visible during usage errors, marked as the last known reading. This display never redeems a reset.

Codex must use its documented file credential store. If your `~/.codex/config.toml` says `cli_auth_credentials_store = "keyring"`, change it to `"file"`, run `codex login`, then add the account. This deliberate restriction avoids writing a guessed OS-keyring entry.

Usage checks, banked-reset calls and warm-up requests carry the saved account's login, so ccswap sends them only over HTTPS to `chatgpt.com` or `chat.openai.com`. A `chatgpt_base_url` in `config.toml` that points anywhere else turns those calls into an error instead. If a server answers with a redirect, the login headers are not sent on to the new address.

## Credit guard

Once a Codex account's 5-hour or weekly quota is used up, Codex keeps working on paid credits without asking. `ccswap codex check` lets anything that starts Codex refuse first:

```bash
ccswap codex check           # "Codex allowed: ..." and exit 0, or a refusal on stderr
ccswap codex check --json    # {allowed, reason, account, weeklyUsed, fiveHourUsed, creditsBalance, readingAge}
```

| Exit | Meaning |
|------|---------|
| 0 | The active account has quota left. |
| 75 | The 5-hour or weekly window is at 98% or more, or the plan allowance is used up while the account has credits. Starting Codex now would spend credits. |
| 69 | No fresh reading (the fetch failed, the reading has no quota windows), or the active login isn't a saved account. The gate fails closed; run `ccswap codex add` if no account is saved. |

The check uses the active account's snapshot (below) when it is younger than `autoswitch.intervalSeconds` plus the 180-second serve window plus a minute, capped at 5 minutes, and otherwise fetches once. Run `ccswap auto` with `autoswitch.codex true` (or `--codex`) to keep that snapshot fresh, so launches decide without a network call.

`--override` records a launch the user chose to make past a refusal (75 or 69): it appends a JSON line to `<backup>/codex/credit-overrides.log` and sends the `codex-credit-override` notification every time. It never changes the exit code; the caller decides to launch anyway.

With `autoswitch.codex` on, `ccswap auto` also watches each account's credit balance and sends `codex-credits-spent` when it goes down, at most once an hour per account. A top-up raises the baseline without a notification. The baseline is kept in `codex_autoswitch_state.json`, so a restart neither misses a drop nor repeats an old one.

## Measure a Codex launch

This command makes live requests on the active account and consumes quota.
It runs one request by default. For two batches of two concurrent requests, use

```bash
ccswap codex bench --model gpt-5.4 --effort medium --runs 4 --parallel 2
```

Each job runs an ephemeral, read-only Codex session in a separate temporary
directory with user configuration disabled. It asks for a fixed OK response.
The JSON report includes the model and effort from the CLI header, elapsed
time per job and successful launches per minute. The header describes the
client's settings. It cannot verify backend routing or answer quality.

The limit is 12 requests and four concurrent jobs. Before each batch the
credit guard checks the active account. A refusal stops further requests
with exit 69 or 75. A check cannot reserve quota for concurrent jobs.
Run from the default Codex home with `CODEX_HOME` unset and keep the same
account active. A timeout after 90 seconds, failed reply, missing header or
settings mismatch stops the run after the current batch and returns exit 1.

## Usage snapshots on disk

After a Codex quota fetch, ccswap saves a sanitized snapshot to `<backup>/codex/usage-N.json`, where `N` is the saved account number. This follows Antigravity's per-slot `usage-N.json` convention and keeps the file beside Codex's `sequence.json`. A dashboard that only reads files can read these snapshots without opening credentials or calling an API. See [storage locations](how-it-works.md#where-ccswap-stores-data) for `<backup>` on each platform.

Each file has `schemaVersion: 1`, `number`, `email` and `planType` (the labels already saved in `codex/sequence.json`), and these measurement fields:

| Field | Contents |
|-------|----------|
| `fetchedAt` | Unix seconds at the start of the last successful fetch, or `null` before any success. |
| `windows` | Available `weekly` and `fiveHour` objects with `usedPercent`, `windowMinutes` and optional `resetsAt` (UTC ISO 8601). Durations are 10080 and 300 minutes, following the client's existing window classification and legacy fallback when the API omits durations. |
| `credits` | Available `hasCredits`, `unlimited` and numeric `balance` fields, or `null`. |
| `allowance` | Available `remaining`, `limit`, `resetsAt` and `limitReached` fields, or `null`. |
| `bankedResets` | Available `count` and `earliestExpiry` (UTC ISO 8601) fields, or `null`. |
| `lastError` | The newest failed attempt newer than the retained successful attempt, otherwise `null`. Success wins at equal timestamps. For example, `{ "class": "CodexUsageError", "attemptedAt": 1800000061.0 }`, with Unix seconds for the failed attempt. Class labels use an explicit allowlist with `Exception` as the fallback; no exception message is saved. |

Example with fake values:

```json
{
  "schemaVersion": 1,
  "number": 1,
  "slotGeneration": "ab0499b9574c455bb9584160a8419386",
  "email": "one@example.com",
  "planType": "plus",
  "fetchedAt": 1800000000.0,
  "windows": {
    "weekly": { "usedPercent": 42.0, "windowMinutes": 10080, "resetsAt": "2027-01-22T08:00:00Z" },
    "fiveHour": { "usedPercent": 12.5, "windowMinutes": 300, "resetsAt": "2027-01-15T13:00:00Z" }
  },
  "credits": { "hasCredits": true, "unlimited": false, "balance": 123.5 },
  "allowance": { "remaining": 450.0, "limit": 500.0, "resetsAt": "2027-02-01T00:00:00Z" },
  "bankedResets": { "count": 2, "earliestExpiry": "2027-01-20T00:00:00Z" },
  "lastError": null
}
```

Failed attempts retain the last good generation-matched disk measurement and its `fetchedAt`, including across process restarts. A first failure has empty `windows` and null measurement fields. Skipped polls and in-memory cache hits do not rewrite the file. Readers must check `fetchedAt` and `lastError`; an old snapshot is not proof that quota is still available. API-key accounts do not produce quota snapshots.

Publication uses atomic replacement, the existing private cache-file permissions (`0600` on POSIX), and a separate `codex/.usage.lock`. A busy lock or disk error leaves quota collection usable and may leave the file unchanged. Replacing or removing an account invalidates its snapshot under that lock before changing the saved login. If the cache lock or cleanup fails, the account remains intact for retry. Each saved slot has a random, non-secret `slotGeneration`; replacement changes it even for the same email and workspace. Existing slots receive a generation before their first quota fetch. Successful measurements and attempt errors are ordered independently, so a later failure retains any earlier successful measurement that finishes afterward. Snapshots include roster email and plan labels, but no tokens, raw JWT claim objects or additional claim fields, account IDs, cookies or raw API responses.

The TUI, list, usage and auto-switch paths still serve from the in-memory cache with the existing `SERVE_TTL_S` rules; startup does not load these files into that cache. Usage checks before and after explicit reset redemption also publish snapshots. The command's `--json` output is unchanged.

## Session mode (`codex run`)

Run a saved ChatGPT account in this terminal with a persistent, private `CODEX_HOME` per account. Your shell environment and default `auth.json` stay unchanged. Different accounts can run at the same time. Selecting the actual default login runs plain Codex with an isolation notice; `--require-session` refuses that shortcut. With no identifier, the current default must be a managed account. Disabled accounts cannot launch.

```bash
ccswap codex run 2
ccswap codex run user@example.com --require-session
ccswap codex run                            # actual managed default login
ccswap codex run 2 --shared                  # explicitly join an existing session
ccswap codex run 2 -- exec --json "Review this change"
ccswap codex run 2 -- resume --last
```

Wrapper flags (`--require-session`, `--shared`) must precede `--`. Everything after the first `--` goes to Codex unchanged, including option values that start with `-`. There is no wrapper `--json`, `--strategy`, mapping or recovery flag. Interactive, `resume`, `fork`, `exec` and `exec resume` are supported; remote, login/logout, app-server, cloud and daemon/service commands are refused. Interactive/resume/fork launches disable daemon startup. Without `--cd`, `resume` and `fork` run in the current directory, the one whose configuration was checked, rather than offering the session's recorded directory. A nonempty inherited `CODEX_HOME` is refused before account discovery.

One live session per account is the default. `--shared` joins the existing home without re-seeding its login: **refresh tokens may race, just as with several Codex processes in `~/.codex`**. Capture remains pending until all writers exit. Ctrl-C goes to Codex directly; on POSIX the supervisor forwards SIGTERM/SIGHUP.

### Requirements and policy refusals

Isolated session mode requires **stable Codex 0.164.0 or newer** and checks its version and `--no-daemon` capability without account credentials. This is a minimum and capability check, not a claim that every future release has been tested. The plain default-login shortcut skips the session probe and minimum version check; isolated macOS runs report the platform refusal before resolving or probing the binary. The executable is found on `PATH`. On Windows, ccswap requires native `codex.exe`: it can locate the native binary associated with a standard npm installation, but never executes `.cmd`/`.bat`/PowerShell shims with your arguments. If resolution fails, put native `codex.exe` on `PATH`.

Isolated sessions accept known, supported ChatGPT plans. Workspace-managed business/enterprise/education plans and unknown or missing plans are not supported yet; API-key and other authentication modes are also refused. Local system, user and project configuration is checked conservatively before a writer starts. Unreadable configuration, incompatible login/workspace policy, unsupported profiles, custom account routing, managed requirements that replace the backend, provider or credential store, or managed storage paths outside the session home cause a refusal rather than a policy bypass. A hard-linked session `auth.json` is refused, and on POSIX a reused session home is made private again (`0700`/`0600`). Account-routing environment overrides are removed only from the isolated child, with variable names reported on stderr, never their values.

**macOS isolated runs are currently refused:** `macOS session supervision awaits native CI validation.` The process backend is implemented and tested with mocks, but has no native CI validation yet. The default-login shortcut remains plain Codex.

### Shared definitions and private state

Present `config.toml`, `AGENTS.md`, `AGENTS.override.md`, `rules/` and `prompts/` are shared from the default Codex home. Each user-managed entry in `skills/` is shared separately; the directory itself and `skills/.system/` remain private. POSIX uses symlinks, so definition edits write through to the default home. On Windows, unavailable symlinks fall back to private copies **refreshed on every launch, including shared joins**; edits to those copies are overwritten.

Authentication and credential stores, MCP credentials/locks, rollouts (`sessions/`, `archived_sessions/`), history, thread locks, databases and sidecars, logs, memories, caches, daemon state and plugins remain private. Plugins and history sharing are deferred. MCP logins are per session home: expect a one-time re-authentication there; existing MCP tokens are never copied.

### Capture pending and JSON

Once the whole session home is proven idle, ccswap reconciles persisted credential rotations with the saved login. An initial child exiting is insufficient if descendants or another shared run can still write. **Capture pending** means that adoption is deferred; known live remaining writers preserve the child's exit code. Unknown liveness blocks credential writes and returns wrapper failure, retaining evidence. Conflicts preserve the files for explicit recovery.

`--worktree` and relative `sqlite_home`/`log_dir` overrides for resume/fork are unsupported syntax.

All run-wrapper notices go to stderr, leaving Codex stdout (including `exec --json`) untouched. Exit codes are `2` for parser/unsupported syntax errors, `1` for setup, policy, liveness or capture failures, otherwise Codex's exit code. POSIX signal death maps to `128 + signal`; Windows preserves the native nonnegative status.

`ccswap codex list --json` adds `session` to each account row. `ccswap codex status --json` adds `sessions: [{"number": N, "session": ...}]` for every saved account, including those without a home. A session has `state` (`absent`, `idle`, `live`, `uncertain`, `stale`, `conflict`), `capturePending`, `runCount` and `shared`. The actual default remains active; an isolated session does not become the default. See [JSON output](json.md#codex-session-fields).

When `codex/sessions/` is absent, status, plan labels and usage snapshots do not wait for the account-store lock. Access errors or malformed paths do not count as absence. Credential writers and refreshes still recheck custody under the lock. If the default `auth.json` is temporarily unreadable, backup credentials remain available for read-only quota requests; no refresh is authorized until the default login can be checked again.

### Resolving a session conflict

If both the session home and saved login moved, or their identities drifted, ccswap blocks switch/add/remove/run for that account by design. First make sure no Codex process uses that session home. Then move `<backup root>/codex/sessions/<N>-<email-slug>/` and, if present, its sibling `.<N>-<email-slug>.stale.json` (an interrupted credential update) **out of the `sessions/` directory**, keeping them if you want their history and evidence. Run `codex login` for a fresh login, then `ccswap codex add`, or remove the saved slot with `ccswap codex remove N`. Do not move a live or uncertain home to bypass its guard. Finished run records under the home's `runs/` are kept; a damaged record keeps the account uncertain until it is removed.

The backup root is `~/.local/share/claude-swap/` on Linux/WSL, or `<XDG_DATA_HOME>/claude-swap/` when `XDG_DATA_HOME` resolves to an absolute path (a leading `~` is expanded; empty/relative values use the default). Windows and macOS use `~/.claude-swap-backup/`. The folder suffix is the normalized email slug, so use the existing folder name rather than guessing it.

### Remaining risks

A foreign writer launched manually with `CODEX_HOME=<session home>` is outside the safety model. Process scans guard against observed writers but cannot promise safe token rotation against arbitrary external tools. If such a writer rotates that home while ccswap refreshes the inactive account, the refreshed login is kept in the saved backup and the account reports a conflict for explicit resolution. Shared config can change after preflight, and a remote token rotation that Codex never durably saved before a crash cannot be recovered. Likewise, if neither the session home nor the saved backup can be written after ccswap refreshed an inactive login (for example, a full disk), the new token is lost. The custody checks protect against accidents and crashes, not a hostile process running as the same user.


Use `ccswap codex redeem-reset NUM|EMAIL` to explicitly spend one banked reset for any saved ChatGPT account; this never happens automatically. The command selects the earliest-expiring available card and shows its expiry in the confirmation (`--yes` skips it and is required with `--json`). It sends exactly one redemption request for that selected card, never retries the POST, and re-reads usage afterward. If card details cannot be read, it refuses to spend an unspecified card. `reset` means accepted, with confirmation reported separately; `nothing_to_reset` keeps the card, `no_credit` means none is available, and `already_redeemed` means the card was already used. Check uncertain outcomes with `ccswap codex usage` before retrying.

When session mode is present, an explicit reset uses the selected default/backup access token and never rotates credentials in the POST. A still-valid backup token can redeem while that account has a live session. A 401 can refresh only through the guarded inactive-account path; live, uncertain or conflicting sessions refuse that refresh. The final POST rechecks account identity, session custody and credential consistency under the account-store lock. Uncertain/conflicted state or a pending credential transaction cancels redemption. An unreadable default login prevents refresh reconciliation before it can write.
