# Automatic switching before you hit a rate limit

Let ccswap watch your usage and switch for you. When the active account's 5-hour or 7-day window reaches the threshold (default 90%), it switches to the account with the most quota left — before you hit the limit, and safe to run while Claude Code is working:

```bash
ccswap auto                     # foreground loop, polls every 60s
ccswap auto --threshold 80      # switch earlier
ccswap auto --model Fable       # also switch when the Fable weekly limit is hit
ccswap auto --once              # single check-and-switch, for cron/scripts
ccswap auto --dry-run           # log what it would do, never switch
ccswap auto --strategy consume-first   # burn the soonest-resetting account first
ccswap auto --antigravity       # also switch the shared Antigravity login
ccswap auto --codex             # also switch Codex and alert when it spends credits
```

## Optional five-hour window warming

A fresh five-hour window starts with a real request. To start idle Claude
accounts' windows before you need them, explicitly enable warming:

```bash
ccswap config set autoswitch.warmupFiveHour true
ccswap auto --once --dry-run     # preview eligible accounts; no warmup requests
ccswap auto                     # keep running for automatic warming
```

Disable it with `ccswap config set autoswitch.warmupFiveHour false`. Restart
an already running auto process after changing this setting. It is **off by
default**, applies only to Claude, and sends real subscription requests.
Antigravity has its own switch, `autoswitch.antigravityWarmup`; see
[Antigravity accounts](antigravity.md#five-hour-warm-up).
The fixed prompt is `Reply OK.`, using the `haiku` model alias and one turn;
Claude Code's normal request overhead still applies. It does not create
additional quota or promise that every model-specific window will start.
The request runs through `claude -p` signed in with that account's plan, so
it counts against the plan's usage limits and is not billed at API rates
([Anthropic: Agent SDK and `claude -p` with your plan](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)).
Each account gets at most one warmup request per five hours. If the request
fails, ccswap logs `warmup unconfirmed` (or `warmup skipped or failed` when it
times out) and still waits the five hours.

While enabled, each auto check looks at cached readings (at most once a minute)
and sends at most one warmup request per check. Normal usage polling and its
backoff remain in charge: warming never forces a usage refresh. Disabled,
API-key, incomplete, or unidentifiable accounts are skipped. A running window
is skipped even at 0%. Usage must be no more than two minutes old, read after
the previous reset, and show weekly headroom; exhausted Haiku limits also
prevent warming. Unknown or expired access tokens are skipped rather than
refreshed by warming. This conservative policy can delay warming when usage
is unavailable or polling is slow.

The request runs in a disposable profile and working directory, with no shared
user/project settings, tools, skills, MCP servers or user hooks. The child
receives only the verified access token; no refresh token is copied or spent,
and the global login is not switched. Administrator-managed Claude policies
still apply, including managed hooks and routing: enable warming only where
those policies permit unattended requests. The CLI must support the flags
listed in [its reference](https://code.claude.com/docs/en/cli-reference).

`warmup` events appear in the auto log and JSONL output. A completed CLI request
is not independent verification of the server's new reset time; subsequent
normal quota polling supplies that reading. Before launching, ccswap records
an account-and-organization guard in `warmup.json` in its data directory.
Concurrent auto processes share it, and slot renumbering does not bypass it.
Timeouts, crashes and unsuccessful responses conservatively retain the guard
for five hours plus the one-minute request timeout. Do not delete this file
to retry an uncertain request. Guards are local to this machine.
Warming is synchronous: the identity probe has a five-second timeout and the
request a one-minute timeout, delaying the next auto-switch check. CLI wrappers
may have child processes that outlive that timeout and delay cleanup further;
the persistent guard still prevents retries.

### Codex accounts

Codex has its own switch, so turning on Claude warming never spends Codex
quota:

```bash
ccswap config set autoswitch.codexWarmup true
ccswap codex auto --once --dry-run   # logs "would warm five-hour window"; sends nothing
ccswap codex auto                    # keep running for automatic warming
```

It is **off by default** and runs only inside `ccswap codex auto`, never in
the Antigravity engine. Each check (at most once a minute) sends at most one
small streamed request (`store: false`) to the same ChatGPT backend that
`ccswap codex usage` reads, using the saved access token. Only ChatGPT logins
qualify: API-key, disabled and session-held accounts are skipped. The cached
usage must be at most two minutes old with no error, the weekly window must
be under 100%, and the 5h window must be idle: read after its reset, or at 0%
with a reset a full five hours away (how Codex reports a window nobody has
started).

Warming never refreshes a Codex token, because Codex rotates refresh tokens
and a second refresh could lock the account out. An access token that has
expired, or expires within a minute, is skipped until normal usage polling
refreshes it. A 401 answer backs that account off for ten minutes. Under the
store lock, ccswap checks again that no session holds the slot, that it is not
disabled, and that its login still matches the account's email and workspace.
The guard is `codex/codex-warmup.json` in the ccswap data directory, keyed by
a hash of the ChatGPT workspace, user and email, and written before the
request. Timeouts and other failures keep it for five hours plus the
one-minute timeout, and so does a 403 (often a challenge page or a plan
without Codex). Only a 401, which spends nothing, releases it. A response
stream is read for about one minute in total (each wait for data gives up after 10 seconds).
A corrupt guard file stops warming rather than allowing a send. Response
bodies are never logged.

The **weekly** window has a separate setting. It sends the same request when
an account's weekly window has not started, so its seven days begin now rather
than at first use:

```bash
ccswap config set autoswitch.codexWarmupWeekly true
```

It is also off by default, works with or without `codexWarmup`, and covers
weekly-only plans. The rules above apply, except for which window must be idle:
the weekly one must be at 0% with a reset a full seven days away, or read after
its reset, and the 5h one only has to be under 100%. One request starts both
windows, and the two settings share the guard, so an account gets at most one
request per five hours.

## Optional refresh ahead of expiry

Claude Code refreshes its login in the last five minutes before the access
token expires. With many sessions on one login, every session reaches that
window at the same moment, and a refresh that the server accepted but that
never got saved (a killed process, a Keychain write that timed out) can revoke
the whole login for all of them. To have `ccswap auto` refresh the active login
earlier, while no session is racing for it:

```bash
ccswap config set autoswitch.refreshAheadMinutes 30   # 10 to 240; unset is off
```

It is **off by default** and applies to the active Claude login only. While it
is on, each auto check looks at the active login's expiry. Once the access
token is within that many minutes of expiring, but before Claude Code's own
five-minute window, ccswap refreshes it once, under the same locks and checks
as the refresh it already does at expiry, and saves the new token to both the
live login and the account's backup. Running Claude Code sessions then find a
fresh token in the store: one that gets a 401 on its old access token reloads
the store instead of refreshing. It costs one refresh per token lifetime, the same as
before; it is only earlier.

It skips the refresh, and leaves it to Claude Code as before, when the login
changed between ccswap's read and its lock (Claude Code or a `/login` got there
first), when the live login is not the one this account's backup holds, when
the Keychain read was degraded, when `CLAUDE_SECURESTORAGE_CONFIG_DIR` is set,
for API keys and setup tokens, for a quarantined account, and for an account
with a live `ccswap run` session. It sends at most one refresh per token:
after a failure it logs a warning and waits for the next token rather than
retrying, because a refresh that timed out may already have used up the old
refresh token. Two cases retry within a minute because no refresh is resent:
when Claude Code or another ccswap command holds the credential lock, and when
the new token reached the backup but the live login write failed (it retries
that write twice on the spot, then copies the backup's new token into the live
login without another refresh, and only while the live login still holds the
token it replaced). The loop wakes up when the window opens even if the poll
interval is longer. A dry run never refreshes. Restart a running auto process after
changing this setting.

Codex and Antigravity are not covered. Codex rotates its refresh token on every
refresh and a running Codex keeps its own copy in memory, so a refresh by
ccswap would leave that copy spent; ccswap never refreshes the active Codex
login. Antigravity refreshes its own login.

## Warning before unused quota is lost

Quota left in a weekly window is lost when it resets. To get a heads-up, turn on the opt-in warning:

```bash
ccswap config set usage.wasteWarning true
ccswap config set usage.wasteWarningHours 6   # default: warn within 6 hours of the reset
ccswap config set usage.wasteWarningPct 40    # default: only if 40% or more is unused
```

While `ccswap auto` runs, or the menu bar with auto-switch enabled, each saved Claude account whose weekly window resets within that many hours with at least that much unused produces one `waste-warning` event, for example `Account 2 (x@y) resets in 3h with 58% unused`. The menu bar shows it as a notification. Each account is warned once per weekly reset, and the record is kept in `autoswitch_state.json`, so a restart does not repeat it. The check reads usage the loop already polled and never adds requests. It does not change which account is active.

## Notifications

`ccswap config set notify.command '<shell command>'` runs that command when auto-switch reports something you would want to hear about away from the terminal. It works for Claude Code, Codex and Antigravity, from `ccswap auto`, `ccswap codex auto` and the menu bar alike. ccswap has no delivery service of its own: the command is the transport, so it can reach a phone, a chat channel or the desktop.

The command runs through `/bin/sh -c` (`cmd.exe` on Windows) with:

- the event's [`--json` payload](json.md), plus a `provider` field, on stdin;
- `CCSWAP_EVENT` (the kind, such as `switch`), `CCSWAP_PROVIDER` (`claude`, `codex` or `agy`), `CCSWAP_TITLE` (such as `Codex: Auto-switched account`) and `CCSWAP_MESSAGE` (the line `ccswap auto` prints) in the environment.

`notify.events` picks the kinds, comma-separated. The default is `switch,account-quarantined,account-exhausted,all-exhausted,switch-blocked,agy-recovery-required,relogin-required,error,spend-active,spend-increase,codex-credits-spent,codex-credit-override,codex-restart-needed`; you can add `account-unquarantined`, `config-warning`, `waste-warning`, `warmup` and `daemon-reload` (Codex's background server restarted once a running session that had blocked it ended). Leave out `poll`, `sleep` and `no-switch`, which fire on every check. `all-exhausted`, `account-exhausted`, `error`, `switch-blocked`, `agy-recovery-required`, `relogin-required`, `codex-credits-spent` and `codex-restart-needed` fire on every check while the problem lasts, so each distinct message (digits ignored, so a moving reset time still counts as the same) is sent at most once an hour; `switch-blocked` counts once per active account instead, `account-exhausted` once per exhausted slot, `agy-recovery-required` once per Antigravity account (see antigravity.md), `relogin-required` once per Claude account whose login expired or lost credentials, and `codex-credits-spent` (see [codex.md](codex.md#credit-guard)) and `codex-restart-needed` (Codex reached the switch line on an account you already switched away from) once per Codex account. Every other event is sent each time. A dry run sends nothing. The command runs in the background with a 30-second limit, after which it is killed along with anything it started, and a failure is logged and never stops switching. The setting is read when auto-switch starts, so restart it after changing one. Don't end the command with `&`: a background child that keeps the output open makes ccswap wait the full 30 seconds. Each process that runs auto-switch (`ccswap auto` and the menu bar, say) sends its own copy of a repeated event, and a restart forgets which messages it already sent.

### Blocked switch alert

`switch-blocked` fires when the active Claude account has reached its switch threshold (any of its gates) and auto cannot move off it: no other account is in rotation, none has readable usage, none has enough room, or every one that does was skipped. The message names the account, its usage and why each other account was passed over, for example `Account-2 (b@example.com) is at 98% (switch at 90%) and cannot switch: no other account can be activated (Account-1 is in use by a live session)`. The payload carries `active`, `usedPct`, `gate` (the window whose gate tripped, empty for the shared threshold), `gatePct`, `reason` (`no-candidates`, `no-comparison`, `no-qualifying-candidate` or `no-viable-target`) and `candidates` (one `#<number> <status>` per other account, such as `#1 skip-live-session`). It does not fire below the threshold, and not when the same check already reported `all-exhausted` or `error`.

### Spend alerts

Two events watch each Claude account's extra-usage spend. `spend-active` fires when an account starts spending (from 0 to more than 0). `spend-increase` fires each time its spend has risen by at least `notify.spendStepUsd` since the last alert (default 5, in the account's own currency despite the name). The payload carries `used`, `limit` (null when the account has no monthly cap), `currency`, `delta` and `unlimited`.

The last amount seen is saved in `autoswitch_state.json`, so `ccswap auto --once` from cron still alerts, and when `ccswap auto` and the menu bar both run only one of them sends each alert. The first reading of an account only sets the starting point, so turning this on never alerts for spend that already happened. A new billing month starts over from the lower amount. `notify.events` only picks what runs `notify.command`; leave the two kinds out to stop the command getting them. The menu bar shows both as native notifications either way, like its other auto-switch notifications, so silence those in System Settings → Notifications.

For a hard stop rather than an alert, see the [extra-usage guard](guard.md).

Some commands:

```bash
# Phone push via ntfy (install the ntfy app and subscribe to a hard-to-guess topic)
ccswap config set notify.command 'curl -s -H "Title: $CCSWAP_TITLE" -d "$CCSWAP_MESSAGE" https://ntfy.sh/<your-topic>'

# Pushover
ccswap config set notify.command 'curl -s -F token=<app> -F user=<user> -F "title=$CCSWAP_TITLE" -F "message=$CCSWAP_MESSAGE" https://api.pushover.net/1/messages.json'

# Desktop only: macOS / Linux
ccswap config set notify.command 'osascript -e "on run {t, m}" -e "display notification m with title t" -e "end run" "$CCSWAP_TITLE" "$CCSWAP_MESSAGE"'
ccswap config set notify.command 'notify-send "$CCSWAP_TITLE" "$CCSWAP_MESSAGE"'

# Everything, as JSON, to a webhook
ccswap config set notify.command 'curl -s -H "Content-Type: application/json" --data-binary @- https://example.com/hook'
```

## How it behaves & advanced usage

- Runs safely alongside Claude Code: switches take the same credential locks Claude Code uses, so a swap never collides with a token refresh.
- Recent Claude Code versions can stop an open session with "This session belongs to another account" after a switch, and end background agents running in it. `ccswap config set claude.disableAccountDialog true` sets `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1` in the `env` block of Claude Code's `~/.claude/settings.json` so sessions started afterwards carry on without asking; `false` removes the entry again (only one ccswap wrote). Continuing shares the conversation's history with the account switched to, so leave it off if your accounts should not see each other's work. `ccswap auto` mentions the setting when it starts until you set it either way.
- A cooldown (default 5 min) and a hysteresis margin stop it flip-flopping near the threshold: a proactive switch only lands on an account that's below the threshold *and* better than the current one by the margin — a candidate that clears the margin is always taken, but two accounts hovering at the line never ping-pong. When every account is exhausted it keeps checking on a bounded slow cadence, waking sooner for an imminent reset.
- The cooldown starts at every completed switch, including one you make by hand with `ccswap switch`, so auto-switch does not undo a manual choice straight away. Switches away from an exhausted or unreadable account are never delayed by it.
- **Strategies** (`--strategy`, or `ccswap config set autoswitch.strategy`): `best` (default) stays put until the active account nears its limit, then moves to the account with the most quota left. `consume-first` proactively keeps you on the account whose **weekly window resets soonest** — use-it-or-lose-it — switching to a sooner-resetting account (with room to spare) even below the threshold, so perishable weekly quota isn't wasted. A Codex weekly window that hasn't started isn't running out, so it ranks after every started one, and a move that involves a Codex weekly window at 0% waits for a second reading (so `--once` never makes one). It keeps that order once every account is past the threshold too: when the accounts are held back by their weekly windows, it moves to the one whose weekly window resets first (if it has at least 3 points left) and won't move back to one that resets later.
- **Home account** (`ccswap config set autoswitch.homeAccount <num|email>`): the account you prefer, such as a Teams seat. Auto-switch moves off it when it hits a gate, and signs you back in once its usage is below every gate by the hysteresis margin (default 10 points under the threshold), so you do not drift away from it for good. While home is below its gates, `consume-first` will not move you off it. The return follows the usual guards: cooldown, quarantine, live `ccswap run` sessions and `--dry-run`, and it is reported as a `home` switch. A home account that is disabled, removed or unreadable is ignored. The email and organization are what get stored, so renumbering accounts does not change it. A blocked return is reported once as `home-blocked`. Unset by default.
- Auto-switch passes over an account that a running `ccswap run` session uses, or one whose session records cannot be read. In the second case the alert says so and the log names the folder. A cut-off record left by a crashed session does not count once its process is gone.
- An account that cannot be switched to because its stored config is damaged, its saved login has expired, or its session profile is newer than its stored login, is reported as an error and passed over for the next one. It is not quarantined, and is tried again at the next switch.
- Usage polling is adaptive — a couple of accounts per check, busy alternates watched more closely, and exhausted ones checked about every ten minutes (or slower after 429s) — so API traffic stays flat no matter how many accounts you manage.
- It fails safe: if a usage check errors it keeps trusting the last-known numbers while retries back off, and an expired token on an idle machine makes it hold rather than fail over (Claude Code refreshes the token on your next message; with `autoswitch.refreshAheadMinutes` set, ccswap refreshes it before it expires). A hold that lasts past half an hour counts toward a failover after all, and the other accounts are read again for it, unless the token could not be refreshed for lack of network: then it keeps holding.
- The active account is the exception while its usage checks are being rate-limited (a 429). It is the one being used, so its last-known numbers only show how far it had got: enough to act on once they reach a switch line, not enough to stay on. Once they are more than five minutes old the check reports `active-usage-stale`, and after `autoswitch.unhealthyTicks` such checks (about eight minutes after the last good reading by default) it moves, once the cooldown allows, to an account it has just read with at least the hysteresis margin of room under every one of its lines. While no account qualifies it stays and reports `no-verified-target`. An ordinary switch straight back to the account it just left waits until that account's usage has been read again. One refused check is enough to start this, so an account that was fine can be left early.
- An account whose refresh token has died is quarantined and reported until you renew it with `ccswap relogin N`, log in with it and re-run `ccswap add --slot N`, or replace its stored credentials from a known-good export — a plain `ccswap import backup.cswap` replaces dead-token slots on its own (`--force` is still required to replace other existing accounts; note a stale export can carry an already-superseded token). A refusal met by `ccswap run` counts as well, even while the stored access token has time left. An account set aside because its stored login belongs to another account comes back only once it holds its own login again. A login that carries no account ids and whose access token has expired is recognised only after something renews it, such as `ccswap list`. API-key accounts are never rotated onto unless you pass `--include-api-key-accounts`.
- To use only part of an account's weekly limit (one you share or borrow), set `ccswap config set autoswitch.weeklyCaps 3=60` (slot=percent, comma-separated for several). Auto-switch then reads slot 3's 7d window as full at 60%: it leaves the account before that point and never switches onto it past it. Switching decisions, how often the account's usage is polled, waste warnings, the auto-switch log and the Auto screen's *Next best* list use the scaled number; `list`, the account cards and the menu bar keep showing the real 7d usage. With `autoswitch.windows 5h` the 7d window doesn't count, so neither does the cap.
- To spend extra-usage credits only when no free quota is left, set `ccswap config set autoswitch.creditFallback <num|email>` to an account with extra usage turned on and a monthly extra-usage limit set. An account with no monthly limit is never used, because nothing would cap the spend, unless you also set `autoswitch.creditFallbackAllowUnlimited true`. When the active account hits its limit and every other account is spent too, auto-switch moves to that account instead of waiting for a reset, as long as its extra usage is under its monthly limit. API-key accounts you include with `--include-api-key-accounts` are tried first, and a `weeklyCaps` cap on the fallback does not count as spent. It is reported as a `credit-fallback` switch. While it sits there it moves on only once another account drops below the threshold minus the hysteresis margin (80% at the defaults); until then it reports `on-credit-fallback`. The park ends when a reading shows the credits run out or extra usage turned off (a failed usage check doesn't end it), when you switch away, or when the account's own quota is back under its gates; from then on it is an ordinary account. Unset by default.
- To hold an account out of rotation yourself — a work account you don't want touched, one you're resting — run `ccswap disable <num|email>`; `ccswap enable <num|email>` puts it back. Disabled accounts are skipped by auto-switch, bare `ccswap switch`, and the `best` / `next-available` strategies, but stay fully managed and remain a valid explicit `ccswap switch <num|email>` target. They show a `(disabled)` marker in `ccswap list`, in the [TUI](dashboard.md#interactive-dashboard-tui), and in the [menu bar](dashboard.md#menu-bar-macos) — both of which also let you toggle the state in place (TUI: menu → *Disable / enable account…*; menu bar: *Disable / enable account*).
- To keep an account as a reserve — a teammate's login you may borrow only when your own are spent — run `ccswap standby <num|email>` (`--unset` makes it regular again; bare `ccswap standby` lists them). Under every strategy, auto-switch lands on a standby account only when no regular, enabled account has room. A regular account with room always ranks ahead of every standby account, at the at-limit and failover escapes too, so a regular account over its threshold but not yet at its limit still wins over a healthier standby one. Within each group the strategy ranks as usual, so `consume-first` still takes the regular account whose weekly window resets soonest, even when a standby account resets sooner. A below-the-line `consume-first` nudge never targets a standby account. With no account on standby, every pick is exactly what it was before the flag existed. Nothing forces you off a standby account once a regular one recovers: while the active standby account stays below its lines it keeps the session, and when it crosses a line the next switch prefers regular accounts again. A manual `switch --strategy` follows the same rule: it moves onto a standby account only when no regular account (the current one included) is under the threshold with room left. When a standby account would have been picked otherwise, it stays and says that standby accounts were skipped. Bare `ccswap switch` (plain rotation) and `ccswap switch <num|email>` ignore the flag. Standby is separate from `disable`, which never uses the account at all. `ccswap export` and `ccswap import` carry the flag, so `import --force` over a standby slot keeps it standby. It shows `(standby)` in `ccswap list`, `"standby": true|false` on every `--json` row, and in the [TUI](dashboard.md#interactive-dashboard-tui) overview. `ccswap codex standby` and `ccswap agy standby` do the same for Codex and Antigravity accounts, in their auto-switch engines too. A manual switch that holds against `priority-consume-first` ([claude-swap#598](https://github.com/realiti4/claude-swap/issues/598), second half) is not part of this.
- By default only the account-wide 5h/7d windows drive switching, and they share one threshold. If you work on one model and hit its **weekly per-model limit** first (e.g. Fable), add `--model Fable` (or `ccswap config set autoswitch.model Fable`) to fold that model's window into the decision, so it switches off an account whose model quota is spent even while its 5h/7d windows still have room. A setup-token account (`ccswap add-token`) has a Fable row only with `usage.fableProbe` on, next to `usage.headerProbe`; without it, `--model Fable` shows that account's reading but does not switch on it.
- **Separate gates** (`5h`, weekly `7d`, and any named model such as Fable): any one of them reaching its own threshold switches, even if the others are fine. Each window takes the first key that is set: 5h `threshold5h`; 7d `threshold7d`, then `weeklyThreshold`; a model window `modelThresholds`, then `weeklyThreshold`; then `autoswitch.threshold`. `weeklyThreshold` (`--weekly-threshold`) sets one line for the 7d window and every model window at once; `threshold7d` or a model's own entry overrides it. Codex auto-switching also honors `autoswitch.strategy`, `autoswitch.threshold5h`, and `autoswitch.threshold7d` (its Weekly window); model gates do not apply to Codex. Antigravity auto-switching (`autoswitch.antigravity`, see [Antigravity accounts](antigravity.md#automatic-switching)) honors the same three keys on its Gemini 5h and weekly windows.

```bash
ccswap config set autoswitch.threshold5h 85    # session window
ccswap config set autoswitch.threshold7d 70    # weekly window
ccswap config set autoswitch.modelThresholds Fable=40   # Fable=40,Opus=60 for several
ccswap config set autoswitch.weeklyThreshold 97 # 7d + model windows without their own key
ccswap config unset autoswitch.threshold5h     # back to inheriting autoswitch.threshold
```

The TUI settings menu cycles the same three gates (inherit, then 40–95%). On the auto-switch view, `t` opens a popup for the same numbers: ↑↓ moves between the shared threshold (this session only) and the 5h, weekly, and Fable gates (saved immediately); ←→ changes the selected value by 1%, and ⌫ returns a gate to inherit. `ccswap auto --threshold-5h 85 --threshold-7d 70 --model-thresholds Fable=40` overrides them for one run. Naming a model in `modelThresholds` makes it a gate even without `autoswitch.model`. `autoswitch.windows` still chooses whether 5h, 7d, or both are gates at all. Model names are Anthropic's own per-model `display_name`s, matched case-insensitively; the exact strings are the per-model rows in `ccswap list` (e.g. `Fable: 100%`).
- **Which window binds** (`ccswap config set autoswitch.windows <both|5h|7d>`, default `both`): narrows the decision to just one of the two account-wide windows. Set it to `5h` to switch only on the rolling session window and never on the weekly one — for someone happy to run their weekly quota all the way down. Set it to `7d` for the opposite: ignore the session window, switch only when the weekly one is the problem. `ccswap list` and `cswap watch` keep showing both numbers regardless — this only changes what `auto` decides on.

For cron/systemd timers, `--once` reports the outcome in its exit code (`0` switched, `1` error, `2` nothing to do, `3` blocked — no viable target, `130` or `143` the check was stopped by Ctrl-C or SIGTERM), and `--json` emits one JSON event per line:

```bash
*/5 * * * * ccswap auto --once --json >> ~/.ccswap-auto.log 2>&1
```

**Keep it running without a terminal (macOS).** `ccswap auto` runs in the foreground, so it stops with the terminal that started it. A per-user LaunchAgent starts it at login and restarts it if it crashes:

```bash
ccswap auto --install-service     # start now, and at every login
ccswap auto --service-status      # installed? loaded? pid?
ccswap auto --uninstall-service   # stop it and remove the plist
```

The dashboard's **Settings → Auto-switch** row turns the same service on and off.

The agent lives at `~/Library/LaunchAgents/com.ccswap.auto.plist` and logs to `~/Library/Logs/com.ccswap.auto.{log,err}`. It runs a bare `ccswap auto`, so set thresholds with `ccswap config set` rather than on this command line. Settings are read at startup, so re-run `--install-service` after changing them or after an upgrade. A `CLAUDE_CONFIG_DIR` set in the installing shell is carried into the agent. The log gains a few lines per poll and is not rotated. Use this or the menu bar's Auto-switch toggle, not both: only one auto-switch can run per provider. The menu bar, the dashboard's Auto screen, `ccswap auto` and `ccswap codex auto` share a lock for each provider, so whichever starts second stops with `Another Claude auto-switch is already running (process N)`: the menu bar and dashboard show it and mark auto-switch as stopped, and `ccswap auto` prints it and exits with code 0, so the launchd service does not keep relaunching while the menu bar runs auto-switch (start it again with `--install-service` once the menu bar's toggle is off). `ccswap auto --once` takes the same lock. Inside `ccswap auto`, a busy Antigravity lock stops only the Antigravity part; Claude switching carries on. Dry runs never take the lock, so `ccswap auto --dry-run` works next to a live one.

Defaults like the threshold and cooldown are configurable with `ccswap config set autoswitch.threshold 80` — flags override them (see [Configuration](configuration.md#configuration)).
