---
summary: Keep several personal Google AI Ultra accounts for OpenCode in isolated slots, track their spend and monthly 402s, and launch OpenCode on one that still has room.
read_when:
  - Running OpenCode against the google-ai-plan integration with more than one Google AI Ultra account
  - Wiring `ccswap opencode-ultra run` into another client as its OpenCode binary
---

# OpenCode Ultra accounts

`ccswap opencode-ultra` keeps each personal Google AI Ultra account that OpenCode
(2.5.x, `google-ai-plan` integration) signs in to in its own slot. Each slot has
its own XDG tree under `~/.claude-swap-backup/opencode-ultra/`, so OpenCode never
sees more than one Google login at a time and the shared OpenCode config is never
touched.

```sh
ccswap opencode-ultra login            # enroll the next account (alias: add)
ccswap opencode-ultra login --reauth 2 # sign slot 2 in again, in place
ccswap opencode-ultra list
ccswap opencode-ultra usage --json
ccswap opencode-ultra run --auto-pick --fail-closed -- run "hello"
ccswap opencode-ultra doctor
```

Google treats Ultra access from third-party tools under its Unpaid Services
terms. Read them before you rely on this for anything important.

When every Ultra slot is out, `run --auto-pick` can fall back to Gemini API
prepaid credit keys; see [Gemini API credit keys](opencode-ultra-credit-keys.md).

## Enrolling

`login` runs `opencode auth login google-ai-plan` in a staging directory, then
sends one short prompt to `google-ai-plan/gemini-3.5-flash-lite` as a canary.
The slot is kept only if the canary answers. Only personal `@gmail.com` accounts
are accepted; Workspace domains, credentials without a DPoP key or refresh
token, and a Google account that is already enrolled are rejected. If the
canary comes back with the monthly-allowance 402, the account is still enrolled
and marked exhausted until its reset time.

`login` needs a terminal for the sign-in, so the dashboard and the menu bar do
not start it. Their add action tells you to run `ccswap opencode-ultra login`
instead.

`login --reauth NUM|EMAIL` refreshes a slot's credential in place and refuses if
the new login is a different Google account or the slot has a live session.

## Spend and 402 tracking

ccswap reads each slot's `opencode.db` read-only (WAL-safe) and prices every
assistant message from its token counts with a fixed per-model rate table. Forked
sessions are followed through `session_v2` so a fork does not count its parent's
messages twice, including when a fork's copy of a message also shows up in the
usage sidecar. `list` and `usage` show the 30-day spend.

When a message fails with "reached your monthly Google AI Ultra allowance", the
slot is marked exhausted. The reset time comes from "It resets in 4d 3h" when
the message has one, and falls back to 24 hours when it does not. The 30-day
spend at that moment is kept as the slot's learned cap. A later successful
message (a finished turn, not one still in progress) clears the exhausted state. A "doesn't have an eligible Google AI Ultra
plan" error marks the slot as expired, and that state is not cleared
automatically.

When OpenCode runs somewhere ccswap cannot read (another machine, another data
directory), feed its results back in:

- `record-usage NUM|EMAIL [--file PATH]` merges a JSON array of
  `session_message` rows into `usage-sidecar-<slot>.jsonl`, deduplicated by id.
  A later copy of a message (its final tokens, or the error it ended with)
  replaces an earlier partial one.
- `record-402 NUM|EMAIL --resets-at ISO [--message TEXT] [--at ISO]` records a
  402 by hand. A report dated at or before the stored 402, or before a
  `clear-exhausted`, is ignored, so late or repeated reports do not change the
  state or notify again.
- `record-ineligible NUM|EMAIL` marks a slot expired.
- `clear-exhausted NUM|EMAIL` clears the stored 402. That 402 is not picked up
  again on the next scan; a later one still is.

When a scan first marks a slot exhausted, ccswap sends the `account-exhausted` notify event for it.

## Running OpenCode

`run [NUM|EMAIL] [--auto-pick] [--strategy lowest-spend|sticky] [--fail-closed] [--quiet] -- <opencode args>`
execs OpenCode with the slot's XDG directories, autoupdate off, Claude Code
import off, project config off, no `OPENCODE_CONFIG`, and any `plugin`/`provider`
overrides stripped from `OPENCODE_CONFIG_CONTENT` (preserving unrelated settings
and dropping malformed content). It holds a shared
lock on `locks/live-<slot>.lock` for the life of the process, which is how
other ccswap commands know the slot is in use.

Without an account, `run` picks one:

- `lowest-spend` (default) takes the healthy slot with the lowest 30-day spend
  and skips slots with a live session.
- `sticky` starts on the first healthy slot in slot order and then keeps the
  slot it last launched on (saved in `sticky.json`), even while that slot has a
  live session. It moves to the first healthy slot only when the current one
  hits a 402, is disabled, expires, or is removed, and it does not move back
  when an earlier slot recovers. Use it when one long-lived client keeps
  restarting OpenCode and should resume its sessions on the same account.

A slot whose OpenCode database is missing, or whose database, state file or
usage sidecar can't be read, is skipped, since its allowance is unknown. Launches
save what the scan finds (a new 402, an expired plan), so a client that only
uses `run` still records caps and gets notified. The pick and the slot's live lock happen under one
roster lock, so two launches at once don't land on the same idle slot.

Standby slots (`standby NUM|EMAIL`) are used only when no regular slot is
healthy. `disable` and `enable` keep a slot out of the pick entirely.

With `--fail-closed`, `run` exits with status 3 when no slot is healthy instead
of falling back to anything else. `--version` and `--help` always pass through.

## Using a slot from another client

A client that launches OpenCode itself can point its OpenCode binary at a
wrapper script:

```sh
#!/bin/sh
exec ccswap opencode-ultra run --auto-pick --strategy sticky --fail-closed --quiet -- "$@"
```

`export-cred NUM|EMAIL` prints an idle slot's credential row with fingerprints,
and `reconcile-cred NUM|EMAIL [--file PATH]` takes a copy that was refreshed
elsewhere and writes it back only when the three-way comparison says it is the
newer one.

## Doctor

`doctor [--json] [--client-settings PATH]` checks that every slot directory is
0700 and every credential and state file is 0600, that no slot `opencode.json`
carries a plugin, that nothing is symlinked into `~/.local`, and that no Google
account is enrolled twice. With `--client-settings`, it also reads a client
settings JSON file that lists `providerInstances` and checks each instance
whose id or `binaryPath` mentions `opencode-ultra`: the `environment` must be an
array of `{name, value}` entries, `config` must be an object, and the wrapper
must be executable, call `opencode-ultra run ... -- "$@"` with `"$@"` as the
last argument so every argument the client passes is forwarded, and pass
`--fail-closed`. A settings path that does not exist, or a settings file that
is not a JSON object, is a failure. `doctor` exits non-zero when any check fails.
