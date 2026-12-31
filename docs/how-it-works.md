# How it works

## Restarts and session behavior

- **Do you need to restart after switching?** For **Claude Code**, usually not. On **Linux and Windows**, credentials are stored in a file and Claude Code re-reads them whenever that file changes, so the new account takes effect on your next message — no restart needed. On **macOS**, credentials live in the Keychain, which Claude Code caches for about 30 seconds; a running session picks up the switch once that cache expires. Restart Claude Code (or close and reopen the VS Code extension tab) only if you want the change to apply instantly.
- **Running Codex sessions need a restart.** Unlike Claude Code, the Codex CLI reads `auth.json` once when it starts and keeps the login in memory — it never re-reads the file or caches it on a timer — and new `codex` sessions attach to a shared background server (`codex app-server --managed-daemon`) that does the same. After `ccswap codex switch` or `ccswap codex auto`, ccswap restarts that server when no Codex session is running, so the next session you start uses the selected account. A session that is already running keeps the old account until you quit and relaunch it; while one runs, ccswap also leaves the server alone so in-flight work isn't interrupted and tells you to quit Codex and run `ccswap codex resume`, which restarts the server and then resumes your session; ccswap also restarts it for you once no Codex session is left: on its own while its window, `ccswap auto` with Codex on, `ccswap codex auto` or the menu bar is open, otherwise the next time you run any `ccswap` command. This is a limitation of the Codex CLI, not ccswap — there is no flag, signal, or config setting that makes a live Codex reload credentials, and ccswap deliberately does not kill your running Codex process for you.
- **Continuing sessions after switching:** You can keep using the same Claude Code session after switching — run `ccswap switch` in any terminal and carry on. If you'd prefer a clean start, close and reopen Claude Code (or the VS Code extension tab) and use `--resume` to pick your previous session. Either way, the first message on the new account may use extra usage as its conversation cache rebuilds.

## What happens on add and switch

- Backs up provider credentials when you add an account
- Swaps only the account-specific Claude login (or Codex's file-backed
  `auth.json`) when you switch accounts; live account-independent OAuth state
  (such as MCP server logins) is preserved instead of being overwritten by a
  slot's older snapshot
- Account credentials stored securely using platform-appropriate methods
- Switches (manual and automatic) hold Claude Code's own credential locks while writing, so a swap never interleaves with a token refresh
- Auto-switch can refresh the active Claude login before Claude Code's own refresh window, so many parallel sessions don't all refresh at once (opt-in, `autoswitch.refreshAheadMinutes`, see [auto-switching](auto-switching.md#optional-refresh-ahead-of-expiry))
- Auto-switch freshens a target's token before activating it, and quarantines accounts whose refresh token has died (recover with `ccswap relogin N`, by re-adding it with `ccswap add --slot N`, or by replacing its stored credentials from a known-good export — a plain `ccswap import backup.cswap` replaces dead-token slots automatically)
- Usage numbers refresh every few minutes — faster for an account being used or close to switching, slower for idle ones — keeping ccswap comfortably inside Anthropic's rate limits however many dashboards you keep open on a machine. An age note like `· 6m ago` just means the next scheduled check hasn't come yet, not that something is stuck.
- Codex usage checks refresh inactive saved logins when possible; Codex sessions already running when you switch must be restarted (ccswap restarts Codex's background server itself when none is running)

## Where ccswap stores data

| Platform | Credentials | Config backups |
|----------|-------------|----------------|
| Windows | File-based (inside the backup directory, under `credentials/`) | `~/.claude-swap-backup/` |
| macOS | macOS Keychain (or explicit file backend) | `~/.claude-swap-backup/` |
| Linux / WSL | File-based (inside the backup directory, under `credentials/`) | `${XDG_DATA_HOME:-~/.local/share}/claude-swap/` |

On macOS a saved login of about 2 KB or more (usually one with MCP sign-ins) is kept as an owner-only file under `credentials/` too, because the Keychain tool takes a value that long only on its command line, where other users of the Mac can read it. The live login always stays in the Keychain, where Claude Code reads it.

Session-mode profiles (`ccswap run`) live under the backup directory in `sessions/`. Tool preferences (`settings.json`) and auto-switch state (`autoswitch_state.json` — cooldown and quarantined accounts; delete it to reset) live in the backup directory root. The time of the last completed account switch is also kept in the roster (`sequence.json`, key `lastSwitchAt`), so the cooldown after a switch still applies when `autoswitch_state.json` is deleted. `ahead-unwritten.json` exists only while a refresh-ahead login reached the account's backup but not the live login; it holds fingerprints, not tokens, and tells every ccswap process not to save the old login over the new one.

Codex saves sanitized quota snapshots in `codex/usage-N.json` beside its account roster. These contain the slot and public labels, last successful fetch time, quota windows, credits, allowance, banked resets and the last error class/attempt time. File-only consumers can read them without credentials; failed attempts preserve the last good measurement. See [Codex usage snapshots](codex.md#usage-snapshots-on-disk) for the schema and freshness rules.

Usage history rows live in `history/usage-YYYY-MM.jsonl` (Claude, in the backup directory root), `codex/history/` and `agy/history/`: one JSON line per changed reading, owner-only, no emails or tokens. See [Usage history](commands.md#usage-history).

On Linux/WSL, set `XDG_DATA_HOME` to override the default location.

The log file, `claude-swap.log`, is in the backup directory too. Add `--debug` to a command (`ccswap list --debug`) to record debug detail and print it to the terminal.

## macOS over SSH / headless

- On a Mac used only with the login Keychain locked, `ccswap config set credentials.backend file` makes Claude Code's plaintext credential file authoritative and keeps account backups under `credentials/`.
- Before switching, ccswap requires every managed account to have a usable file backup. If it refuses, remove the listed accounts, switch, then `ccswap add` each again after logging in; or, from a GUI terminal, `ccswap export <path>`, remove them, switch, then `ccswap import <path>`.
- It also refuses when the Keychain is readable and holds a newer Claude Code login than `~/.claude/.credentials.json`, or one it can't order against the file. That means Claude Code keeps its login in the Keychain on this Mac and the file is out of date. If Claude Code really runs here only over SSH, delete the leftover item with the `security delete-generic-password` command it prints.
- Going back to `auto` is refused when the Keychain holds an older login than the file: `auto` reads the Keychain first, so it would replace the login ccswap kept in the file. A newer Keychain login is fine, because that is the one `auto` should use.
- Change the backend with `ccswap config set`, not by editing `settings.json`. A hand edit to `file` skips the Keychain check above (file mode never reads the Keychain after that); switching to an account with no file backup is still refused (export skips it with a warning), and `ccswap config set credentials.backend auto` is the way back.
- Restart any running `ccswap auto`, menu bar, or TUI instance after changing the backend.
- Use file mode only when Claude Code will not run with the Keychain unlocked; `ccswap status` warns about residual items that would override the file and gives their removal commands.
- `ccswap run` (session mode) refuses with the file backend, because session profiles keep their credentials in the Keychain.
