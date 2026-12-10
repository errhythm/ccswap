# Extra-usage guard

`ccswap guard` is a small proxy on your own machine. Claude Code sends its requests to it, and it passes them on to `api.anthropic.com`. When an account runs out of plan quota and its next message would be billed as paid extra usage, the guard answers with a 429 instead, so nothing is charged. Claude Code shows the 429 like a normal rate limit.

It does nothing until you start it and point Claude Code at it.

## Set it up

On macOS, install it as a launchd service so it starts at login:

```bash
ccswap guard install          # start now, and at every login
```

Then tell Claude Code to use it, in your shell profile or in the `env` block of `~/.claude/settings.json`:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8318
```

Restart Claude Code after setting it. On Linux or Windows, or to try it out, run it in the foreground instead:

```bash
ccswap guard serve            # Ctrl-C to stop
```

| Command | What it does |
| --- | --- |
| `ccswap guard serve [--host H] [--port P] [--debug]` | Run the proxy in the foreground |
| `ccswap guard install [--host H] [--port P]` | Install and start the launchd service (macOS) |
| `ccswap guard uninstall` | Stop and remove the service |
| `ccswap guard status [--json]` | Whether the service and proxy are up, with forwarded, blocked and tripped counts, the block threshold, and [coverage](#check-coverage) |

To stop using it, run `ccswap guard uninstall` **and** remove `ANTHROPIC_BASE_URL`. If the variable stays set while the guard is down, Claude Code can't connect at all.

## Check coverage

`ccswap guard status` also says whether Claude Code actually goes through the guard. It reads `env.ANTHROPIC_BASE_URL` from the same settings files the startup check reads (`~/.claude/settings.json`, `settings.local.json`, the current folder's `.claude/` settings, then managed settings; the last one that sets it wins):

- `routed`: the effective value is this guard.
- `conflict`: it points at another gateway.
- `not routed`: nothing sets it. The output shows the line to add to `~/.claude/settings.json`.

When no settings file sets it, the `ANTHROPIC_BASE_URL` exported in the shell running `status` is the effective value. When a settings file does set it and the shell has a different, non-guard value, that is reported too. A URL with a malformed port never counts as the guard.

On macOS it also reads `~/Library/LaunchAgents/*.plist` (read-only, skipping disabled jobs and files it can't parse) and lists:

- jobs that run the Claude Code binary directly (a `.../claude` path, or `claude -p` in a shell command) instead of through `claude-auto` or `ccswap run`. They're still covered by the settings file, but don't get account auto-pick.
- jobs that bypass the guard: they set their own `ANTHROPIC_BASE_URL`, or pass `--setting-sources ""`, which skips the user settings that route through the guard.

`--json` adds all of this under a `coverage` key. The other keys and the exit code are unchanged.

## When it blocks

After every reply, the guard reads Anthropic's rate-limit headers for that account. It blocks the account's further `POST /v1/messages` requests when any of these is true:

- the reply says plan quota is used up and overage is `allowed` or `allowed_warning`, so the request was paid
- the reply was a 200 even though plan quota was rejected, meaning it was billed outside the plan
- overage is allowed and the 5-hour, 7-day or a per-model window (Fable, say) has reached `guard.blockThreshold` (98% by default)
- plan quota is rejected and no overage applies

The block lasts until the window that tripped it resets. A blocked request gets a 429 with a `Retry-After` header and the reason. Use `ccswap run --auto-pick`, switch accounts, or wait for the reset.

Blocks are kept per account, not per token. When Claude Code refreshes its login, the new token maps to the same account and stays blocked. Blocks are saved to `guard-state.json` in the ccswap backup folder, so a restart or `ccswap upgrade` doesn't clear them. If two replies trip the same account, the later reset wins.

The guard reacts after the fact. The first paid request is already billed by the time the headers say so, and one very large request at 97% can still cross the line. Use it as a backstop, next to `autoswitch` thresholds and `notify` [spend alerts](auto-switching.md#notifications).

## Accounts it doesn't know

The guard matches each request's token to a saved ccswap account: the account's backup, the previous backup, its `ccswap run` session profile and the active login. A message request whose token matches none of them gets a 403, because the guard can't tell which account would be billed. Other endpoints pass through, and so does everything when `guard.blockExtraUsage` is off.

You'll see the 403 right after `claude /login` to an account you haven't added. Run `ccswap add` and retry. If the account is already added, check the guard can read its credentials (on macOS, that the Keychain is unlocked). The guard rescans credentials at once when it sees a new token, and at most every 10 seconds for a token it has already failed to match.

An API key (`sk-ant-...`) that isn't a saved account is forwarded unchanged instead of refused. API-key usage is billed to the key's API organization, never to a subscription's extra usage, so there is nothing for the guard to block. This keeps scripts and tools that bring their own `ANTHROPIC_API_KEY` working when they inherit `ANTHROPIC_BASE_URL` from Claude Code. The guard logs each such key once, at info level and by hash only. An OAuth token it can't match still gets the 403, since it may be a subscription login you haven't added.

If the active account switches while the guard is rescanning credentials, the scan can't tell which account the active token belongs to. The guard answers that request with a retryable 503 and `Retry-After` instead of a 403, and the retry resolves once the switch has finished.

`credentials.backend` is read when the guard starts, so restart the guard after changing it.

## Safety

- It only binds to loopback (`127.0.0.1`, `::1`, `localhost`) and refuses any other address.
- It never adds credentials. It forwards the `Authorization` header Claude Code sent, so another program on the machine has no token to spend through it.
- The upstream host is fixed to `api.anthropic.com`, with TLS verified. `HTTPS_PROXY` and `NO_PROXY` are honoured.
- Logs and `guard-state.json` hold only hashes, never tokens. `guard-state.json` is written with mode 0600.
- `ccswap guard` sends no telemetry.
- It refuses to start if `ANTHROPIC_BASE_URL` already points somewhere else: in the environment, in `~/.claude/settings.json` or `settings.local.json`, in the current folder's `.claude/` settings, or in Claude Code's managed settings. Pointing Claude Code at the guard would silently skip that gateway. Project settings in other folders aren't checked, so look there yourself if you use a per-project gateway.

## Settings

```bash
ccswap config set guard.port 8318              # loopback port (1024 to 65535)
ccswap config set guard.blockExtraUsage false  # pass everything through: no blocks, no account check
ccswap config set guard.blockThreshold 95      # trip earlier (50 to 100) while overage is allowed
```

Restart the guard after changing them.
