# JSON output for scripting

Add `--json` to `list`, `status`, or `switch` to emit a single machine-readable JSON object on stdout (human-readable notices go to stderr). Useful for scripting auto-swap and quota tracking.

```bash
ccswap list --json                   # BOTH providers, merged (default)
ccswap list --provider claude --json # Claude Code accounts only (bare payload)
ccswap list --provider codex --json  # Codex accounts only (bare payload)
ccswap status --json                 # current active account
ccswap switch --strategy best --json # switch, then report the result
ccswap switch 2 --json
```

`ccswap list` now covers both providers by default. In `--json` mode that means the output is keyed by provider (`claude`/`codex`); pass `--provider claude` (or `codex`) to get a single provider's **bare** payload — the same shape older scripts already parse.

## Example output & schema notes

Merged (default) — `ccswap list --json`:

```json
{
  "claude": {
    "schemaVersion": 1,
    "activeAccountNumber": 2,
    "accounts": [
      { "number": 2, "email": "you@example.com", "active": true, "usageStatus": "ok",
        "usage": { "fiveHour": { "pct": 25.0, "resetsAt": "2026-06-22T23:29:59Z" },
                   "sevenDay": { "pct": 16.0, "resetsAt": "2026-06-26T17:59:59Z" } } }
    ]
  },
  "codex": {
    "provider": "codex",
    "activeAccountNumber": 1,
    "accounts": [
      { "number": 1, "email": "you@example.com", "authMode": "chatgpt",
        "planType": "team", "label": "Codex Team", "active": true }
    ]
  }
}
```

Single provider — `ccswap list --provider claude --json` — returns just the inner Claude object above (`schemaVersion`, `activeAccountNumber`, `accounts`), unchanged from before. **Migration:** scripts that parsed the old top-level `accounts` from `ccswap list --json` should switch to `ccswap list --provider claude --json`.

Every Claude payload carries a `schemaVersion` (currently `1`); on a handled error stdout is `{"schemaVersion":1,"error":{...}}` with a non-zero exit code. `--switch`/`--switch-to` report `{"switched": true|false, "from": …, "to": …, "reason": …}`. A successful `ccswap codex switch --json` adds `daemon`, what happened to Codex's shared background server (`restarted`, `skipped-sessions`, `skipped-remote-control`, `not-running`, `unknown`, `no-cli` or `failed`), and `note`, the matching human-readable reminder. The command can take up to about 50 seconds while it checks and restarts that server; a healthy restart takes about a second. `ccswap codex auto --json` emits a `daemon-reload` event (`outcome`, `message`) when it later finishes a restart a running session had blocked.

A row carries an additive `loginExpiresAt` (ISO-8601 UTC) when the stored login records when its refresh token expires, which is the moment the slot will need `ccswap relogin N` (or, for the active account, `/login` and `ccswap add`); a script can warn a few days ahead instead of discovering `relogin_required`. Absent when Claude Code recorded no such date for that login.

Usage is served from a per-account cache: when the usage API is briefly unreachable, the last-known numbers are shown instead of nothing (the human view heads them with their age and the failure, e.g. `last read 6m ago (timeout)`). A window's `pct` is the figure as last read: once its `resetsAt` has passed, that figure describes the window that ended. The human views print `?` for it with the reset time, the menu bar popover's `windows[]` carry a null `pct`, and `list --json` is unchanged. Rows with decision-trusted usage carry additive `usageFetchedAt`/`usageAgeSeconds` fields telling you how old the measurement is. Whenever `usage` is null but a last-known measurement exists — data too old to drive a decision (`usageStatus` stays `unavailable`), or a row in a non-`ok` state such as `token_expired` — additive `lastGoodUsage`/`lastGoodFetchedAt`/`lastGoodAgeSeconds` fields preserve the human display without making the account actionable. When `usage` is null and nothing else explains it (`usageStatus` is `unavailable`), an additive `usageError` names the last fetch failure by kind (e.g. `http-429`, `timeout`) and, while the cache is backing off from it, `usageRetryAt` gives the time of the next attempt. Claude rows also carry the refresh schedule whatever their `usageStatus`, so a dashboard can explain old data instead of polling harder: `usageNextPollAt` is when ccswap will next fetch that account's usage, `usageLast429At` is the last time the usage endpoint answered `429`, and `usageBackoffUntil` is when a live failure backoff ends (the same time as `usageRetryAt` when both appear). All three are ISO-8601 UTC and absent when the cache has no value. These fields apply to list rows and the managed active row from `status --json`. An account held out of rotation with `ccswap disable` carries an additive `"disabled": true` on its row (absent otherwise). Every account row of every provider, and the managed `active` row of Claude's `status --json`, carries an additive `"standby": true|false`, set by `ccswap standby` (`ccswap codex standby`, `ccswap agy standby`).

