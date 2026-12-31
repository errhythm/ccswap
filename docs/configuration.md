# Configuration, backup and sharing

## Configuration

Tool preferences live in `settings.json` in the backup root; `ccswap config` reads and edits it with validation, so you never have to find the file or guess valid ranges. To keep a `settings.json` under version control untouched, create an untracked `settings.local.json` beside it: it overrides `settings.json`, and edits are then written to it alone.

```bash
ccswap config                              # list effective settings ("(default)" = not set)
ccswap config get autoswitch.threshold
ccswap config set autoswitch.threshold 80  # validated: rejects out-of-range values loudly
ccswap config set ui.quotaDisplay remaining  # count down from 100%
ccswap config set ui.quotaLabels none        # show a plain percentage in either direction
ccswap config set ui.view codex             # combined (default), claude, or codex
ccswap config set ui.mask on                # hide emails and org names in the TUI, mod and statusline
ccswap config set ui.starPrompt off          # stop asking for a GitHub star after a switch
ccswap config set ui.orgTag on              # [org] tag on every account; auto (default) only where emails repeat; off
ccswap config set credentials.backend file  # macOS headless/SSH: never use the Keychain
ccswap config set updates.check off         # stop the daily PyPI check for a newer release
ccswap config set telemetry.enabled on      # opt in to anonymous usage stats (off by default; see privacy.md)
ccswap config set run.shareHistory on       # make --share-history the default for ccswap run
ccswap config set run.autoPick on           # bare ccswap run in an unmapped directory picks the least busy account
ccswap config set run.failClosed on         # exit 3 instead of falling back to the default login (implies auto-pick in unmapped dirs)
ccswap config set run.reservePercent5h 8    # 5h headroom pct reserved per live session during auto-pick (0 to 50, default 0)
ccswap config set run.reservePercent7d 2    # 7d headroom pct reserved per live session during auto-pick (0 to 50, default 0)
ccswap config set autoswitch.model Fable   # per-model switching (see "auto"); Fable,Opus for several
ccswap config set autoswitch.threshold5h 85 # 5h gate; unset inherits autoswitch.threshold
ccswap config set autoswitch.threshold7d 70 # weekly gate, independent of the 5h one
ccswap config set autoswitch.modelThresholds Fable=40  # Fable gate; Fable=40,Opus=60 for several
ccswap config set autoswitch.weeklyCaps 3=60  # auto-switch treats slot 3 as full at 60% of its week
ccswap config set autoswitch.codexThreshold 85  # Codex Weekly gate on its own (unset: threshold7d)
ccswap config set autoswitch.weeklyThreshold 97  # 7d/model gate when threshold7d/modelThresholds are unset
ccswap config set autoswitch.homeAccount you@work.com  # auto-switch returns here once it recovers (number or email)
ccswap config set autoswitch.creditFallback 3  # once every account is spent, use slot 3's extra-usage credits (number or email)
ccswap config set autoswitch.windows 5h    # switch on the session window only; 7d for weekly-only, both to reset
ccswap config set autoswitch.warmupFiveHour true  # opt-in Claude warming; uses quota
ccswap config set autoswitch.codexWarmup true  # opt-in Codex warming in ccswap codex auto; uses quota
ccswap config set autoswitch.codexWarmupWeekly true  # opt-in: start unstarted Codex weekly windows; uses quota
ccswap config set autoswitch.refreshAheadMinutes 30  # opt-in: refresh the active Claude login 30 min before expiry (10 to 240)
ccswap config set autoswitch.antigravity true  # opt-in: ccswap auto also switches the Antigravity login
ccswap config set autoswitch.codex true  # opt-in: ccswap auto also switches Codex and alerts on credit spend
ccswap config set autoswitch.antigravityWarmup true  # opt-in Antigravity Gemini 5h warming; uses quota
ccswap config set usage.wasteWarning true   # opt-in: warn before a weekly window resets with quota unused
ccswap config set usage.wasteWarningHours 6 # warn within this many hours of the reset (1 to 168)
ccswap config set usage.wasteWarningPct 40  # and only when at least this pct is unused (1 to 100)
ccswap config set usage.headerProbe true    # opt-in: setup-token usage via a 1-token request (see add-token)
ccswap config set usage.fableProbe true     # opt-in: also their Fable weekly limit, via a 1-token Fable request
ccswap config set usage.requestLog true    # opt-in: log one line per usage request (slot, token tag, request id, cf-ray)
ccswap config set usage.resetGrants true   # opt-in: show Claude banked resets, read every 6 hours as Claude Code
ccswap config set history.enabled off      # stop recording usage history (on by default; see commands.md)
ccswap config set history.retentionDays 400  # delete monthly history files older than this (1 to 3650)
ccswap config set notify.command 'notify-send "$CCSWAP_TITLE" "$CCSWAP_MESSAGE"'  # run on auto-switch events (see auto-switching.md)
ccswap config set notify.events switch,error  # which events run it; default switch,account-quarantined,account-exhausted,all-exhausted,switch-blocked,agy-recovery-required,relogin-required,error,spend-active,spend-increase,codex-credits-spent,codex-credit-override,codex-restart-needed
ccswap config set notify.spendStepUsd 10   # spend-increase fires every 10 (account currency) of extra usage
ccswap config set autoswitch.creditFallbackAllowUnlimited true  # let creditFallback park on an account with no monthly cap
ccswap config set guard.blockThreshold 95  # extra-usage guard trips at 95% while overage is allowed (see guard.md)
ccswap config unset autoswitch.threshold   # back to the default
ccswap config path                         # the file `set` writes
```

