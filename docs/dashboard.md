# Dashboard and menu bar

## Interactive dashboard (TUI)

Run `ccswap` on its own (or `ccswap tui`) for the full-screen dashboard: Claude Code and Codex appear together in labelled sections, with live usage, provider-correct switching, and auto-switching, all keyboard-driven. Arrow-key and Vim-style menu navigation wraps at both ends. The menu's **Settings…** screen cycles the theme, dashboard view, auto-switch threshold, and strategy, and toggles **Mask account info**. On macOS its **Auto-switch** row turns [background auto-switching](auto-switching.md) on or off: it installs or removes the same login service as `ccswap auto --install-service`, so it keeps running after you close the dashboard. The row reads `stopped` when the service is installed but not running; press Enter to remove it, and again to turn it back on. Masking hides email addresses and organization names on the dashboard, the `w` watch page, and the auto-switch view — including its candidate list and event log — while slot numbers and aliases stay visible so you can still switch. `m` toggles it from any screen, and the footer shows `Mask on` or `Mask off`. The same switch is `ccswap config set ui.mask on` (off by default). The dashboard view can show both providers or only Claude Code / Codex without stopping background updates for the hidden provider. While the auto-switch view is open, the providers it does not show are read every 30 minutes only, and again as soon as you leave it. `ccswap watch` opens straight into the live monitor using the selected dashboard view. Sections, add-login entries and view choices come from the provider registry, and each provider's actions follow its capabilities: a usage-only provider shows its accounts but offers no switch, auto-switch or disable entries. A usage window whose reset time has passed shows no figure, because the stored percentage describes the window that ended: its gauge reads `usage unknown` with `reset 3h 5m ago` and the time it ended, until the next reading arrives. Each account also shows its use plan (`use now`, `after 14:30`, `blocked until 14:30`, `~42% of 7d unused at reset 14:30`; a short marker on the compact rows), plus the same extra-usage, binding-limit, per-model share and early-reset markers as `ccswap list`; [commands.md](commands.md) explains what they mean. Works on macOS, Linux, and Windows.

`ccswap tui --auto` opens the Claude Code auto-switch view **live**, without asking, so a dashboard restarted unattended (after a reboot, or by a terminal multiplexer) goes on switching. Without the flag that view opens in dry-run, and `l` asks before it goes live.

Hover over a menu option for a short explanation. With the keyboard, highlight
a row and press `?` to read the same help; Esc closes it without activating the option.

## Menu bar (macOS)

Needs the `menubar` extra (macOS only):

```bash
uv tool install 'ccswap[menubar]'   # or: pipx install 'ccswap[menubar]'
ccswap menubar
```

Shows every account's 5h / 7d / spend usage and switches with a click (specific / rotate / best / next-available), plus the TUI's add / disable-enable / remove / refresh actions. Enable *Settings → Auto-switch accounts* to run the same engine as [`ccswap auto`](auto-switching.md) in the background; it shares the `autoswitch.*` settings, so the menu bar and CLI stay in sync. Off until you turn it on.

The popover's overview has one row per provider: the account in use, when its tightest window resets, and a ring with its 5-hour (inner) and weekly (outer) usage. Click a row for that provider's accounts and actions. OpenCode picks an account for each run, so its row shows the account with the most room. **Settings → General → Background** picks the translucent macOS material (the default) or the solid graphite look; the same setting is `ccswap config set menubar.background solid`. **Settings → Auto-switch → Strategy** picks `best` or `consume-first` (`autoswitch.strategy`) for every provider that auto-switches.

The icon is owned by a small wrapper bundle, `/Applications/ccswap Menubar.app`, that `ccswap menubar` builds (and refreshes after upgrades) on every start before hopping into it. That gives the process the bundle identifier `com.ccswap.menubar`, which is what menu bar managers (Dimble, Ice, Bartender, SaneBar) key on to list, hide and order an icon; a bare Python process has none and is invisible to them. It has to be `/Applications`: macOS resolves a status item's owner from the app's location, and for an app anywhere else the item's identity is nil, so the first time a manager hides anything the icon goes down with it. If `/Applications` is not writable the bundle lands in the data directory and you get a one-line warning. Set `CCSWAP_NO_BUNDLE=1` to run in the plain interpreter instead.

**Launch at login.** In the menu bar, open **Settings → General** and turn on **Launch at login**. In the classic menu, the switch is directly under **Settings**. At your next sign-in, macOS starts the menu bar without opening Terminal. Turn the switch off to skip future logins. You can keep using the menu bar for the rest of the session either way.

The CLI manages the same login agent and can also start or stop it immediately.

```bash
ccswap menubar --install-service     # start now, and at every login
ccswap menubar --service-status      # installed? loaded? pid?
ccswap menubar --uninstall-service   # stop it and remove the plist
```

The agent lives at `~/Library/LaunchAgents/com.ccswap.menubar.plist` and logs to `~/Library/Logs/com.ccswap.menubar.{log,err}`. Click **Update** in the menu to install the new version and restart the menu bar once any in-progress account switch finishes. It also updates the [Claude Code mod](statusline-and-mod.md) if it's on. With a plain uv installation, Update records the `menubar` extra so future upgrades keep the GUI libraries. A terminal `ccswap upgrade` does the same, and leaves the menu bar on its old version if the new one can't load the GUI.