A Claude list row carries an additive `usePlan` object, the account's label in the use plan the human view shows as its `use` row: `{"state", "until", "unusedPct"}`. `state` is `use-now` (both windows under the auto-switch thresholds and the soonest weekly reset, else the most headroom), `waiting` (5h window at its threshold or a refused probe, `until` is when it lifts), `blocked` (weekly window, its weekly cap or a watched model window full, `until` is its reset), `unused` (has room, but at its current pace `unusedPct` percent of the week goes unused at the weekly reset in `until`) or `later`. `until` is ISO-8601 UTC and `unusedPct` a number; each is `null` when the state has none. The key is absent for a disabled account or one without a fresh reading.

An account row also carries an additive `alias` field once one is set with `ccswap alias` (e.g. `"alias": "dev"`); accounts without one simply omit the key.

Weekly windows (`sevenDay` and per-model `scoped` entries — never `fiveHour`) additively carry pace fields once the week is ~a day old: `expectedPct` (where usage would sit if spread evenly across the week) and `aheadOfPace` (`true` when meaningfully above that — the same signal the human views show as an `(ahead)`/`(ahead of pace)` marker). `projectedExhaustionAt`/`willLastToReset` extrapolate the current rate into an ETA to 100% and a yes/no "will it last to the reset"; they stay `--json`-only since a linear projection is too rough to present as fact in the UI.

With `usage.resetGrants` on, a Claude account's `usage` carries `resetCredits` like a Codex row: `available` (resets held, possibly `0`) and `earliestExpiresAt` when one holds a reset. It is the answer from the last check (every 6 hours, or once the earliest reset expires), and it is absent when the account is not eligible or Claude Code is not installed.

A per-model `scoped` window carries `probeAfter` (ISO-8601) when a setup-token's Fable probe (`usage.fableProbe`) found it used up: the row is kept as read, and Fable is not asked again before that time.

Claude usage may also carry these optional fields. `spendOff` (`reason`, `userDisabled`) says why extra usage is off. `binding` names the limit that binds now: `5h`, `7d` or a model name. `spend.limitReached` is `true` when the spend limit is hit; when extra usage has no monthly cap, `spend.limit` and `spend.pct` are `null` and `spend.unlimited` is `true` (absent otherwise). A `scoped` window carries `share`, the most of the weekly limit that model may use, in percent. `earlyResets` lists windows that reset before the time given (`window`, `due`, `seenAt` as epoch seconds) in the last 24 hours.

