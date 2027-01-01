# Grok CLI accounts

`ccswap` manages file-backed logins for the Grok CLI (`~/.grok/auth.json`, or `$GROK_HOME/auth.json` when `GROK_HOME` is set).

## Commands

Sign in with `grok login`, then save the login:

```bash
ccswap grok add
ccswap grok list
ccswap grok list --json
ccswap grok status
ccswap grok switch 2
ccswap grok switch user@example.com
ccswap grok remove 2
```

Grok accounts also appear in `ccswap list`, `ccswap list --provider grok`, the interactive dashboard (`ccswap`), and the macOS menu bar app.

## How custody works

- Saved logins live under `<ccswap-backup-root>/grok/` (`accounts.json` and `credentials-<slot>.json`, written with `0600` permissions inside a `0700` directory).
- Before switching, `ccswap` saves the current live `auth.json` back to its slot (or into a new slot if it was not saved yet), so refreshed tokens and unsaved logins are not lost.
- A login borrowed from [`ccswap keeper`](keeper.md) has no refresh token, so it never replaces a saved login that has one.
- `ccswap` waits for Grok to finish renewing a login before it saves or switches one. If Grok stays busy, it stops with `Grok is renewing its login, try again` and changes nothing.
- API key logins can be saved and switched too. They are listed as `api-key-<digest>@grok.local`, never with the key itself.
- Running Grok sessions may need to be restarted after a switch to pick up the new login.
- Symlinked `auth.json` files and corrupt JSON are refused rather than overwritten.

## Usage readings

`grok usage` does not currently report plan usage outside an interactive Grok session (`grok usage --json` exits with `grok usage can't show your plan's usage here yet. Run /usage inside grok instead`), and headless `grok -p` treats `/usage` as a prompt rather than a slash command. Because there is no reliable non-interactive usage read yet, Grok accounts list without usage bars and auto-switch is not enabled for Grok in this release.
