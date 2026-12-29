# Run multiple accounts at the same time (session mode)

Launch Claude Code as a specific account in the current terminal only — every other terminal and the VS Code extension stay on your default account, so two accounts can work in parallel.

```bash
ccswap run 2                     # launch Claude Code as account 2, here only
ccswap run user@example.com      # by email
ccswap run 2 -- --resume         # everything after '--' is forwarded to claude
ccswap run 2 --share-history     # share your chat history with this account too
ccswap run 2 --require-session   # refuse rather than run plain claude if 2 is the default login
ccswap run --auto-pick           # pick the least busy account, bypassing directory mappings
ccswap run --fail-closed         # auto-pick or exit 3 instead of falling back to the default login
ccswap run --fail-closed --quiet # hide informational notices on stderr (warnings and errors still print)
```

Sessions use your normal `~/.claude` setup (settings, CLAUDE.md, skills, MCP servers, etc.), but each account keeps its own chat history — pass `--share-history` if you want your accounts to continue the same conversations, or `ccswap config set run.shareHistory on` to make that the default (`--no-share-history` overrides it; Windows warns and keeps per-account history).

Running the account that is already your default login launches plain `claude` on that login instead of a session (a second copy of the active credential would go stale). Scripts that need the isolation guaranteed can pass `--require-session`, which refuses in that case instead.

**API-key accounts.** `ccswap run N` starts an API-key account too, and always in a session profile, also when it is your default login. The profile holds no login, only the onboarding state and the key's approval, so Claude Code does not ask about the key. ccswap hands the key to claude as `ANTHROPIC_API_KEY` and drops, with a warning, any other auth variable of your shell and `ANTHROPIC_BASE_URL`. Claude Code's own configuration still decides where the key goes: a base URL set under `env` in `settings.json` or in a project's `.claude/settings.json` receives it (the [extra-usage guard](guard.md) forwards it unchanged), and a provider such as Vertex selected in your shell can too. The key is also in the environment of the processes claude starts, hooks for example. API usage is billed by use, so auto-pick never chooses such an account, and in a directory mapping it runs only when the list holds no other kind of account.

ccswap writes its own launch notices to stderr, so stdout carries only what claude prints: `ccswap run 2 -- -p "…" --output-format json | jq` works.
  
A session refreshes its own copy of the account's token, so once it exits, the credential it rotated is captured back into the account's stored backup before a switch or usage check uses that backup. While a session is still running, `ccswap switch` refuses to move the default login onto its account if the stored backup has already fallen behind (activating it could only fail); exit the session first, or pick another account. While a session runs, its account's usage is read with the session's own credential and never refreshed by ccswap; a read the server refuses shows as token expired, and is not requested again, until the session renews the credential on its next call.

When the stored login of an account is refused (`invalid_grant`), `ccswap run`
starts nothing, leaves the session profile as it is and says to sign in again
with `ccswap relogin N`. Auto-switch passes over that account until then.

`ccswap run` joins a running session's profile, but refuses when a `/login`
inside that session signed it in to another account.

## Profile safety when session records cannot be read

If session records or profile folders can't be read, ccswap can't tell whether
Claude is running. It refuses profile removal and defers token refresh;
backup updates preserve the profile's credentials until it is safe to replace
them. Restore access and retry. A record cut off by a crash doesn't count once
the process it is named after is gone.

## Sharing details — MCP servers & chat history

- With `--share-history`, a session started under one account shows up in `--resume` under the others, and nothing already saved is lost.
- User-scope MCP servers (`claude mcp add -s user`) are mirrored from your default profile on every launch — manage them there; changes made inside a session don't persist. Definitions are copied as-is (including inline `env`/`headers` values), but MCP OAuth logins are not — HTTP servers may ask you to authenticate once per profile via `/mcp`.
- `--no-share` turns sharing off and removes the mirrored MCP config (profiles that never mirrored are left alone).

## Map accounts to directories — auto-pick per repo

Bind a directory to an account, and a bare `ccswap run` there launches that account in session mode — e.g. work account in work repos, personal elsewhere:

```bash
ccswap map 2 ~/work/client-app   # map a directory to account 2
ccswap map user@example.com      # map the current directory
ccswap map 4,1 ~/work/client-app # prefer 4, fall back to 1 (see below)
ccswap map --add 1 ~/work/client-app   # append a fallback to an existing mapping
ccswap map                       # list mappings
ccswap unmap ~/work/client-app   # remove one (defaults to current directory)

cd ~/work/client-app/src
ccswap run                       # → account 2, session mode
```

A mapping can hold several accounts in order. `ccswap run` picks the first one with room: under the autoswitch thresholds for the 5h and weekly windows (the same check `run.autoPick` uses), and not disabled. If all are over, it takes the one with the most headroom, as `switch --strategy best` ranks. Unknown usage counts as room, so with no usage data the first account wins. When the pick isn't the first, `ccswap run` prints which account it chose and why. `ccswap unmap` removes the whole path mapping. Mappings from older versions (one account) keep working. Mapping is Claude-only today; Codex and Antigravity have no per-directory mapping.

Subfolders inherit the nearest mapped ancestor. In an unmapped directory, `ccswap run` just launches plain `claude` with your default login. Mappings are per-machine (not part of `ccswap export`) and are cleaned up when their account is removed.

## Spread parallel sessions across accounts

Turn on `ccswap config set run.autoPick on` and a bare `ccswap run` in an unmapped directory starts on the least busy account instead of plain `claude`. Mappings still win unless you pass `--auto-pick`, which forces auto-pick for that launch and ignores directory mappings. The pick runs on cached usage only, so launch stays fast:

1. Each gated window (plus any per-live-session reserve from `run.reservePercent5h` or `run.reservePercent7d`) is checked against its autoswitch threshold, capped at `guard.blockThreshold` (default 98%). Accounts at or over that limit in any gated window are skipped, as are disabled and broken ones.
2. The account with the fewest live sessions goes first. Session-mode sessions count on their own account, and plain `claude` processes on the default login count on the active account.
3. Ties go to the account with the most headroom, then to the lowest slot. Accounts with unknown usage rank after known ones.

ccswap prints one line first, for example `ccswap run: picked account 2 (x@y), 0 live sessions, 31% used`. If the pick is the active default login it runs plain `claude` there, as `ccswap run <n>` does. Pass `--quiet` to hide informational notices on stderr (such as the picked-account line, the direct-launch notice, and the session-mode launch banner); warnings and errors still print.

Without fail-closed, if no account has room you get plain `claude` on the default login and a note saying so. With `--fail-closed` (or `ccswap config set run.failClosed on`), `ccswap run` implies auto-pick in unmapped directories and exits with status 3 instead of falling back to the default login when no account has room, when a mapped account no longer exists, or when the picker fails. Exit code 3 also takes precedence when `--fail-closed` is combined with `--require-session`.

In fail-closed mode, account selection uses two tiers over accounts with known usage first. The first tier picks accounts below `autoswitch.threshold` (capped at `guard.blockThreshold`), with `run.reservePercent5h` and `run.reservePercent7d` applied per live session. Only when every known account is at or above that line does the second tier run, accepting accounts with known usage below `guard.blockThreshold` (default 98%) with concurrency reserve disabled. This means fail-closed can start sessions above `autoswitch.threshold` rather than stranding remaining free quota. Per-window overrides stricter than `autoswitch.threshold` (such as a lower `autoswitch.threshold7d` or model threshold) still apply in the second tier. Accounts with unknown usage are used only when no known account qualifies in either tier.
