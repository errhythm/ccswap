# Commands

## Switch accounts

Rotate to the next account:

```bash
ccswap switch
```

Or switch to a specific account:

```bash
ccswap switch 2
ccswap switch user@example.com
ccswap switch dev                # or by alias, once set with `ccswap alias 2 dev`
```

Not sure which one? `ccswap list` is the dashboard — every account's quota usage and reset times at a glance:

```bash
ccswap list
```

Or ccswap auto-picks by remaining quota — `ccswap switch --strategy best` (most quota left), `--strategy next-available` (skip rate-limited accounts), or `--strategy consume-first` (the account with quota left whose weekly limit resets soonest, so none of it expires unused; falls back to `best` when no reset time is known).

**Note:** You usually don't need to restart — on Linux/Windows the new account is picked up automatically, and on macOS after the Keychain cache expires. To apply it instantly, restart Claude Code or reopen the VS Code extension tab. See [Restarts and session behavior](how-it-works.md#restarts-and-session-behavior) for the per-platform details.

## Freehand ChatGPT accounts

Freehand 0.2.2 saves multiple ChatGPT sign-ins but has no command to select a saved
one. Install `uv tool install "ccswap[freehand]"` or try the extension without
changing your installed tools: `uvx --from "ccswap[freehand]" ccswap freehand list`.
The extra pins the `freehand-ai` library because the store and its refresh lock
are internal APIs. Use it only with a matching Freehand 0.2.2 profile.

**Check what will be shared before switching.** Freehand chooses an account for
each model request, not per conversation. `login` and `switch` affect **every**
ChatGPT session in the same `FREEHAND_HOME` (default `~/.freehand`). This includes
open terminals and background tasks. Wait until they are idle and avoid concurrent
sign-ins or sign-outs. The next request uses the selected account's plan and can
send earlier messages, code, attachments and tool results under that identity.
Only switch if that is appropriate for all those conversations. Use separate
Freehand profiles instead if the accounts need different data boundaries.

```bash
ccswap freehand list                 # * marks the active account
ccswap freehand login                # Freehand's browser flow; adds and activates a sign-in
ccswap freehand switch 2             # asks before changing the profile
ccswap freehand switch me@example.org
ccswap freehand status --json
```

`login` (alias `add`) runs Freehand's `login --new-account` and accepts
`--no-browser`. A switch selects a saved sign-in by number or exact email. Use a
number for duplicate emails. Signed-out registrations keep their numbers but
cannot be selected. `list`, `status` and `switch` accept `--json`; switching with
`--json` or without a terminal requires `--yes` to acknowledge the profile-wide
change. Listing and switching are local and do not check with OpenAI whether a
saved sign-in is still valid.

No restart or session copy is needed. This does not synchronize history with
ChatGPT.com. Freehand owns sign-in, storage, refresh and logout. ccswap uses its
store to change only the active selection and keeps no backup of these accounts.
The optional Freehand tab appears in `ccswap` (Overview, Switch and Watch). Select
an inactive account and confirm to switch. Sign-in stays in the CLI. There is
no remove, disable, automatic rotation, failover or quota polling for Freehand.