`ccswap config --help` lists every key with its valid range and default. Hand-editing the file still works — `ccswap config` is just a safer front door, and it points out any key in the file that nothing reads (a typo, say); `ccswap auto` logs the same keys when it starts. `list` and `get` take `--json` for scripting.

For `ccswap run`, `run.autoPick` picks the least busy account in unmapped directories, while `--auto-pick` forces auto-pick for one launch and bypasses directory mappings. Setting `run.failClosed` (or passing `--fail-closed`) implies auto-pick in unmapped directories and exits with code 3 instead of falling back to the default login when no account has room, a mapped account is missing, or the picker fails (including when `--require-session` is also set). Pass `--quiet` to hide informational notices on stderr; warnings and errors still print. `run.reservePercent5h` and `run.reservePercent7d` reserve headroom per live session on 5h and 7d windows in the first pass. Selection caps first-pass thresholds at `guard.blockThreshold` (default 98); in fail-closed mode, if every known account is at or above the first-pass line, a second tier checks accounts with known usage below `guard.blockThreshold` (so fail-closed can start sessions above `autoswitch.threshold`) while keeping per-window overrides stricter than `autoswitch.threshold`, and unknown-usage accounts are used only when no known account qualifies in either tier. See `session-mode.md` for details.

## Quota direction and labels

Open **Settings → General** in the macOS menu bar, or **Settings → Display** in the dashboard. **Quota display** chooses whether a window counts up as quota is used or counts down as quota runs out. Under **Quota labels**, toggle **Used** and **Left** to choose the words that appear after the number. Each quota window shows one percentage.

| Quota labels | Count up | Count down |
| --- | --- | --- |
| Neither | 88% | 12% |
| Used | 88% used | 12% |
| Left (default) | 88% | 12% left |
| Both | 88% used | 12% left |

The same preferences apply to all providers and accounts. The switch point follows the chosen direction too. A switch point of 90% used appears as **10%** when counting down with labels off. Setting it to **15%** in that view switches at 85% used.

To save a direction from the CLI, set `ui.quotaDisplay` to `used` (the default) or `remaining`. Set `ui.quotaLabels` to `none`, `used`, `left`, or `both`. The running menu bar and dashboard pick up changes automatically. For a one-time direction override, put `--used` or `--remaining` before the command, for example `ccswap --remaining list`. Stored history and JSON report percent used.

## Backup and migration

Move account data between machines or back it up:

