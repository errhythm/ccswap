# Claude Code statusline and mod

Both are off until you turn them on, and each can be turned off again at any time.

```bash
ccswap config set claude.statusline on   # off puts back the statusline you had before
ccswap config set claude.mod on          # off uninstalls the plugin
```

The same two switches are in the TUI's **Settings…** menu ("Claude statusline", "Claude Code mod") and in the menu bar's Settings menu. `ccswap config` shows their real state, read from Claude Code, so removing either by hand shows it as off.

**Statusline.** Sets Claude Code's `statusLine` to `ccswap statusline`:

```
Opus 5.5 │ ✍️ 12% │ my-repo (main*) │ ⏱ 14m │ ◑ medium
#2 you@work.com │ next: #1 1%
5h ━━━───────  28% ⟳ 2:49pm
7d ━━━━━━━───  70% ⟳ oct 11, 1:59pm
```

Line 1 is the model, context used (Claude Code's own figure), folder and git branch, session time and effort. Line 2 is the account this session is logged in as, which a `ccswap run` profile can make differ from ccswap's active one, and the account with the most headroom. The bars use the usage Claude Code reports, falling back to ccswap's cache; a cached figure older than 5 minutes is dimmed, and `(ahead)` marks a weekly window used faster than the week is passing. In a narrow terminal the statusline drops effort first, then session time, then the `next:` account. The statusline itself never calls the network. Your previous `statusLine` is saved in ccswap's settings (per Claude config folder) and restored when you turn it off. ccswap refuses to touch a `settings.json` that isn't valid JSON.

The statusline also passes Claude Code's 5h and 7d numbers back to ccswap's usage cache, so `ccswap auto`, `ccswap list` and the menu bar see the active account's usage seconds after each reply, with no extra request to the usage endpoint. A reading counts for the account the session is logged in as (a `ccswap run` profile included), and only when a reply changed it under the same login as the previous render, so numbers left on screen across a switch never count for the new account. A later fetch replaces them, and per-model and extra-usage windows still come from the fetch.

**Mod.** Installs the `ccswap` plugin from this repo's marketplace (`claude plugin marketplace add errhythm/ccswap`, then `claude plugin install ccswap@ccswap`). Needs Claude Code 2.1.287 or later with `claude` on your PATH. It adds:

- `/ccswap`: lists accounts. `/ccswap best`, `/ccswap next` and `/ccswap 2` (or an email) switch. These answer at once, even while Claude is working.
- `/ccswap pane`: a pane with four tabs. Press `c` Claude (usage bars, the slot's digit switches to it), `x` Codex, `h` History (recent switches), `s` Settings (threshold, strategy, binding windows, statusline). `r` refreshes, Esc closes.
- A band above the prompt when the active account passes your auto-switch threshold, with a button to switch to the best account. Typing that digit into an empty prompt presses it.
- A toast when the active account changes, for example after `ccswap auto` switches.

<img src="../assets/mod-pane-claude.png" width="760" alt="The ccswap pane in Claude Code: each account's 5h and 7d usage bars, emails masked, with a key to switch to #2">

`ccswap upgrade` and the menu bar's **Update** update the mod too when it's on. On Windows, or if you upgrade ccswap another way (such as `uv tool upgrade`), update it yourself:

```bash
claude plugin marketplace update ccswap
claude plugin update ccswap@ccswap
```

After turning the mod on or off or updating it, run `/reload-plugins` in any open Claude Code session. To install it by hand instead, run this at the Claude Code prompt:

```
/plugin install ccswap --marketplace errhythm/ccswap
```
