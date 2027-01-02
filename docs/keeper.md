# Sign in once for all your machines

`ccswap keeper` keeps your logins on one machine that is always on, and lends them to your other machines over SSH. You sign each account in once, on the keeper. The keeper renews the logins, so the other machines never ask you to sign in.

It covers Codex and Grok. It can also keep `CLAUDE.md`, `AGENTS.md`, and T3 Code favorite models the same everywhere.

## Why not Claude or Antigravity

Their terms restrict what other tools may do with a login. Anthropic says [developers may not "collect, store, or intermediate" Claude.ai credentials](https://code.claude.com/docs/en/legal-and-compliance), and [Google's Antigravity terms](https://antigravity.google/terms) don't allow its OAuth tokens in third-party tools. So the keeper doesn't hold those logins: sign in to Claude Code and Antigravity on each machine.

## Why not copy the login file

Codex refresh tokens are single use. If two machines hold copies of one login, the first to renew it signs the other out. With a keeper, only one machine can renew, and the login it lends has no refresh token.

## Set it up

You need ccswap on every machine, and SSH access from each machine to the keeper without a password prompt (keys, or Tailscale SSH).

On the keeper, sign each account in under a short name:

```bash
ccswap keeper login codex work
ccswap keeper login codex home
ccswap keeper login grok work
ccswap keeper install              # renew at login from now on (macOS)
```

On each other machine:

```bash
ccswap keeper connect my-server codex grok   # an SSH host name
ccswap keeper sync                           # borrow now
ccswap keeper install                        # keep borrowing (macOS)
```

To use the logins on the keeper itself, run `ccswap keeper connect local codex grok` there.

On Linux, run `ccswap keeper run` under your own service manager. The keeper itself must be macOS or Linux; a borrowing machine can also be Windows.

## Which account a machine gets

With several accounts for one provider, a machine keeps its account until that account is 80% used, then moves to the one with the most quota left. `--prefer` names an account to go back to whenever it has room:

```bash
ccswap keeper connect my-server codex grok --prefer codex=work
```

The keeper reads Codex usage. Grok usage is not read, so machines stay on the account they have.

Running sessions keep the account they started with. A borrowed login stays valid until it expires, even after the machine moves to another account.

## What each provider lends

| Provider | What a machine gets | Works without the keeper for |
| --- | --- | --- |
| Codex | An access token, no refresh token | 5 to 10 days |
| Grok | An access token, no refresh token | 3 to 6 hours |

Codex running without a refresh token is not something OpenAI documents. A future Codex release could reject it.

## Your own logins are safe

ccswap never overwrites a login it did not put there. If a machine already has one, or you later sign in or switch accounts there, `sync` reports it and changes nothing. To borrow instead, run `ccswap keeper sync --replace`. The old login is saved next to the file as `*.before-keeper-<date>`.

Don't run `ccswap codex add` on a borrowed login. A new slot would hold only the borrowed token and stop working when it expires. When switching away from a borrowed Codex login or re-adding it, ccswap keeps any renewable login already saved in the slot. Switching back restores that saved login.

## Shared CLAUDE.md and AGENTS.md

```bash
ccswap keeper connect my-server codex --files
```

`--files` shares `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`. Name other Markdown files under your home directory to share those instead. Each `connect` replaces the machine's earlier list of providers and files.

Edit a file on any machine and the others get it on their next sync, every 30 minutes or when you run `ccswap keeper sync`. The first machine to sync a file provides the starting copy, so begin with the one that has the version you want.

If a file changed on this machine and on the keeper, ccswap changes neither and asks you to choose:

```bash
ccswap keeper sync --use mine      # this machine's version wins
ccswap keeper sync --use theirs    # the keeper's version wins; yours is saved as *.before-keeper-<date>
```

`--use keeper` is an alias for `--use theirs`. The choice applies to every file in conflict. Deleting a shared file on one machine does not delete it elsewhere; the next sync puts it back. To stop sharing it, run `connect` again without it.

## Shared T3 Code favorite models

```bash
ccswap keeper connect my-server --t3-favorites
```

`--t3-favorites` syncs the `favorites` list in `~/.t3/userdata/settings.json` across every connected machine, patching only `favorites` atomically so T3 Code hot-reloads the change.

On a machine's first sync, its favorites are unioned with the keeper's list so nothing is lost. After that, each machine tracks the list both sides last agreed on: starring a model on one machine and starring another on a second machine merge cleanly, unstarring removes it everywhere, and an offline machine catches up on its next sync without reverting newer changes. Pass `--use mine` or `--use theirs` on `sync` to force one side's list onto the other.

## Commands

```bash
ccswap keeper login PROVIDER NAME      # sign an account in (codex, grok)
ccswap keeper remove PROVIDER NAME     # forget it
ccswap keeper connect HOST [PROVIDER...] [--prefer PROVIDER=NAME] [--files [PATH...]] [--t3-favorites]
ccswap keeper sync [--replace] [--use mine|theirs|keeper]
ccswap keeper status                   # kept logins, what is borrowed, the service
ccswap keeper install | uninstall      # run it at login (macOS)
ccswap keeper run                      # the same loop in this terminal
```

`lease`, `exchange-files`, and `exchange-t3-favorites` are what other machines run over SSH.

## Security

- The keeper opens no port. Access to it is access over SSH.
- Any machine that can SSH to the keeper as you can read every login on it. Treat the keeper like a password store: encrypt its disk and limit who can log in.
- Logins are plain files with mode 0600 in `keeper/` inside the ccswap data directory (`~/.claude-swap-backup` on macOS).
- Shared files are limited to Markdown under your home directory. They still carry instructions your agents follow, so a machine that can edit them can steer agents on the others.
- API keys in the environment are never lent and are hidden from the sign-in and renewal commands.
- A machine you lose keeps its borrowed logins until they expire. Revoke them from the provider's account page.
