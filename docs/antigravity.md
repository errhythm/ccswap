---
summary: Save personal Antigravity accounts, inspect scoped quotas, and switch the shared login by hand or automatically.
read_when:
  - Managing Antigravity accounts through ccswap or its terminal dashboard
  - Checking Antigravity storage support and shared-login limitations
---

# Antigravity accounts

Sign in with `agy`, then save the current personal Google account. Sign in with the next account and save it again.

```sh
ccswap agy add
ccswap agy list
ccswap agy status --json
ccswap agy usage --json
ccswap agy switch 2
ccswap agy remove 2 --yes
ccswap list --provider agy --json
```

`ccswap list --json` includes an `agy` section alongside `claude` and `codex`. The terminal dashboard supports Antigravity views, adding the current login, manual switching and removal. `ccswap agy standby 2` marks an account as a reserve that auto-switch uses only when no regular account has room (`--unset` undoes it, bare `standby` lists them; see [auto-switching](auto-switching.md)). Antigravity has no best-account strategy for manual `switch`, disable control or isolated `run` command, and the dashboard and menu bar do not run Antigravity auto-switching.

## Automatic switching

`ccswap auto` can also switch the shared Antigravity login. It is off by default, like Codex auto-switching:

```sh
ccswap config set autoswitch.antigravity true   # every ccswap auto run, including the launchd service
ccswap auto --antigravity                       # this run only; --no-antigravity turns it off
ccswap auto --once --dry-run --antigravity      # show the decision without switching
```

The decision reads only the Gemini Models group. Its binding usage is the worse of the Gemini weekly and 5h windows. The Claude and GPT group is ignored. A window whose reset time has passed counts as unused, which covers the `1970-01-01` reset Antigravity reports for a group the account never used. An account with no Gemini reading, or a reading more than ten minutes old, is never switched off or onto. Usage reads need `agy` on the PATH: `ccswap auto --install-service` writes a PATH with `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`, but a hand-written LaunchAgent must set one itself.

It uses the Claude settings: `autoswitch.threshold` (default 90% used), `threshold5h` for the Gemini 5h window, `threshold7d` for the Gemini weekly window, `cooldownSeconds`, `hysteresisPct`, `intervalSeconds` and `strategy`. The rules match Codex auto-switching:

- At the threshold it moves to a saved account below the threshold by the hysteresis margin. With `consume-first` the candidate whose Gemini weekly window resets soonest wins; with `best` the one with the most room.
- With `consume-first`, it also moves below the threshold to an account whose Gemini weekly window resets strictly sooner and that is itself below the threshold.
- When every account is past the threshold it stays on the active account until that account's Gemini quota is exhausted, then moves to any account that still has room.
- Accounts marked with `ccswap agy standby` rank behind every regular account: a standby account is a target only when no regular account has room, even at the at-limit escape where a regular account over its threshold still wins, and a below-the-threshold `consume-first` nudge never moves onto one.

Each switch goes through `ccswap agy switch`, so the custody lock, outgoing-login capture and recovery checks all apply. An account with pending recovery is never a target. The Antigravity check runs in its own thread, so a slow `/usage` read never delays Claude switching. Log lines start with `Antigravity:`, and `--json` events carry `"provider": "agy"`. Restart existing Antigravity CLI, App or IDE sessions after a switch.

### Five-hour warm-up

A Gemini 5h window starts with a real request. To start idle windows on saved accounts before you need them, turn on warming. It is off by default and spends quota:

```sh
ccswap config set autoswitch.antigravityWarmup true
ccswap auto --once --dry-run --antigravity   # logs "would warm five-hour window"; sends nothing
```

It runs inside the Antigravity auto-switch check, so `autoswitch.antigravity` (or `--antigravity`) must be on too. Restart a running `ccswap auto` after changing it. Each check warms at most one account, using cached readings only, and never forces a usage read. An account qualifies when:

- it is not the active login. A token rotation during a warm-up of the active login would be written to the live Keychain login while your Antigravity sessions may be refreshing it too, so this first version stays off it;
- its Gemini reading is at most ten minutes old, has no error and no pending recovery;
- its Gemini weekly window is below 100%;
- its Gemini 5h window reset before that reading was taken, including the `1970-01-01` placeholder for a window never used. A window that resets after the reading counts as running, even at 0%.

The warm-up runs `agy -p "Reply OK." --output-format json` with the account's saved login, in the same private temporary `HOME` as `/usage`: `SSH_TTY` set, `stdin` closed, a 45-second limit, and the recovery journal written first. A rotated token goes back to the saved account exactly as a `/usage` rotation does, and a conflict or crash leaves the same recovery state. The quota cache keeps its last `/usage` reading; normal polling reads the new reset time.

Before the child starts, ccswap records a guard keyed by a hash of the account email in `agy-warmup.json` in its Antigravity account directory, under the Antigravity lock. It expires five hours plus the 45-second limit later and is kept whatever the outcome, so an uncertain request is never retried early. A corrupt guard file stops warming until you fix or remove it. `warmup` events appear in the auto log and `--json` output. They are not in the default `notify.events`.