`ccswap auto --json` emits an event *stream* instead — one JSON object per line (`{"schemaVersion":1,"event":"switch","ts":…, …}` with kinds like `poll`, `switch`, `no-switch`, `account-quarantined`, `relogin-required`, `all-exhausted`, `error`, `spend-active`, `spend-increase`, `codex-restart-needed`). The two spend events add `account`, `used`, `limit` (null with no monthly cap), `currency`, `delta` and `unlimited`; see [spend alerts](auto-switching.md#spend-alerts). `codex-restart-needed` adds `account` (the one Codex is still using), `selected` and `usedPct`. The contract is additive: new kinds and fields may appear, so scripts should ignore unknown ones. With `autoswitch.antigravity` on, Antigravity events share the stream and carry `"provider": "agy"`; Claude events have no `provider` field.

File-only quota consumers can read [`<backup>/codex/usage-N.json`](codex.md#usage-snapshots-on-disk), a separate, sanitized snapshot with its own `schemaVersion: 1`. It records last-good measurements and safe failure metadata without credentials. This does not change Codex command `--json` payloads or their in-memory cache behavior.

## Usage on every provider

`list --json` gives each provider section (`claude`, `codex`, `agy`, `opencode-ultra`, merged or alone with `--provider`) a `schemaVersion` of `1`, and every account row the same usage fields as the Claude rows above: `usageStatus`, `usage`, and, as they apply, `usageFetchedAt`/`usageAgeSeconds`, `lastGoodUsage`/`lastGoodFetchedAt`/`lastGoodAgeSeconds` and `usageError`. The trust rule is the same too: `usage` is set only while the measurement is recent enough to act on, and older readings move to `lastGoodUsage`.

- **Codex** windows are `fiveHour` and `weekly`, plus `credits`, `creditAllowance` and `resetCredits` when the account has them. `list` never fetches or touches credentials for Codex: it reads the snapshots that `ccswap codex usage`, `ccswap codex auto` and the dashboard save after each fetch. With none of those running, Codex rows go to `lastGoodUsage` and then `unavailable`. `usageError` carries only the error class (e.g. `CodexUsageError`). API-key logins read `api_key`.
- **Antigravity** reports every quota bucket under `usage.scoped`, each with `name`, `pct`, `resetsAt` and `window` (`5h`, `weekly`, or a newer name Antigravity adds). Only weekly buckets carry the pace fields. `list` refreshes Antigravity usage at most once a minute. The older `error` field stays on its rows. The `usage` object changed shape: it used to be the internal form (`resets_at`, `bucket_id`, `group`), and `ccswap agy usage --json` still prints that form.
- **OpenCode Ultra** has no quota API, so ccswap prices each slot's messages from their token counts. `usage.spend` is the 30-day spend in USD (`limit` stays `null` until a monthly-allowance 402 teaches ccswap the cap), and `usage.scoped` holds one `30d Ultra` window. Rows add `liveSession`, `resetsAt` and `learnedCapUsd` (both `null` until a 402 sets them), and `tokens30d` (`input`, `output`, `reasoning`, `cacheRead`, `cacheWrite`). `usageStatus` can also be `pilot_expired`, when Google ended the account's Ultra pilot, or `refresh_conflict`, when the saved refresh token no longer matches Google's and the slot needs `ccswap opencode-ultra login --reauth NUM`. A slot that hits its allowance sends the `account-exhausted` notification, not `all-exhausted`. See [OpenCode Ultra](opencode-ultra.md).

## Windows on every row

Every account row, on every provider, also carries `windows`: one uniform list of its quota windows, built from the same measurement as `usage` (or, when `usage` is absent, from `lastGoodUsage`). `windowsSource` says which: `"usage"`, `"lastGood"`, or `null` with `windows: []` when there is no reading.

```json
{"id": "5h", "label": "5h", "pct": 19.0, "resetsAt": "2026-11-18T12:00:00Z",
 "durationS": 18000, "scope": null}
```

- `scope` is `null` (account-wide), `{"model": "Fable"}` (Claude per-model weekly) or `{"group": "...", "bucket": "..."}` (an Antigravity bucket). `pct` can be `null`. `durationS` is `null` for an Antigravity window other than `5h` or `weekly`, since its length isn't known.
- Ids: `5h`, `7d` (Claude), `weekly` (Codex), `model:<name>`, and `<group>/<bucketId>/<window>` for Antigravity (groups can share a bucket).
- Weekly windows add the pace fields (`expectedPct`, `aheadOfPace`, ...) when computable; `countdown`/`clock` follow `resetsAt`.
- `spend`, `credits` and `creditAllowance` have no fixed period and stay only in `usage`.

## The `providers[]` section

The merged `ccswap list --json` adds `providers`, one entry per provider in display order, next to the unchanged `claude`/`codex`/`agy` sections:

```json
{"id": "claude", "label": "Claude Code", "schemaVersion": 1,
 "capabilities": {"switch": true, "strategies": ["best", "next-available", "consume-first"],
   "disable": true, "autoSwitch": true, "restartAfterSwitch": false, "sessionMode": true},
 "activeAccountNumber": 1, "accounts": [], "error": null}
```

`accounts` holds the same rows as that provider's section. **Per-provider errors:** if one provider fails, its top-level key is `null` and its `providers[]` entry has `accounts: []`, `activeAccountNumber: null` and `error` set to the message; the others still list, and the command exits 1 so a script that checks the exit code still sees the failure. If every provider fails, stdout is the error envelope instead, as before. `--provider X --json` is unchanged: the bare section, with no `providers` key.

## Codex session fields

Codex list account rows carry an additive `session` object. This is preserved both in the bare `ccswap codex list --json` / `ccswap list --provider codex --json` payload and under `codex.accounts` in the merged list. `ccswap codex status --json` adds a `sessions` array of `{ "number": N, "session": ... }` for every saved slot, including slots without a session home. Existing active-account fields keep describing the default login.

```json
{"state": "live", "capturePending": true, "runCount": 1, "shared": false}
```

`state` is `absent`, `idle`, `live`, `uncertain`, `stale` or `conflict` (priority: conflict, uncertain, live, stale, idle, absent). `capturePending` is true for live/uncertain homes, unapplied committed intents or unadopted session credentials. `runCount` is a nonnegative count of alive supervisors, not a guessed writer-PID count; `shared` is true when an active run opted into sharing. Session fields contain no paths, token claims, fingerprints, environment or prompts. See [Codex session mode](codex.md#session-mode-codex-run) for launch and recovery behavior. `codex run` has no wrapper `--json`; Codex's own JSON arguments belong after `--`.