```bash
ccswap export backup.cswap                    # All accounts to a file
ccswap export backup.cswap --account 2        # One account
ccswap export backup.cswap --full             # Include full ~/.claude.json and credential object (same-PC backup)
ccswap import backup.cswap                    # Skips accounts that already exist
ccswap import backup.cswap --force            # Overwrite existing
```

The export file is plaintext JSON and, by default, carries only each account's own login — machine-shared MCP/plugin OAuth tokens and the device token stay on the source machine (`--full` keeps everything, for same-PC backups). If you need encryption, pipe through your tool of choice (e.g. `ccswap export - | gpg -c > backup.gpg`).

If an imported account is the one you're currently logged in as, activate the imported credentials with `ccswap switch N --force` (a plain `switch` to the current account is a safe no-op and won't touch the import).

## Share usage readings between machines

Machines that hold the same accounts can end up spending one usage-endpoint budget: when they share a login (moved between them with `export`/`import`, so the same token is live on each), or when the account's usage requests are limited per account rather than per token. Their polling then adds up. `import-usage` lets one machine poll and hand its readings to the others:

```bash
ccswap list --json | ssh laptop ccswap import-usage - --hold 600
```

### How it works: matching, holds & when a hold ends

The input is `ccswap list --json` output (merged or `--provider claude`). Each row with `usageStatus: "ok"` is matched to a local account by email and organization, and adopted when it is newer than the reading already stored. Its age comes from `usageAgeSeconds`, so the two machines' clocks never have to agree; a script that delays the hand-over should add the delay to that field. `--hold SECONDS` keeps every collector on the receiving machine (`list`, `status`, `auto`, the dashboard, the menu bar) from fetching those accounts for that long, and the held reading stays trusted for switch decisions meanwhile. A hold never runs past the reading's earliest window reset (per-model windows included), nor past an hour after the reading was taken. Renew it with each hand-over, or lift it early with `--hold 0`; when it lapses, the machine goes back to fetching for itself.

## Cross-provider burn routing (`burn`)

Configure opt-in cross-provider expiring-credit routing with `ccswap config set` and `ccswap burn add-peer`:

- `burn.enabled` (default `false`): activate cross-provider burn routing once at least 2 peers are configured. Peers with remaining weekly quota at or above `burn.minUnusedPct` (and at least 2% burnable headroom before their weekly gate) are ranked earliest-reset-first (EDF). Driving accounts shown in status are advisory; T3 Code selects the peer instance and model while each provider launcher or autoswitch manages account selection.
- `burn.homePeer` (default unset): preferred peer id to return to when no eligible peer has urgent remaining weekly quota (and used as tie-breaker on equal reset timestamps).
- `burn.minUnusedPct` (default `15`, range `5`-`95`): minimum remaining weekly percentage (actual weekly units, including under Claude `weeklyCaps`) before treating a peer as urgent.
- `burn.minUrgencyGain` (default `10`, range `0`-`100`): minimum daily burn-rate lead (`burnablePct / max(daysLeft, 0.25)`) required to switch between two urgent peers whose resets are within a rolling 1-hour window (unlike Claude's within-provider clock-hour bucketing or Codex's exact-timestamp comparison); an urgent peer resetting at least 1 hour sooner preempts unconditionally once `burn.minHoldSeconds` elapses.
- `burn.minHoldSeconds` (default `1800`, range `0`-`86400`): minimum seconds to hold an active usable peer before switching again (bypassed immediately if the active peer becomes ineligible, drops out of urgency while another peer is urgent, or an urgent peer resetting at least 1 hour sooner expires within the hold window).
- `burn.manualOverrideCooldownSeconds` (default `7200`, range `0`-`604800`): seconds to pause T3 Code sync after detecting a manual edit to `defaultModelSelection`.
- `burn.t3Sync` (default `false`): atomically reconcile `defaultModelSelection` and `fallbackModelSelection` in T3 Code's `settings.json`.
- `burn.t3SettingsPath` (default `~/.t3/userdata/settings.json`): override path to T3 Code's `settings.json`.
- `burn.peers`: managed via `ccswap burn add-peer` / `remove-peer` / `list-peers`. Add `burn-switch` to `notify.events` to receive notifications when the default peer switches.