Switching changes the shared native Antigravity login. Restart existing CLI, App or IDE sessions to use it. Removing a saved account removes only its ccswap backup and quota cache. It leaves the native login signed in.

Usage runs only the native `/usage` command. Each Gemini, Claude/GPT or Argon quota bucket keeps its own group, window and reset time. No account-wide quota is inferred. Reads are cached for 60 seconds. A failed request keeps the last successful measurements. Every usage child, including the active account, runs in a private temporary `HOME` with `SSH_TTY` set and `stdin` closed so background polling never reads macOS Keychain inside `agy` or opens an interactive browser login on Keychain timeout.

The Antigravity App alone is not sufficient for usage reads. Native `/usage` requires the separate [Antigravity CLI installation](https://antigravity.google/docs/getting-started/).

Each snapshot has one 45-second subprocess refresh budget after it acquires the Antigravity custody lock. Each child receives the time remaining after temporary storage setup and recovery journal writes. Accounts with the oldest persisted attempt run first, with never-attempted accounts first and account number breaking ties. Accounts skipped when the budget runs out keep their previous attempt and error state. Keychain operations have separate timeouts, so this is a bounded subprocess budget, not a 45-second limit on total lock time.

The supported native store is macOS Keychain. An SSH environment explicitly selects Antigravity's file backend. Other native keyrings, config-root overrides, ADC, Gemini API-key mode and enterprise auth contexts are rejected. A conflicting fallback file or keyring-unavailable marker also blocks shared switching. `ccswap list` still shows the saved accounts with their cached usage and prints the reason. A fallback file at `~/.gemini/antigravity-cli/antigravity-oauth-token` beside a Keychain login usually comes from one `agy` run over SSH or one run that couldn't reach the Keychain. When the file holds the same login as the Keychain (same email and refresh token), ccswap moves it to `stale-fallback.json` in its Antigravity backup folder and carries on. Any command that reads the native login does this, `ccswap agy list` included, and removing that account deletes the copy. Any other file still blocks: if `agy` works in a local terminal, the Keychain login is the live one, so move the file aside (don't delete it) to unblock switching. Empty inventories remain safe to list on other platforms.

ccswap keeps full credential wrappers in private files under its Antigravity account directory. It saves the outgoing login, including an account not yet managed, before changing the native login. It checks for external changes before writing and verifies the result. Antigravity itself does not take ccswap's lock, so a residual race with an external writer remains. Keychain writes that would expose credentials through process arguments are refused.

Before a usage child starts, ccswap journals its private recovery file in the quota cache. It refuses to start if that journal cannot be saved. When an active usage poll rotates credentials, ccswap verifies the account identity and checks for external native changes before writing the rotated credential back to the native store and verifying the write, then updates its saved backup. If a usage refresh conflicts with a changed saved or native credential, ccswap preserves the refreshed wrapper in a private `refresh-conflict-*.json` file in its Antigravity account directory (while adopting live native state when only the short-lived access token or expiry changed). If that directory or native store cannot accept the refreshed wrapper or update the journal, ccswap retains the private temporary usage directory instead. The quota cache keeps the recovery kind and absolute file path, including after an interrupted process. Successful refreshes save the credentials and clear the journal before deleting temporary state. The CLI and full and compact cards show the recovery instruction even with cached quota. Pending recovery blocks further quota refreshes, native-to-saved synchronization and switching to that account, including when its saved file is missing or malformed. Keep the recovery file private and stop other Antigravity sessions before recovery. Do not overwrite a newer saved login with it. Sign in again and run `ccswap agy add` to clear recovery for that identity after a successful capture. Incidental outgoing captures do not clear it. Retain the recovery file until the account works again.

A `refresh-conflict` marker whose recovery file matches the saved login on email and every lasting field (everything except the access token, its expiry and `expires_in`) is not a real conflict: the next usage poll clears it and reads usage normally, with no `ccswap agy add`. The file stays on disk.

While auto-switch runs with `autoswitch.antigravity` on, an account left in `refresh-conflict` sends an `agy-recovery-required` notification (in the default `notify.events`) naming the account and the recovery step. It repeats at most once an hour per account. A pending save retry (`refresh-persistence`) does not notify, because it retries on its own.

Source and verification note, 2026-11-05. This integration targets Antigravity CLI 1.5.0 and the [official CLI installation and authentication documentation](https://antigravity.google/docs/install?tab=cli). Native `/usage` output was verified. Capture, switching, refresh persistence, CLI JSON and terminal interaction are covered with synthetic accounts. Live switching between two Google accounts remains unverified because this host blocks live credential reads. Live switching between two personal Google accounts was later verified with Antigravity CLI 1.5.18 on macOS Keychain, both with `ccswap agy switch` and with `ccswap auto --antigravity`.

To reproduce the synthetic checks and terminal screenshot from a repository checkout, run:

```sh
uv run pytest tests/test_agy.py -n 4 --basetemp=/tmp/ccswap-agy-proof
```

The terminal test writes `agy-switch.svg` beneath its test directory in `/tmp/ccswap-agy-proof`.
