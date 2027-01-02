<p align="center">
  <img src="https://raw.githubusercontent.com/errhythm/ccswap/main/assets/ccswap-logo.png" width="112" alt="ccswap logo: two Cs joined into one loop, 30% filled like a loading ring, on a deep green tile">
</p>

<h1 align="center">ccswap</h1>

<p align="center">Multi-account and usage manager for Claude Code, Codex, Antigravity and OpenCode.</p>

<p align="center">
  <a href="https://pypi.org/project/ccswap/"><img src="https://img.shields.io/pypi/v/ccswap?label=PyPI&labelColor=173F33&color=4FA67B" alt="PyPI version"></a>
  <a href="https://pypi.org/project/ccswap/"><img src="https://img.shields.io/pypi/pyversions/ccswap?label=Python&labelColor=173F33&color=4FA67B" alt="Python versions"></a>
  <a href="https://pypi.org/project/ccswap/"><img src="https://img.shields.io/pypi/dm/ccswap?label=Downloads&labelColor=173F33&color=4FA67B" alt="Monthly downloads"></a>
  <a href="https://github.com/errhythm/ccswap/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/errhythm/ccswap/ci.yml?branch=main&label=CI&labelColor=173F33&color=4FA67B" alt="CI status"></a>
  <a href="https://github.com/errhythm/ccswap/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/ccswap?label=License&labelColor=173F33&color=4FA67B" alt="License"></a>
  <br>
  <img src="https://img.shields.io/badge/macOS%20%7C%20Linux%20%7C%20Windows-4FA67B?label=Runs%20on&labelColor=173F33" alt="Runs on macOS, Linux and Windows">
  <a href="https://www.raycast.com/errhythm/ccswap"><img src="https://img.shields.io/badge/Raycast-Store-4FA67B?labelColor=173F33&logo=raycast&logoColor=white" alt="Raycast Store"></a>
</p>

<p align="center">
  <a href="https://github.com/errhythm/ccswap#quick-start">Install</a> ·
  <a href="https://github.com/errhythm/ccswap/blob/main/docs/commands.md">Commands</a> ·
  <a href="https://github.com/errhythm/ccswap/blob/main/docs/auto-switching.md">Auto-switching</a> ·
  <a href="https://github.com/errhythm/ccswap#raycast-extension">Raycast</a> ·
  <a href="https://github.com/errhythm/ccswap#documentation">Docs</a>
</p>

<p align="center"><img src="https://raw.githubusercontent.com/errhythm/ccswap/main/assets/tui-dashboard.png" width="760" alt="ccswap dashboard: Claude Code, Codex, Antigravity, Grok and OpenCode accounts with their usage, and what auto-switch does next and the recent switches beside them"></p>

## What it does

