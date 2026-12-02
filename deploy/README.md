# Debian 12 service

This unit targets a small VPS (1–2 GB RAM) with systemd and cgroup v2. It uses one
asyncio/h11 uvicorn worker. Keep the proxy on `127.0.0.1:8484`; publish it to
trusted devices through Tailscale Serve. No public listener or IP allowlist is
needed. DNS, certificate verification, and outbound HTTPS remain available.

## Installer

`install.sh` performs the installation below from a reviewed checkout, as root,
and is safe to rerun:

```sh
sudo ./install.sh
sudo claude-rotate-admin add-token acct-1       # paste the output of: claude setup-token
sudo claude-rotate-admin add-user alice-laptop  # prints the device's two export lines
sudo claude-rotate-admin status
```

What it does, in order: installs missing Debian prerequisites (`python3`,
`python3-venv`, `openssl`, `adduser`, `ca-certificates`; `--no-apt` fails
instead), reuses or creates the `claude-rotate` system user, builds a root-owned
release at `/opt/claude-rotate/releases/<id>` (`<id>` is derived from the source
files, so identical source reuses its complete release and an interrupted build
is rebuilt), creates `/etc/claude-rotate/config.json` with no accounts or devices
or adopts an existing one (ownership and modes normalized, JSON validated).
Before an upgrade changes anything it records the running release and a copy of
its unit in `/opt/claude-rotate/rollback` and `rollback.service`, reloads the new
unit, and checks the configuration as the service user with the unit's
environment, including drop-ins. Once the check passes, it installs the admin
command, switches `current` atomically, verifies the unit, and activates the
release. A configuration that still needs setup (no usable account yet) gets
the same check without the account requirement. If the service is running, the
installer leaves that release in place; otherwise it switches, leaves the unit
disabled and stopped, and prints `installed: setup needed`, as on a first install.

The release marker `.claude-rotate-release` identifies directories the installer
built; `.claude-rotate-building` marks a build in progress. The active release is
never modified or deleted. Install, uninstall and the admin command share the
lock `/run/claude-rotate.lock`. The installer refuses to proceed when
`claude-rotate.service`, the admin wrapper or `current` exist but were not
created by this project, or when any managed path is a symbolic link.

