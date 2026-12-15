---
summary: Use Gemini API prepaid credit keys as fallback capacity behind the OpenCode Ultra slots, with per-key ledgers, a spend ceiling and status tracking.
read_when:
  - Adding Gemini API keys with prepaid credits to `ccswap opencode-ultra`
  - Working out why `opencode-ultra run` picked, skipped or stopped a credit key
---

# OpenCode Ultra: Gemini API credit keys

Prepaid Gemini API credits on an AI Studio project are spent through a plain
Gemini API key, not through the Ultra OAuth login. ccswap can hold both kinds of
capacity under the `opencode-ultra` provider:

1. Ultra OAuth slots (`ccswap opencode-ultra login`), picked first.
2. Gemini API credit keys (`ccswap opencode-ultra keys ...`), used only when no
   Ultra slot is available and the key's status is `ok`.
3. Otherwise `run --fail-closed` exits 3, as before.

## Enroll

Keys are enrolled from a single-entry key file, never from a pasted value. The
file may hold a bare key or one supported Gemini dotenv assignment
(`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENERATIVE_AI_API_KEY`, or
`GEMINI_CREDIT_KEY`); unrelated dotenv variables and multi-entry files are
rejected. The key is copied into
`~/.claude-swap-backup/opencode-ultra/credit-keys/keys/<id>.key` (mode 0600).
Everything else, including logs and JSON, refers to the key by its id.

```sh
ccswap opencode-ultra keys add a --key-file ~/secrets/gemini-api-key --reset-day 28 --ceiling 95
ccswap opencode-ultra keys list --json
```

`--reset-day` is the day of the month the credits renew (00:00 UTC; a day past
the end of a short month falls on its last day). `--ceiling` is the most ccswap
will let a key spend in one cycle.

An id is 1-16 characters of `a-z`, `0-9` and `_`, starting with a letter or
digit, and cannot be all digits. Each key also gets a display number (101, 102,
...), and a bare number on the command line always means a display number.

`keys add ID --key-file PATH --replace` rotates the key stored under an id. It
keeps the id's reset day, ceiling and grant unless you pass new ones, and keeps
its spend ledger. Status evidence from the old key (successes, 402s, probe
results) is not carried over: the new key starts as `unknown` until a probe or a
real request succeeds. Removing an id and enrolling it again works the same way.
Rotating (or removing) a key is refused while a session is running on it; stop
that session first.

## Status

| status | meaning |
| --- | --- |
| `ok` | a probe or a real request succeeded and spend is under the ceiling |
| `depleted-until-reset` | Google answered 402 "prepayment credits are depleted"; out until the key's reset day, then probed again |
| `free-tier-unavailable` | a quota error reports a limit of 0 (the project fell back to the free tier); no reset day fixes it, probed again every 6 hours |
| `ceiling-reached` | this cycle's ledger spend reached the key's ceiling (default $95) |
| `invalid-key` | Google rejected the key (probe or real request); out until a later success, probed again every 6 hours |
| `spend-unreadable` | the key's ledger or OpenCode history could not be read, so new spend cannot be counted; held back until it can. A history database that is a symlink, or that has gone missing after this cycle's ledger recorded OpenCode usage, counts as unreadable (a key that has never run simply has no history) |
| `unknown` | enrolled but never verified |

`keys probe` sends one 5-token `gemini-4-hydrogen` request per key, at most once
every 6 hours per key (`--force` overrides that for a manual check). Auto-pick
probes a key only when it is due. A successful probe clears failures recorded
before it started; a 402 or other failure that a running session records while
the probe is in flight is kept.

## Running on a key

When `run --auto-pick` falls back to a key, OpenCode runs in an isolated XDG
directory (`credit-keys/xdg/<id>`) whose only provider is `gemini-credits`
(`@ai-sdk/google`, referencing the 0600 custody file via `{file:<path>}` rather
than placing the key in the child's environment). Only allowlisted non-secret
runtime variables and OpenCode isolation flags are passed into the child
environment; inherited `OPENCODE_CONFIG`, `OPENCODE_CONFIG_CONTENT`, and
unrelated API keys or tokens are omitted, and launch fails closed if custody or
isolation cannot be verified. `--model google-ai-plan/<m>` flags are rewritten
to `gemini-credits/<m>`.

Just before launching, with the key's live lock held, ccswap checks the key's
status again. If the key was rotated in the meantime (a replacement starts as
`unknown`) or is no longer usable, the run stops there; with `--fail-closed` it
exits 3.

ccswap stays the parent process on a key (it does not `exec`), runs OpenCode in
its own process group behind a heartbeat-monitored guardian so stopping,
suspending, or killing the supervisor terminates the billable child tree, copies
the session's usage into the key's ledger every 15 seconds with the same scanner
the Ultra slots use, and stops OpenCode when the key reaches its ceiling, is
disabled, becomes unreadable, or Google answers 402. Future-dated usage events
or history entries are rejected and fail closed.
When OpenCode exits, ccswap copies its usage once more before releasing the
key, so a run shorter than 15 seconds, and the tail of a longer one, are in the
ledger as soon as `run` returns.

Each OpenCode message is one ledger entry, dated by when it completed, so a
request that starts before the reset day and finishes after it is charged to
the new cycle. ccswap looks back one day before the cycle start for such
requests. A charge read while a message is still streaming is replaced by its
final charge, never the other way round, even when two scans race.

## Known limits

- OpenCode 2.5.1 cannot remap a provider per request. Clients that pin the
  provider ID and send `google-ai-plan/<m>` with each prompt get "Model
  unavailable" from a key-backed session. Pick a `gemini-credits/<m>` model in
  the client for that session.
- Spend is priced from token counts with a fixed rate table, so the ledger is
  an estimate. Keep the ceiling below the real grant.

## Other tools

`keys record-spend ID --model M --input N --cached N --output N [--cost USD]`
and `keys record-status ID depleted|free-tier|ok` let another tool that uses the
same key record its spend and Google's answers into ccswap's ledger. `--cost`
must be a positive, finite USD amount; anything else is an error. A status
report older than one of the same kind already on record is ignored, so a late
report cannot put a key back into rotation. `keys list --json` gives it the
current status.