- Keeps several Claude Code and Codex CLI logins side by side and switches the active one with `ccswap switch 2` or `ccswap codex switch 2`.
- Pools several Google AI Ultra accounts for [OpenCode](https://opencode.ai/docs/providers/#google), tracks each one's monthly allowance, and starts OpenCode on one that still has room.
- Shows every account's 5-hour, 7-day and Codex weekly usage with reset times in `ccswap list`. A `last read 2h ago (http-429)` line above an account's numbers means its latest check failed, and a row reading `?   reset <time>` (a bare `?` in the menu bar) is a window that has reset since the numbers were read.
- On a colour terminal `ccswap list` and `ccswap status` draw a severity-coloured usage bar per window; `ccswap config set ui.usageBars off` turns them off (piped output, `--json` and `NO_COLOR` never get bars).
- `ccswap auto` switches to the account with the most quota left once the active one crosses 90%, before the rate limit hits.
- `ccswap run 2` starts Claude Code as account 2 in one terminal only, so two accounts work in parallel.
- A full-screen dashboard (`ccswap`) on macOS, Linux and Windows, and an optional macOS menu bar app.
- A [Raycast extension](https://www.raycast.com/errhythm/ccswap) that lists accounts with their usage and switches with one keystroke.
- `--json` output and exit codes for scripts and cron.

## Quick start

```bash
uv tool install ccswap     # or: pipx install ccswap

# Log into Claude Code with your first account, then:
ccswap add
# Log in with the next account, then:
ccswap add
# Or add an account without leaving the current login (paste the code back):
ccswap login

ccswap list       # every account's usage and reset times
ccswap list --usable-first  # usable accounts first, then those at a limit by when they free up
ccswap switch 2   # or: ccswap switch --strategy best
ccswap auto       # or let it switch for you before a limit is hit
```

Codex accounts work the same way: run `codex login`, then `ccswap codex add`.

For personal Google Antigravity accounts, sign in with `agy`, then run `ccswap agy add`. Use `ccswap agy usage` for every quota group and `ccswap agy switch 2` to change the shared login. Set `ccswap config set autoswitch.antigravity true` and `ccswap auto` switches it for you on the Gemini quota. Existing CLI, App and IDE sessions may need a restart. [Antigravity accounts](docs/antigravity.md)

**OpenCode with Google AI Ultra.** OpenCode can sign in with a Google AI Ultra plan (`/connect`, then *Google AI Ultra plan*). That is a plan sign-in, not an OpenCode tier: ccswap calls the feature `opencode-ultra` and shows it as **OpenCode** with a *Google AI Ultra* plan tag. Run `ccswap opencode-ultra login` once per personal Google account. Each account gets its own isolated OpenCode data directory, and `ccswap opencode-ultra run --auto-pick -- <args>` launches OpenCode on one that hasn't hit its monthly allowance (the 402). `ccswap opencode-ultra usage` shows each account's 30-day spend. The dashboard and menu bar list these accounts too; adding one needs a terminal, so they point you to the `login` command. [OpenCode Ultra accounts](docs/opencode-ultra.md)

For Grok CLI accounts, sign in with `grok login`, then run `ccswap grok add`, `ccswap grok list`, `ccswap grok switch 2`, or `ccswap grok remove 2`. [Grok accounts](docs/grok.md)

You usually don't need to restart Claude Code after a switch. Running Codex sessions do; ccswap restarts Codex's background server for you when none is running. See [restarts](https://github.com/errhythm/ccswap/blob/main/docs/how-it-works.md#restarts-and-session-behavior).

## Common tasks

**Switch by quota.** `ccswap switch --strategy best` picks the account with the most quota left. `--strategy consume-first` picks the one whose weekly limit resets soonest, so none of it expires unused. [All switch options](https://github.com/errhythm/ccswap/blob/main/docs/commands.md#switch-accounts)

**Switch automatically.** `ccswap auto` polls every 60 seconds and is safe to run while Claude Code works. Thresholds, per-model limits, cron mode and strategies are in [auto-switching](https://github.com/errhythm/ccswap/blob/main/docs/auto-switching.md). To let open Claude Code sessions carry on after a switch without asking, run `ccswap config set claude.disableAccountDialog true`.

Optional [five-hour window warming](docs/auto-switching.md#optional-five-hour-window-warming) sends a minimal Haiku prompt for idle Claude accounts. It uses subscription quota and is disabled by default.

**Two accounts at once.** `ccswap run 2` launches Claude Code as account 2 in this terminal only. `ccswap map 2 ~/work` makes a bare `ccswap run` pick account 2 in that folder. `ccswap rc 2 laptop` is short for `ccswap run 2 -- remote-control --name laptop` (Remote Control; `-w` and `-c` are shortcuts). [Session mode](https://github.com/errhythm/ccswap/blob/main/docs/session-mode.md)

**Codex sessions.** `ccswap codex run 2` launches an account in a private home; the default login runs plain Codex. [Codex session mode](https://github.com/errhythm/ccswap/blob/main/docs/codex.md#session-mode-codex-run)

**Codex.** `ccswap codex list`, `codex switch` and `codex auto` mirror the Claude commands. Codex must use its file credential store. [Codex accounts](https://github.com/errhythm/ccswap/blob/main/docs/codex.md)

**Dashboard.** Run `ccswap` for the dashboard above, or `ccswap watch` for a live usage monitor. In Settings, **Quota display** chooses whether percentages count up or down. **Quota labels** chooses when to append “used” or “left”. To count down with plain percentages, set `ui.quotaDisplay` to `remaining` and `ui.quotaLabels` to `none` with `ccswap config set`. [Dashboard and menu bar](https://github.com/errhythm/ccswap/blob/main/docs/dashboard.md)

**Menu bar (macOS).** `ccswap menubar` puts every provider's usage one click away: switch or add accounts, pick a switch strategy, turn auto-switch on and change settings from the popover. Each account also shows its use plan (`use now`, `after 14:30`, `blocked until Dec 9 08:00`), the same label as the `use` row in `ccswap list`. Turn on **Launch at login** in Settings to start the menu bar automatically when you sign in. It needs the extra: `uv tool install --force "ccswap[menubar]"`. Prefer a plain text menu? Set `menubar.style` to `classic`.

<p align="center">
  <img src="https://raw.githubusercontent.com/errhythm/ccswap/main/assets/menubar-popover.png" width="360" alt="ccswap menu bar popover: one row each for Claude Code, Codex, Antigravity, Grok and OpenCode, with the account in use, and a usage ring for every provider except Grok">
  <img src="https://raw.githubusercontent.com/errhythm/ccswap/main/assets/menubar-popover-claude.png" width="360" alt="ccswap menu bar popover on the Claude Code tab: the active account, its auto-switch toggle, 5-hour and weekly usage, and a Switch account card with Best, Next available and Consume first strategies">
</p>

**Quota in T3 Code.** `ccswap hub install` runs a small read-only server at login that speaks CLIProxyAPI's management API. In T3 Code, add a CLIProxyAPI hub with the URL `http://127.0.0.1:8317` and the key from `ccswap hub key`, and every ccswap account shows its quota there. No token leaves ccswap. [T3 Code hub](docs/hub.md)

**One sign-in for all your machines.** `ccswap keeper` keeps your Codex and Grok logins on one always-on machine and lends them to the others over SSH. It can also keep `CLAUDE.md` and `AGENTS.md` the same everywhere. [Keeper](docs/keeper.md)

**Stop paid extra usage.** `ccswap guard install` runs a local proxy. Point Claude Code at it with `ANTHROPIC_BASE_URL=http://127.0.0.1:8318`, and once an account runs out of plan quota it answers with a 429 instead of letting the request bill as extra usage. [Extra-usage guard](docs/guard.md)

**Inside Claude Code.** An optional statusline and a `/ccswap` pane, both off until you turn them on. [Statusline and mod](https://github.com/errhythm/ccswap/blob/main/docs/statusline-and-mod.md)

## Documentation

- [Commands](https://github.com/errhythm/ccswap/blob/main/docs/commands.md): every command, expired tokens, adding a raw token or API key
- [Automatic switching](https://github.com/errhythm/ccswap/blob/main/docs/auto-switching.md)
- [Session mode](https://github.com/errhythm/ccswap/blob/main/docs/session-mode.md)
- [Codex accounts](https://github.com/errhythm/ccswap/blob/main/docs/codex.md)
- [Antigravity accounts](docs/antigravity.md)
- [OpenCode Ultra accounts](docs/opencode-ultra.md)
- [Grok accounts](docs/grok.md)
- [Dashboard and menu bar](https://github.com/errhythm/ccswap/blob/main/docs/dashboard.md)
- [T3 Code hub](docs/hub.md): show ccswap quota in T3 Code as a CLIProxyAPI hub
- [Keeper](docs/keeper.md): sign in once for all your machines, and share CLAUDE.md and AGENTS.md
- [Extra-usage guard](docs/guard.md): a local proxy that stops Claude Code before it bills paid extra usage
- [Statusline and mod](https://github.com/errhythm/ccswap/blob/main/docs/statusline-and-mod.md)
- [Configuration, backup and sharing](https://github.com/errhythm/ccswap/blob/main/docs/configuration.md)
- [JSON output for scripting](https://github.com/errhythm/ccswap/blob/main/docs/json.md)
- [How it works](https://github.com/errhythm/ccswap/blob/main/docs/how-it-works.md): restarts, credential handling, where data is stored
- [Privacy and usage stats](docs/privacy.md): what the opt-in usage stats send, and how to turn them off

## Agent skill

`skills/ccswap-orchestration/` teaches a coding agent to check account headroom before a big fan-out and to pick a switch strategy under quota pressure:

```bash
npx skills add errhythm/ccswap --skill ccswap-orchestration
```

## Raycast extension

The extension in `raycast/` adds two commands. **Show Accounts** lists every Claude Code and Codex account with its 5-hour and 7-day usage. Enter switches to the selected account and ⌘B switches to the one with the most quota left. **Switch to Best Account** does the same for Claude Code without opening a window.

It runs this CLI, so install ccswap first, then install the extension from the Raycast Store:

<a title="Install ccswap Raycast Extension" href="https://www.raycast.com/errhythm/ccswap"><img src="https://www.raycast.com/errhythm/ccswap/install_button@2x.png?v=1.1" height="64" alt="Install ccswap from the Raycast Store" style="height: 64px;"></a>

Or open Raycast, run **Store**, and search for `ccswap`. To run an unreleased build from a clone instead:

```bash
git clone https://github.com/errhythm/ccswap && cd ccswap/raycast
npm install && npm run dev   # loads it into Raycast; stop with Ctrl+C, the commands stay
```

[Setup, binary path and restart notes](https://github.com/errhythm/ccswap/blob/main/raycast/README.md)

## Updating and uninstalling

```bash
ccswap upgrade        # detects uv or pipx and upgrades; updates the Claude Code mod if it's on

ccswap purge          # remove all ccswap data, then:
uv tool uninstall ccswap    # or: pipx uninstall ccswap
```

To stay on the 0.x series (before the 1.0 redesign): `uv tool install --force "ccswap<1"` (or `pipx install --force "ccswap<1"`).

From source: `git clone https://github.com/errhythm/ccswap.git && cd ccswap && uv sync && uv run ccswap help`.

## Requirements

- Python 3.12+
- Claude Code, Codex CLI and/or Antigravity
- A file-backed login for managed Codex accounts

## Support

If ccswap saved you from a rate limit, a ⭐ on [GitHub](https://github.com/errhythm/ccswap) helps other people find it. Bugs and ideas go in [issues](https://github.com/errhythm/ccswap/issues).

## License and credits

`ccswap` began as a fork of [claude-swap (`cswap`)](https://github.com/realiti4/claude-swap) by Onur Cetinkol, and still carries the original MIT license and credit for that. Since then it's grown into its own project: no more tracking upstream, no `cswap` compatibility, its own package and release line, and Codex and Antigravity support. It's MIT-licensed too, so fork it, file issues, send PRs, whatever's useful to you.

[LICENSE](https://github.com/errhythm/ccswap/blob/main/LICENSE) keeps Onur Cetinkol's original copyright notice next to ccswap's.

The Claude, Codex and Antigravity logos in the menu bar belong to Anthropic, OpenAI and Google. ccswap uses them only to show which provider an account belongs to and isn't affiliated with any of them. Sources are in [provider logos](https://github.com/errhythm/ccswap/blob/main/docs/provider-logos.md).