`claude-rotate-admin` is a standard-library Python program shipped inside every
release (`deploy/claude_rotate_admin.py`) and run through the wrapper with the
release's own interpreter. Its commands are documented in
[OPERATIONS.md](../OPERATIONS.md#accounts-and-devices). Exit codes: 0 done,
1 refused with nothing changed, 2 stored but the service failed to (re)start,
3 stored but the configuration is still incomplete (service left disabled).

## Removal

```sh
sudo ./uninstall.sh                     # keep /etc/claude-rotate, state, logs and the service identity
sudo ./uninstall.sh --purge [--yes]     # also delete them and the claude-rotate user/group
sudo ./uninstall-legacy.sh [--purge]    # also remove the manual releases 89ec74a and 89ec74a-recovery.*
```

Before changing anything, the script takes the shared lock and checks every
target: the unit must contain this project's `ExecStart` line, the wrapper its
marker line, `current` must be a symlink to a direct child of `releases/`, and no
managed directory or ancestor may be a symlink. Any failure aborts with nothing
removed. It then runs `systemctl disable --now` and deletes files only after
`systemctl is-active` reports `inactive` or `failed`. Removed: the unit, the
wrapper, the `current`/`current.next` links and release directories carrying an
installer marker. Kept and reported: unknown directories under `releases/`,
drop-ins, and by default `/etc/claude-rotate`, `/var/lib/claude-rotate`,
`/var/log/claude-rotate` and the identity, so a later `install.sh` adopts them.
The state directory includes `provider_quotas.json` and
`provider_quota_history.json` for OpenAI meters and charts. Both files are
mode `0600` under the service. Uninstall keeps them by default and
`--purge` removes them with the rest of the state directory.

`--legacy` additionally removes release directories named exactly `89ec74a`,
`89ec74a7c7e22501df50f417a3d23da8d27ae428` or either with a
`-recovery.<suffix>` part, and only when their contents are the expected runtime
files (an interrupted virtualenv counts). Hash-looking names or a stray
`rotator.py` are not enough. `--purge` asks for confirmation unless `--yes` is
given, refuses symlinked data roots, and deletes the identity only when it is a
system account with home `/nonexistent`, a nologin shell, primary group
`claude-rotate` and no running process. Home checkouts, staging directories such
as `~/claude-rotate-install.*`, Tailscale Serve routes and other services are
never touched. Repeated runs exit 0.

## Layout and permissions

`install.sh` is the only supported provisioning path; there is no separate manual
recipe, because the admin command it installs is part of the layout. What it
produces, and what any hand-built release must match:

| Path | Owner / mode | Notes |
| --- | --- | --- |
| `/opt/claude-rotate/releases/<id>/` | root, dirs `0755`, files `0644` | `rotator.py`, `providers.py`, `api_key_config.py`, `oai_compat.py`, `pricing.py`, `quota_rate.py`, `statefile.py`, `requirements*.txt/.lock`, `config.example.json`, `deploy/systemd_runner.py`, `deploy/claude_rotate_admin.py`, `.venv/`, `installed-requirements.txt`, `.claude-rotate-release` |
| `/opt/claude-rotate/current` | root symlink | switched atomically to a complete release only |
| `/usr/local/sbin/claude-rotate-admin` | root `0755` | wrapper; runs the admin module from `current` with the release interpreter |
| `/etc/systemd/system/claude-rotate.service` | root `0644` | copy of `deploy/claude-rotate.service` |
| `/etc/claude-rotate/`, `tokens/` | `root:claude-rotate 0750` | `config.json` and `tokens/*.token` are `0640 root:claude-rotate` |
| `/var/lib/claude-rotate`, `/var/log/claude-rotate` | `claude-rotate 0700` | created by systemd (`StateDirectory`/`LogsDirectory`); files `0600`, including Sign in with ChatGPT credentials in `credentials/`, written as the service user by `claude-rotate-admin install-credential` |
| `claude-rotate` user/group | system account, home `/nonexistent`, no login | created once; an existing account is reused |

Never copy a running developer checkout, its writable virtualenv, or its secrets
into `/opt` wholesale. The service account must have read/execute access, and no
write access, to the entire code/venv tree; it reads config and tokens through
the group and writes only its state and log directories.

`requirements.lock` pins the complete tested Debian 12 / Python 3.11 package
versions. It is a version snapshot, not an artifact-hash or supply-chain attestation.
The general `requirements.txt` retains minimum versions for development. Update
the deployment snapshot deliberately in a fresh environment, scan dependencies,
and rerun the tests before promotion. The installer builds each venv at its final
release path; moving a venv later can break executable shebangs.

Credentials are created in place with `claude-rotate-admin`, which writes
`/etc/claude-rotate/config.json` and `tokens/NAME.token` with the ownership and
modes above and restarts the service. Do not run `setup.sh` inside
`/etc/claude-rotate`: its `0600`/`0700` modes make the files unreadable to the
service account. Relative token paths such as `tokens/acct-1.token` resolve
against `/etc/claude-rotate`, the directory of the selected config, not the code
directory. Keep a protected backup of `/etc/claude-rotate` (config and account
tokens). Do not rely on a copy of `/var/lib/claude-rotate/credentials/`: the
gateway rotates the ChatGPT and Codex refresh tokens at every refresh, so a
restored copy holds a spent token. After a restore, sign in again and install the
new credential with `claude-rotate-admin install-credential`. A copy taken with
the service stopped, for a planned host move, stays valid until the new host first
refreshes it. Restored API-key files must again be owned by the service user with
mode `0600`. Keep secrets and state outside the release tree and source control.
Renew an expired or revoked token with `claude-rotate-admin add-token NAME` for
the existing account. It replaces the token file and restarts the service.

## Runtime and operations

`sudo claude-rotate-admin status` shows the active account for each Claude
family, quota readings by claim, and each device's effective pin and source.
It uses live status when the service is reachable. Offline status uses the
persisted routes and readings and the pins in config. The legacy JSON field
`active_account` represents the default route. The Fable route tracks
**Fable 7d** alongside **7d**, which it shares with default traffic.

After the first Fable-only 429, run `sudo claude-rotate-admin ratelimits`
to compare that attempt with the latest Claude headers by account and model.
The gateway keeps 16 models per account, including idle probes. It atomically
saves the table to `ratelimit_headers.json` (mode 0600) next to `state.json`
during minute maintenance and on clean shutdown. The command uses the
authenticated `GET /rotate/ratelimits` on supported running releases or reads
the snapshot when offline. Offline headers are normally up to a minute old.
Slow maintenance or a write failure can delay a save. The command reports the
source and can still show audit entries when the running release has no table.
Use `--json` for structured
output and `--last N` for up to 100 attempts (default 5, or 0 for the table
alone). The command scans up to 32 MiB across the current `audit.jsonl` and
numbered rotations through `.32`, then orders attempts by header receipt.
It reports any audit lines it skipped for exceeding 1 MiB.

`sudo claude-rotate-admin quota-rate` estimates API-equivalent cost and
tokens per quota percentage point using local history and retained audit
logs. The summary reports remaining quota and time left based on the last
24 h of quota readings. It can run with the service stopped. See
[quota-rate estimation](../README.md#estimating-usage-per-quota-point).

To show subscription value and period costs for an OpenAI provider, edit
`config.json` and merge these entries into `plans` and `providers`. Use
your actual monthly price in place of the example.

```json
"plans": {"chatgpt-prolite": {"price": 50}},
"providers": {
  "openai": {"kind": "openai-siwc",
             "billing": [{"from": "2026-11-01", "plan": "chatgpt-prolite"}]}
}
```

Web upgrades on chatgpt.com normally start a new cycle and credit unused
time. Set `"renews": true` when the invoice starts a new cycle so the panel
prorates the shortened period. Leave it off when the invoice keeps the
existing renewal date. Record a downgrade on the renewal date it takes effect.

`claude-rotate-admin status` shows the configured provider plan. The panel
also shows the plan reported by ChatGPT when available. OpenAI billing
periods sum Responses and Chat Completions usage. Assigning Sign in with
ChatGPT inference to the Codex limit is unconfirmed. Image requests carry
no tokens, so image value is unavailable.

Claude audit lines store `util` as numeric utilization by claim ID.
`ratelimit` captures Fable answers and claim-set changes per account and
family. `rate_limits` retains upstream 429 attempts and their verdicts,
including attempts the proxy retried.

```sh
sudo claude-rotate-admin pin-device laptop acct-1 --mode fallback
sudo claude-rotate-admin unpin-device laptop
sudo claude-rotate-admin rotate acct-2
```

### Usage resets and the panel PIN code

```sh
sudo claude-rotate-admin set-panel-pin                 # asks twice; at least 6 digits; restarts
sudo claude-rotate-admin add-reset acct-1 weekly "2026-12-10 23:00" --note "from claude.ai"
sudo claude-rotate-admin resets                        # list them; --json for structured output
sudo claude-rotate-admin reset-applied a1b2c3d4e5f6    # after applying it in Claude or Codex settings
sudo claude-rotate-admin remove-reset a1b2c3d4e5f6
```

`set-panel-pin` stores a salted PBKDF2-SHA256 hash of the panel PIN code as
`panel_pin_hash` and restarts the service (`--no-restart` stores it only). Every
panel write needs it, including the account switch and device pin buttons.

`add-reset` takes `TYPE` `5h`, `weekly` or `fable` (Claude accounts only) and
`EXPIRES` as ISO 8601 with an offset (`2026-12-10T23:00+01:00`) or as
`YYYY-MM-DD HH:MM` in the server's local zone; it prints the parsed time in UTC
and local time. `reset-applied` and `remove-reset` ask to confirm with y/N.
The three writes go to the running gateway over loopback, like live status, and
ask for the panel PIN code. `resets` reads live status and falls back to
`/var/lib/claude-rotate/usage_resets.json` when the gateway does not answer.
`status` lists pending resets with the time left. See
[Usage resets](../README.md#usage-resets) for reminders and what marking one
applied does.

A strict pin uses its account even after a quota block and relays its first
429. A fallback pin goes through automatic routing if its account is
unavailable or blocked for the request's family. Pins require the Claude grant.
Clear or reassign a config pin before removing its account. Pin changes use
the normal config activation flow. The panel's **Edit** control applies
immediately and lasts until restart. **Use config** removes the override.
**Auto until restart** also overrides a configured pin.

`rotate` restarts the service when the target can change at least one
eligible automatic route. Panel **Select** sets a soft preference without
restarting. Device pins take precedence over both. If all enabled accounts
are blocked for a family, the proxy waits for the earliest relief or the hold
deadline if holds are enabled. When the pool is still blocked at dispatch,
each request tries one enabled account, cycling per family from the account
due to recover first.

systemd creates `/var/lib/claude-rotate` and `/var/log/claude-rotate` owned by the
service account with mode `0700`. The process umask is `0077`. Code, config,
tokens, and home directories are not writable by the service. Writable private
`/tmp` is available. Do not replace `ProtectSystem=strict` with a broad writable
root to work around an installation mistake.

| Setting | Unit default |
| --- | --- |
| Config | `CLAUDE_ROTATE_CONFIG=/etc/claude-rotate/config.json` |
| State | `CLAUDE_ROTATE_STATE=/var/lib/claude-rotate/state.json` |
| Audit | `CLAUDE_ROTATE_AUDIT=/var/log/claude-rotate/audit.jsonl` |
| Request body | `CLAUDE_ROTATE_MAX_REQUEST_BYTES=4194304` (4 MiB) |
| Non-streaming upstream response | `CLAUDE_ROTATE_MAX_RESPONSE_BYTES=8388608` (8 MiB) |
| Active proxy requests | `CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS=48` |
| Audit cache | `CLAUDE_ROTATE_AUDIT_CACHE_RECORDS=10000`, `CLAUDE_ROTATE_AUDIT_CACHE_BYTES=8388608` |
| Audit rotation | `CLAUDE_ROTATE_AUDIT_MAX_BYTES=8388608`, `CLAUDE_ROTATE_AUDIT_BACKUPS=4` |
| Memory | `MemoryHigh=512M`, `MemoryMax=768M`, `MemorySwapMax=128M` |
| Process/thread and FD limits | `TasksMax=64`, `LimitNOFILE=4096` |

These are sized for a VPS with 2 GiB RAM and roughly 1.4 GiB available, leaving
room for Tailscale and other services. Each request in flight keeps its request
body (up to the 4 MiB limit) until its stream ends, so 48 requests can hold up to
192 MiB of bodies on top of the process; typical Claude Code bodies are much
smaller. Under a provider with `"images": true` a body may reach
`max_image_request_bytes` (32 MiB, set in `config.json`), and the bodies above
4 MiB held at once are capped by `max_image_bytes_in_flight` (256 MiB). One
model variant rewrite runs at a time. It typically adds two to three times its
body, about five times when the text has a character above U+FFFF, and up to
about 20 times for a body of empty arrays. At the 32 MiB image limit that last
case is about 700 MB, over `MemoryMax`, and systemd would kill and restart the
service. Bodies that large reach only providers with `"images": true`; at the
4 MiB limit elsewhere a rewrite stays under about 80 MiB. Codex web search uses the ordinary
request limit. With `"images": true`, it buffers Codex login replies up to
4 MiB or the configured response limit, whichever is lower. Existing swap
is sufficient as an emergency buffer, but heavy swapping makes streaming and the
watchdog less reliable. Check RSS and restart counts under your actual workload
before raising limits. The CPU limit is often the tighter constraint on a one-vCPU host.

On an OpenAI provider without `"images": true`, the 4 MiB unit limit can reject
requests under the `-828k` variant's token ceiling. At 828,400 usable tokens it
allows about 5.06 bytes per token before JSON overhead. A request averaging six
bytes per token already needs 4,970,400 bytes (about 4.74 MiB) before tool schemas,
JSON escaping, or attachments. Size a systemd `CLAUDE_ROTATE_MAX_REQUEST_BYTES`
override to the largest serialized body your workload sends. For example,
8 MiB is `8388608` bytes. The token window alone does not bound the wire size.

The 48-request admission limit covers the whole proxy request lifetime,
including body receive, holding, and SSE streaming; admin routes are excluded.
Every running agent holds about one request at a time. The runner's independent
uvicorn `limit_concurrency=96` guard also counts open connections, idle keep-alive
ones included, and can reject admin traffic when saturated; it leaves room for a
drop-in that raises the admission limit to 64. These are overload
rejections, not a durable queue. There is no CPU quota. The memory ceiling may
terminate an oversized workload; it cannot guarantee the VPS's total memory
budget alongside other services. Swap allowance only has effect when host swap
is configured. Audit files have bounded rotation and the cache is bounded;
monitor filesystem capacity and journal retention separately. The audit-file limit
must be at least 4096 bytes; invalid configuration fails at startup. A record that
still cannot fit after metadata truncation is skipped with an `audit_write` counter
and journal warning, rather than failing the request. Analytics retain
only bounded recent history from the current file. The panel and stats API warn
when totals are partial; use retained archives for offline accounting.

Non-streaming upstream responses are capped at 8 MiB and return HTTP 502 if
oversized. Streaming responses remain streamed; this cap does not buffer or
limit their total response size.

Readiness is reported only after uvicorn startup has created its listening
socket. A watchdog notification is sent from uvicorn's own event loop every
third of systemd's watchdog interval, honoring `WATCHDOG_PID` when present.
A stalled loop stops notifications and systemd's 45-second watchdog triggers
recovery. The runner supports filesystem and abstract `NOTIFY_SOCKET` paths
without an sd_notify package. This is local loop/listener liveness, not proof of
upstream availability, credential validity, or uninterrupted SSE delivery.

Core dumps are disabled and watchdog recovery uses SIGKILL to avoid writing
in-memory credentials to a crash dump. Namespace creation and privilege gain
are denied. OOM recovery terminates the service's remaining processes together.

`Restart=always` with a 10-second delay and disabled start-rate limiting retries
crashes, watchdog failures, OOM exits, and startup errors. An explicit operator
`systemctl stop` stays stopped. Bad config can therefore cause repeated startup
failures. `claude-rotate-admin status` shows the last recorded startup error
and its time until a later start reports readiness. A stop before readiness is
not recorded as an error. See the journal for details. Graceful stop
reports `STOPPING`, allows uvicorn 30 seconds to drain, then systemd force-kills
any remaining processes by 40 seconds. Streams/held requests can be cut off.
No zero-downtime or exactly-once guarantee is provided.

An invalid `state.json` is moved to `state.json.corrupt-<timestamp>` in the
state directory. The gateway logs the move and starts with default routing
state. If the move fails, it keeps running on default state without saving, so
the damaged file stays the only copy until you move it. A `state.json` whose
`version` is newer than the release supports (left by a newer release after a
rollback) is moved to `state.json.newer-<timestamp>` and kept; the gateway logs
it, records a storage error and starts with default rotation state. Move that
file back to `state.json` before starting the newer release again. State writes sync the file and parent directory. Graceful shutdown
flushes the usage rollup and OpenAI quota data.

```sh
journalctl -u claude-rotate.service -n 100 --no-pager
journalctl -u claude-rotate.service -f
systemctl show claude-rotate.service -p ActiveState -p SubState -p NRestarts -p MemoryCurrent
```

Access logging is disabled because admin URLs may carry device credentials.
Runtime warnings/errors go to the journal. Usage/audit records go to the private
JSONL path above, with rotated backups alongside it. Treat both journal and
audit output as sensitive. Readiness and a clean journal do not replace a real
authenticated status check and a low-volume streamed request after installation
or upgrade. Avoid putting device keys in shell history or shared URL logs.

If state or audit writes fail, the application retains in-memory state and
continues serving. Storage-error counters appear in `/rotate/status`, with
rate-limited diagnostics on stderr (the journal under this unit). Audit is best
effort during storage failure; events can be lost, and in-memory state can be
lost on restart. Monitor those counters, journal messages, disk space, and
permissions; process readiness does not establish durable storage health.

### Webhook alerts

Set `alerts.webhook` in `/etc/claude-rotate/config.json` and restart the
service. For ntfy, use the topic URL and `"format": "ntfy"`.

```json
{
  "alerts": {
    "missing_quota_headers_after": 5,
    "webhook": {
      "url": "https://hooks.example.com/claude-rotate",
      "format": "json",
      "events": ["auth_failed", "provider_down", "storage_error"]
    }
  }
}
```

Omit `events` for all [supported events](../README.md#webhook-alerts).
Delivery runs separately from minute maintenance so a stopped loop can still
be reported. Delivery failures appear in the journal. The last 32 failing
operations are saved in mode 0600 to `storage_errors.json` in the state
directory during maintenance and on a graceful stop; one that has not failed
for seven days is dropped. Alerts delivered as
active and not yet cleared are kept in `open_alerts.json` there, so a restart
sends `cleared` for a condition that ended meanwhile.

### Resource overrides

Use `systemctl edit claude-rotate.service` for local resource/limit overrides,
for example this drop-in on a larger host:

```ini
[Service]
MemoryHigh=768M
MemoryMax=1G
MemorySwapMax=128M
Environment=CLAUDE_ROTATE_MAX_REQUEST_BYTES=8388608
Environment=CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS=64
```

After saving, run `systemctl daemon-reload` and
`systemctl restart claude-rotate.service`. Keep memory, concurrency, and body
size in balance. Above 64 requests, the runner's 96-connection guard answers
first; raising it means changing `LIMIT_CONCURRENCY` in `deploy/systemd_runner.py`. For alternate state/log paths, provision ownership and
explicit sandbox write allowances in the drop-in; changing an environment path
alone does not grant write permission. Do not put tokens in unit environment
variables or drop-ins.

### API key sets

Create a set and add its first key. The command reads the key from a hidden
prompt, stdin, or `--token-file FILE`. Repeating it with the same set and key
name replaces the secret in place. A new key name is appended to the set.

```sh
sudo claude-rotate-admin add-api-key claude-paid claude-1 --provider anthropic
sudo claude-rotate-admin add-api-key claude-paid claude-2
sudo claude-rotate-admin pin-api-key-set laptop claude-paid

sudo claude-rotate-admin add-api-key gpt-paid gpt-1 --provider openai
sudo claude-rotate-admin grant laptop openai
sudo claude-rotate-admin pin-api-key-set laptop gpt-paid

sudo claude-rotate-admin add-api-key router-paid router-1 --provider openrouter --upstream https://openrouter.ai/api
sudo claude-rotate-admin grant laptop openrouter
sudo claude-rotate-admin pin-api-key-set laptop router-paid
```

The service owns each `/etc/claude-rotate/tokens/api-key.KEY.token` file with
mode `0600`. The service skips a key whose file is empty, has another mode or
owner, or is the same file as another key or credential (a hard or symbolic
link), and reports
its set as degraded, or down when no key is left; `activate` warns about it.
`add-api-key` refuses to write a key whose file is shared that way, and
`remove-api-key` removes such a key's name under `tokens/`.
The configuration stores only the ordered key names in `api_key_sets.SET.keys`
and the provider-to-set mapping in each device's `api_key_pins`. Key names are unique across sets. Sets for the same provider path
share an upstream. An Anthropic account pin and an Anthropic API key pin on the
same device are mutually exclusive. The `openai` API path can share the prefix
of an `openai` SIWC provider, and devices without an API pin keep using SIWC if
granted access. A custom API-key-only prefix requires a pin for requests.

```sh
sudo claude-rotate-admin unpin-api-key-set laptop openrouter
sudo claude-rotate-admin revoke laptop openrouter
sudo claude-rotate-admin remove-api-key router-paid router-1
```

The last key in a set can be removed once all its device pins have been removed.
Rerunning `remove-api-key` after an interrupted removal deletes the leftover key
file. A key name in no set and without a file is refused without a restart.
Revoke grants before removing the last set for an API-key-only provider. The
commands restart the service by default. With `--no-restart`, the old routing
and keys remain in memory until restart. Unpin a provider's API key set before
running `revoke` for that provider. The panel shows pins and costs grouped by
key and device.

## Tailnet access

Install/enroll Tailscale separately using its supported Debian instructions.
With the proxy bound to loopback, expose only through tailnet Serve:

```sh
tailscale serve --bg http://127.0.0.1:8484
tailscale serve status
```

See the [Tailscale Serve command reference](https://tailscale.com/docs/reference/tailscale-cli/serve)
for background serving and route management.

Use the HTTPS URL reported by Serve as clients' `ANTHROPIC_BASE_URL` and keep the
proxy's device authentication enabled. Run
`sudo claude-rotate-admin set-url https://<your-tailnet-host>` so the admin's
client instructions use that URL.
Review tailnet access policy and existing Serve routes before changing them.
Do not enable Funnel for this service. Serve must pass SSE without buffering;
verify a streamed request over the actual tailnet path. Starting Serve is a
separate operator action; it is not performed by this unit.

## Migration from a manual or home-directory service

### Manual installation in this layout

A manual installation that already uses this layout (`/opt/claude-rotate/releases/*`,
`current`, `/etc/claude-rotate`, the unit from this repository, including the
`89ec74a` and `89ec74a-recovery.*` releases) is migrated in this order:

```sh
sudo ./uninstall-legacy.sh      # stops the manual service; removes its unit, current link and releases; keeps /etc, state, logs, identity
sudo ./install.sh               # adopts /etc/claude-rotate and starts the service when accounts and devices exist
sudo claude-rotate-admin status
```

The uninstall step keeps `/etc/claude-rotate`, `/var/lib/claude-rotate`,
`/var/log/claude-rotate` and the service account, so the reinstall needs no
reconfiguration. Expect a short outage between the two commands.

Running `install.sh` directly also works: it adopts the configuration, builds a
new release, switches `current` and restarts into it. The old manual release
directories then stay under `/opt/claude-rotate/releases/` unused. Do **not**
run `uninstall-legacy.sh` or `uninstall.sh` after that to tidy them: both
scripts remove the whole installation (unit, admin command, `current` and the
new releases too), not only the old directories. To remove the old
directories after a direct install, confirm `readlink /opt/claude-rotate/current`
points elsewhere and delete them by hand.

### Home-directory service (outside the automated path)

A service that runs from a home checkout with its own `claude-rotate.service`
has a unit `install.sh` does not recognize, and the installer refuses to
overwrite it. The installer does not migrate this layout automatically; do the
following by hand, planning a short outage:

1. Inventory the old unit/drop-ins (`systemctl cat claude-rotate.service`). Do
   not run setup against live files.
2. Stop and disable the old service, then back up its config, tokens, state and
   audit logs privately. Copy a ChatGPT or Codex credential only now, with the
   service stopped: it stays valid until the new service first refreshes it,
   after which the old copy is spent. Move the old unit and drop-ins aside and
   reload systemd, for example:
   `systemctl disable --now claude-rotate.service`,
   `mv /etc/systemd/system/claude-rotate.service /root/claude-rotate.service.old`,
   `systemctl daemon-reload`. Keep the old checkout for rollback; do not leave an
   old launch mechanism running in parallel.
3. Copy the old `config.json` and token files into `/etc/claude-rotate` and
   `/etc/claude-rotate/tokens` as root, normalize relative token paths to
   `tokens/NAME.token`, confirm the loopback bind and remove placeholder
   devices. `install.sh` normalizes ownership and modes to
   `0640`/`0750 root:claude-rotate`; a previous operator-owned `0600` token is
   unreadable to the service account until then.
4. Run `sudo ./install.sh`. It adopts the copied configuration and starts the
   service when an enabled account token and a device key exist. Confirm
   `claude-rotate-admin status`, the journal, an authenticated status request and
   a streamed request through the intended client path. Update backup/monitoring
   paths and retire the old checkout only after verification.

## Immutable upgrades and rollback

`sudo ./install.sh` from a newer reviewed checkout is the upgrade: it builds the
new release and venv at a new final path, records resolved dependency versions
in `installed-requirements.txt`, switches `current` atomically and restarts the
service. If the upgrade fails or is interrupted after the configuration check,
the installer prints commands to restore the release and unit that ran before
it. The record survives failed attempts and reruns, so a later run that fails
again still points at the release that last worked; it is removed once an
activation succeeds, and by `uninstall.sh`. Review systemd
drop-ins before starting the restored release. Never `git pull` or `pip install`
into the active release. Update
config separately with the admin command; restart is required for
configuration/token changes.

Before upgrading to the release with Claude family routing and device pins,
copy `/var/lib/claude-rotate/state.json` and `/etc/claude-rotate/config.json`
while the service runs. State is replaced atomically, so the copy is consistent.
Then run `sudo ./install.sh`, which restarts into the new release and runs the
one-way state migration. A rollback loses changes made between the copy and
that restart. To roll back, stop the service, restore both copies, switch
`current` back, and start the older release, which rejects `account_pin` in
config. Panel device-pin overrides clear on every restart.

From the release with usage resets, every panel write needs the panel PIN code.
After upgrading, run `sudo claude-rotate-admin set-panel-pin`, or the panel's
switch and device-pin buttons stop working: they answer that a PIN code must be
set first. The admin commands that edit config are unaffected. Usage reset
reminders go out as the `reset_expiring` webhook event: if `alerts.webhook.events`
lists events explicitly, add `reset_expiring` to it, or no reminder is sent. The
panel and `add-reset` warn when reminders have nowhere to go.

For a manual promotion or a rollback to a kept release, as root, stop the
service, then replace the root-owned `current` symlink atomically on the same
filesystem:

```sh
systemctl stop claude-rotate.service
ln -s /opt/claude-rotate/releases/NEW_RELEASE /opt/claude-rotate/current.next
mv -Tf /opt/claude-rotate/current.next /opt/claude-rotate/current
# If the reviewed unit changed, install it and run systemctl daemon-reload here.
systemctl start claude-rotate.service
```

Choose an unused temporary symlink name if `current.next` already exists; inspect
it first. Keep the previous release and unit until verification passes. Roll
back by stopping, switching `current` to the previous release, restoring the
compatible unit/config if needed, daemon-reloading after unit changes, and
starting again. State/config format compatibility must be checked for each
release.

A release directory does not contain its unit. Until an upgrade made by
`install.sh` activates, `/opt/claude-rotate/rollback` names the release that ran
before it and `/opt/claude-rotate/rollback.service` holds that release's unit;
the installer prints the exact commands when an upgrade fails. Once an upgrade
activates, both are removed, so for a later rollback across a unit change keep
your own copy of `/etc/systemd/system/claude-rotate.service` from before the
upgrade, or take the unit from the matching source checkout
(`deploy/claude-rotate.service`).

Rolling back to a release from before provider support: such a release refuses
object-form device entries (`{"key": ..., "providers": [...]}`) and stays in
`activating` with "devices must map names to nonempty device keys". It ignores a
`providers` table next to string device keys, and the `credentials/` directory in
the state directory does not disturb it. So copy `/etc/claude-rotate/config.json`
before adding the first object-form device, and put that copy back, as root and
with the service stopped, when rolling back to such a release. These procedures interrupt connections; clients must tolerate reconnects.