**No Codex installation or sign-in is needed.** The dashboard shows local model
calls and input/output tokens for the profile, summed across sessions active
in the last seven days. As with `freehand stats --days 7`, these are the full
counters for those sessions, not just calls inside that window. The dashboard
reads only session metadata, not transcripts or other tools' logs. Sessions may
span sign-ins and include other connections. The numbers are not attributed to
the currently active account. They are not a subscription balance: see
[ChatGPT Settings → Usage](https://chatgpt.com/settings/usage) for plan and
app limits. A Codex quota is not a Freehand quota, even for the same email.

## Refresh expired tokens

If a saved account's login expires, renew it without switching to it. A switch to an account whose saved login has expired is refused, `--force` included, because it would sign Claude Code out:

```bash
ccswap relogin 2      # NUM, EMAIL or alias
```

`relogin` runs `claude auth login --email <the account's email>` in a temporary Claude profile, so the browser sign-in never touches the live login. ccswap saves the new login to the slot only when it is the same email and organization. It also asks Anthropic whose token it is, and refuses one that belongs to another account; if that lookup can't be reached, it saves anyway and says so. A refused login leaves the slot unchanged, and so does a switch to that account during the sign-in. The temporary profile and its Keychain entry are deleted afterwards. If the terminal is closed during the sign-in, `ccswap purge` removes what is left. A `ccswap run` session for that account picks up the new login when it next starts.

The active account is refused, because its login belongs to Claude Code. For that one, run `/login` in Claude Code as the account, then:

```bash
ccswap add
```

This updates the stored credentials without creating a duplicate.

## Add an account from a raw token or API key

If you only have a long-lived setup-token (e.g., produced by `claude setup-token`)
or a Console API key (`sk-ant-api03-...` workspace key, `sk-ant-usr-...` personal
key, or a service-account key) and you don't want to log in via the browser
flow first — useful on headless servers or when receiving a token from another
machine — register it directly. The token type is auto-detected:

```bash
ccswap add-token sk-ant-oat01-...             # OAuth setup-token
ccswap add-token sk-ant-api03-...             # API key (any Console key family)
ccswap add-token sk-ant-oat01-... --slot 3
ccswap add-token - --slot 3                   # read token from stdin
ccswap add-token --email user@example.com     # optional label override
```

`--email` is optional; omitted values use `setup-token-{slot}@token.local`
(or `api-key-{slot}@token.local` for API keys). No Anthropic API calls are made.

**Setup-token usage.** Setup-tokens show `usage unavailable` by default, because the
usage endpoint does not answer them (their scope is inference-only). With
`ccswap config set usage.headerProbe true`, ccswap reads their 5h/7d utilization from
the rate-limit headers of a 1-output-token Haiku request, sent at the normal poll
cadence. `ccswap config set usage.fableProbe true` adds Fable's weekly window from a
second 1-output-token Fable request per poll (the headers report a model's own weekly
limit only on that model's responses; an account without Fable access shows no Fable
row). Once that window is used up, ccswap keeps the row and sends no Fable request
until it resets. Each probe is a real (tiny) request on that account's subscription,
which is why both are off by default. Other per-model windows and extra-usage spend
are not in those headers; a reading missing the 5h or 7d window (or a window
`autoswitch.model` names; Fable's needs `usage.fableProbe`) is shown but not used for
auto-switching.

**API-key accounts.** Any bare `sk-ant-...` value that is not an OAuth token
(`sk-ant-oat...`) registers a managed API-key account (the kind Claude Code uses
after `/login` with a key) rather than an OAuth setup-token. It switches like any
other account; since API keys have no subscription quota, they show no usage and the
usage-aware `switch` strategies never skip them as rate-limited. Create personal and
service-account keys scoped to a single workspace: a multi-workspace key needs an
`anthropic-workspace-id` header on every request, which Claude Code does not add for
a stored key.

## Command reference

```bash
ccswap run 2                     # Run an account in this terminal only (session mode)
ccswap auto                      # Auto-switch when nearing rate limits (see [auto-switching.md](auto-switching.md))
ccswap auto --install-service    # Keep auto-switch running via launchd (macOS)
ccswap codex list                # List saved Codex CLI accounts
ccswap hub install               # Serve quota to T3 Code as a CLIProxyAPI hub (see [hub.md](hub.md))
ccswap hub key                   # Print the hub's management key
ccswap codex switch 2            # Switch the file-backed Codex login
ccswap codex resume              # Finish a switch a running session held up, then run 'codex resume'
ccswap config                    # Show or edit settings (see [configuration.md](configuration.md))
ccswap list                      # Every provider's accounts with quota and reset times
ccswap list --provider codex     # Restrict to one provider (claude|codex|agy|all, any registered provider)
ccswap list --token-status       # Add source-labelled OAuth token diagnostics
ccswap list --sort reset         # Soonest reset first; 5h or 7d sorts by that window only
ccswap list --usable-first       # Usable accounts first, then those at a limit by when they free up
ccswap status                    # Show current account
ccswap add --slot 3              # Add account to a specific slot (asks before it overwrites or moves)
ccswap add --alias dev           # Add account and give it a short alias
ccswap remove 2                  # Remove an account
ccswap relogin 2                 # Renew a saved account's login without switching
ccswap disable 2                 # Hold an account out of auto-rotation (keeps its login)
ccswap enable 2                  # Return a disabled account to rotation
ccswap standby 3                 # Use account 3 only when no regular account qualifies
ccswap standby 3 --unset         # Make it a regular account again
ccswap standby                   # List standby accounts (ccswap codex standby / ccswap agy standby for the others)
ccswap alias 2 dev               # Give an account a short alias (usable anywhere NUM|EMAIL is)
ccswap alias 2 --unset           # Remove an account's alias
ccswap alias                     # List all aliases
ccswap move 2 1                  # Assign an account to a slot (relocates to an empty slot, swaps if taken)
ccswap history                   # Weekly usage over time per account, and when each would hit 100%
ccswap history --days 14 --provider codex --json  # Longer look-back, one provider, machine-readable
ccswap unclaimed                 # List stashed credential entries (slot + why they were stashed)
ccswap unclaimed --purge ID      # Drop one (deletes its bytes; recover with /login + `ccswap add`)
ccswap tui                       # Interactive dashboard (also: bare `ccswap`)
ccswap tui --auto                # Dashboard, opened on the Claude Code auto-switch view, LIVE
ccswap watch                     # Dashboard, opened on the live watch page
ccswap upgrade                   # Upgrade ccswap to the latest version, and the Claude Code mod if it's on
ccswap purge                     # Remove all ccswap data
```

`ccswap codex redeem-reset NUM|EMAIL [--yes] [--json]` explicitly redeems one
banked reset for a saved ChatGPT account (see [Codex](codex.md)).

**Claude banked resets.** `ccswap config set usage.resetGrants true` adds each
Claude account's banked limit resets to `list`, the dashboard and the menu bar:
how many it holds and when the earliest one expires. The usage endpoint reports
them only to Claude Code, so that request names the installed Claude Code version
(`claude --version`) as its client. Each account asks at most once every 6 hours,
or sooner once the earliest reset it reported has expired, and the readings in
between keep the last answer. A failed ask also waits 6 hours, in every ccswap
process on the machine (`reset-asks.json` in the backup directory records them). Without `claude` on the PATH nothing is asked or
shown. Setup-token accounts never show them, since the usage endpoint does not
answer those. It is off by default because ccswap otherwise identifies as itself.
ccswap only shows these resets; use one from Claude Code.

**More from the usage endpoint.** `ccswap list` also shows four things the endpoint reports. A `$$` row says why extra usage is off, such as `off   (out of credits)`. A `(!)` on the `$$` row means the spend limit is reached. The row for the limit that binds now ends in `binding`, and a per-model row ends in `max 50% of 7d` when that model may use only that much of the weekly limit. An `Early` row appears for 24 hours when a window reset well before its due time. These fields are also in `list --json`, see [json.md](json.md).

**Use plan.** `ccswap list` ends each account's usage rows with a `use` row that turns "burn the account whose weekly limit resets soonest, switch only to one with headroom in both windows" into one label. `now   7d resets soonest` marks the account to use now: both its windows are under the auto-switch thresholds (`autoswitch.threshold` and friends, 90% by default) and its weekly limit resets first, so what it leaves unused is lost soonest. When no account has a known weekly reset it reads `now   most headroom`. Standby accounts are never picked, and ties go to the active account. `after 14:30   5h at 95%` means the 5h window is at or past its threshold and frees up at that time; `after 14:30   limit reached` is a refused setup-token probe. With both, the later time wins. The thresholds, watched models, weekly caps and `autoswitch.windows` are the ones `ccswap auto` uses, and apply only to the windows it watches; a window at a real 100% blocks or waits whatever `autoswitch.windows` says. With several full windows, `until` is the last reset. `blocked until Dec 9 08:00   7d full` means the weekly limit is full until that reset, or the account's `autoswitch.weeklyCaps` cap is reached; a model you watch with `autoswitch.model` shows its name instead, such as `Fable full`. `~35% of 7d unused at reset Dec 9 08:00` means the account has room but is not the one to use now, and at its pace about that much of the week will go unused. `later` is any other account with room, including one whose weekly window is past its threshold but not full. Disabled accounts, and accounts without a fresh reading, show no `use` row. A window whose reset has passed counts as not full. The same label is in `list --json` as `usePlan`, see [json.md](json.md).

### Usage history

Every time a usage store keeps a new reading (Claude, Codex and Antigravity alike), ccswap appends one row to a monthly file, `history/usage-YYYY-MM.jsonl`, under that provider's backup directory (`history/` in the backup root for Claude, `codex/history/`, `agy/history/`). A row is written only when the windows changed, plus a heartbeat every 6 hours so "held steady" differs from "nobody checked". It holds the time, provider, slot number, a stable id that is a hash, never an email, the time of that account's previous check, and each 5h and weekly window's percent and reset time. No emails, no tokens, no extra requests. Files and the directory are owner-only. Turn recording off with `history.enabled`, and bound the disk use with `history.retentionDays` (see [configuration.md](configuration.md)).

`ccswap history [--provider claude|codex|agy|all] [--days N] [--json]` reads those rows (no network, no credentials). Per account and weekly window it prints a sparkline of the last N days (default 7), the latest percent, the time to reset, and a projection. The projection takes the average burn rate over the current weekly cycle's readings inside the last N days and says when the window would hit 100%, and whether that is before or after its reset. It needs two readings at least an hour apart; before that it prints "no pace yet". A rate that is flat or falling prints "not climbing". `--json` returns `{"schemaVersion", "days", "rows", "projections"}`.

```text
Weekly usage, last 7 day(s)
  claude #1      ▁▁▂▂▃▃▃▄▄▅▅▅▆▆▆▆▇▇▇▇  71.0%  resets in 1d 6h; 14.2%/day, full in 2d 0h after the reset
```

### Provider commands

`ccswap <provider> <verb>` addresses one provider by its registry id (`claude`,
`codex`, `agy`, and any provider added later). Bare commands such as
`ccswap switch` or `ccswap list --provider claude` still mean Claude Code, and
`ccswap claude <verb>` is the explicit spelling (`ccswap claude list` lists only
Claude Code).

The verbs follow the provider's capabilities:

- `add`, `list`, `status`, `usage` and `remove NUM|EMAIL [--yes]` for every provider.
- `switch NUM|EMAIL [--json]` where the provider can switch accounts.
- `switch [--strategy best|next-available|consume-first]` with no target only where
  the provider has rotation strategies; otherwise a target is required.
- `disable NUM|EMAIL` and `enable NUM|EMAIL` only where the provider can hold an
  account out of rotation.

Codex keeps its own parser (`run`, `redeem-reset`, and so on).
OpenCode Ultra (`ccswap opencode-ultra`) also keeps its own parser (`login`, `run`,
`doctor`, `record-402`, and so on); see [OpenCode Ultra accounts](opencode-ultra.md).

### Cross-provider burn routing (`ccswap burn`)

Rank an explicit opt-in pool of interchangeable models (`claude`, `codex`, `agy`) by earliest weekly reset first (EDF) among peers with remaining weekly quota above `burn.minUnusedPct` and at least 2% headroom before their weekly gate, and optionally keep T3 Code's `defaultModelSelection` and `fallbackModelSelection` pointed at the soonest-expiring peers:

```bash
ccswap burn add-peer neon --provider agy --instance antigravity --model gemini-4-neon --option thought_level=high
ccswap burn add-peer claude --provider claude --instance claudeAgent --model claude-opus-5-5
ccswap burn add-peer codex --provider codex --instance codex --model gpt-6.3-astra --option reasoningEffort=high
ccswap burn list-peers [--json]
ccswap burn remove-peer <id>
ccswap burn status [--cached] [--json]
ccswap burn sync [--dry-run] [--cached] [--json]
ccswap burn clear-override [--json]
```

Only models explicitly added with `add-peer` are ever evaluated. Providers not listed in `burn.peers` are ignored. When `burn.enabled` and `burn.t3Sync` are enabled, `ccswap auto` runs the burn coordinator on its own side loop using cached readings and never modifies `projectSettingsOverrides` or started T3 threads. If you manually edit `defaultModelSelection` in T3 Code, `ccswap` pauses sync for `burn.manualOverrideCooldownSeconds` (or until you run `ccswap burn clear-override`).
