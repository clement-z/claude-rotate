# Service operations — Debian 12

Manage the installed service over SSH. Accounts, device keys and the active
upstream account are administered with `claude-rotate-admin`, installed by
`install.sh`; the web dashboard can only switch the active account, set device pins until restart and
record usage resets, each behind the panel PIN code (`claude-rotate-admin set-panel-pin`). For installation, upgrades and
removal, see [the deployment guide](deploy/README.md).

## Install, upgrade, remove

Run from a checkout of this repository, as root. The commands are repeatable.

```sh
sudo ./install.sh                      # install or upgrade; leaves the service stopped until configured
sudo claude-rotate-admin add-token acct-1      # paste the output of: claude setup-token
sudo claude-rotate-admin add-user alice-laptop # prints the two export lines for that device
sudo claude-rotate-admin status
```

`install.sh` builds a root-owned release under `/opt/claude-rotate/releases/`,
installs the unit and `/usr/local/sbin/claude-rotate-admin`, and keeps an
existing `/etc/claude-rotate` as it is. A fresh install has no accounts or
devices, so the unit stays disabled and stopped and the script prints
`installed: setup needed`. The first `add-user` after the first `add-token`
enables and starts the service. Running `install.sh` again from a newer
checkout builds a new release, switches `current` and restarts the service.

```sh
sudo ./uninstall.sh                  # removes service, code and admin command; keeps config, tokens, state, logs, identity
sudo ./uninstall.sh --purge          # also deletes /etc/claude-rotate, /var/lib/claude-rotate, /var/log/claude-rotate and the service user
sudo ./uninstall-legacy.sh           # same as uninstall.sh, plus the manual releases 89ec74a and 89ec74a-recovery.*
```

Both uninstall scripts stop the service first and refuse to run when the unit,
the admin wrapper or the `current` link is not the one this project installs.
Home checkouts, staging directories, Tailscale Serve routes and other services
are never touched. See [Removal](deploy/README.md#removal) for details.

## Everyday commands

Run these on the VPS. Each table row is a separate action, not a script to paste
in full.

| Action | Command |
| --- | --- |
| Status | `sudo systemctl status claude-rotate --no-pager` |
| Follow logs (Ctrl-C exits the viewer) | `sudo journalctl -u claude-rotate -f` |
| Last 100 log lines | `sudo journalctl -u claude-rotate -n 100 --no-pager` |
| Restart | `sudo systemctl restart claude-rotate` |
| Stop | `sudo systemctl stop claude-rotate` |
| Start | `sudo systemctl start claude-rotate` |
| Stop and disable startup at boot | `sudo systemctl disable --now claude-rotate` |
| Enable startup at boot and start | `sudo systemctl enable --now claude-rotate` |

The unit retries failures after 10 seconds and has a 45-second event-loop
watchdog. An explicit stop stays stopped until started again, or until reboot
if the service is enabled. Stops/restarts allow a bounded drain but can interrupt
requests. Invalid configuration can cause repeated startup failures; check logs.
`claude-rotate-admin` stops and disables the service when the configuration has
no enabled account token or no device key, so an unconfigured install does not
restart in a loop.

## Health and limits

```sh
sudo systemctl show claude-rotate \
  -p ActiveState -p NRestarts -p MemoryCurrent -p MemoryMax
df -h /var/lib/claude-rotate /var/log/claude-rotate
```

Shipped defaults: memory pressure threshold 512 MiB, memory ceiling 768 MiB,
swap allowance 128 MiB, 48 active proxy requests, 4 MiB request bodies and
8 MiB buffered responses. SSE responses remain streamed. Overload returns 503;
oversized bodies return 413 and oversized buffered responses return 502.

The audit log rotates at 8 MiB with four backups. The statistics cache retains
at most 10,000 records and 8 MiB of encoded record data; Python object overhead
is additional. Dashboard totals can represent partial history. Journal retention
is separate. Monitor disk space, increasing restart counts and `storage_errors`
in the authenticated `/rotate/status` response. An active process does not prove
upstream token validity; also test a small Claude request through the proxy.

## Installed files

| Purpose | Path |
| --- | --- |
| Accounts, device keys and rotation policy | `/etc/claude-rotate/config.json` |
| Account tokens | `/etc/claude-rotate/tokens/` |
| Saved rotation state | `/var/lib/claude-rotate/state.json` |
| Sign in with ChatGPT credentials, rewritten at each refresh | `/var/lib/claude-rotate/credentials/<provider>.json` |
| Request audit and rotated backups | `/var/log/claude-rotate/audit.jsonl*` |
| Active release symlink | `/opt/claude-rotate/current` |
| Versioned code and virtual environments | `/opt/claude-rotate/releases/` |
| Installed systemd unit | `/etc/systemd/system/claude-rotate.service` |
| Admin command | `/usr/local/sbin/claude-rotate-admin` |
| Lock shared by install, uninstall and admin | `/run/claude-rotate.lock` |

Config and token files are `0640 root:claude-rotate`; their directories are
`0750 root:claude-rotate`. State/log directories are private to the service.
Keep a protected backup of `/etc/claude-rotate`; it contains bearer credentials.
Restored API-key files (`tokens/api-key.KEY.token`) must keep the service user
as owner and mode `0600`, or the gateway skips them.
A routine copy of `/var/lib/claude-rotate/credentials/` is no backup: the
ChatGPT and Codex refresh tokens rotate at every refresh, so a restored copy
holds a spent token. After a restore, sign in again and run
`install-credential`. A copy taken with the service stopped, for a planned host
move, stays valid until the new host first refreshes it; never start the old
host's service again after that.
For a consistent backup of mutable state/logs, stop the service before copying.

## Accounts and devices

`claude-rotate-admin` works from any directory and needs root. It validates the
configuration, writes files atomically with the modes above, holds a lock so
concurrent commands cannot lose each other's changes, and then restarts the
service so the change is live. It prints `is live` only after systemd reports
the service active; otherwise it says `NOT live` and exits 2.

| Action | Command |
| --- | --- |
| Show service, accounts, devices, active account | `sudo claude-rotate-admin status` (`--json` for scripts) |
| Add an account, or replace an existing account's token | `sudo claude-rotate-admin add-token NAME` |
| Add a device and print its two `export` lines | `sudo claude-rotate-admin add-user NAME` |
| Add a device that may reach other providers | `sudo claude-rotate-admin add-user NAME --providers anthropic,openai` |
| Let an existing device reach more providers, or fewer, keeping its key | `sudo claude-rotate-admin grant NAME openai`, `revoke NAME openai` |
| Install a ChatGPT credential made by `siwc_login.py` | `sudo claude-rotate-admin install-credential PROVIDER --file FILE` |
| Install the Codex login for a provider's image generation | `sudo claude-rotate-admin install-credential PROVIDER --images --file auth.json` |
| Revoke a device | `sudo claude-rotate-admin remove-user NAME` |
| Remove an account and delete its token file | `sudo claude-rotate-admin remove-token NAME` |
| Set the URL printed for new devices | `sudo claude-rotate-admin set-url https://HOST` |
| Switch to the next eligible account, or to ACCOUNT | `sudo claude-rotate-admin rotate [ACCOUNT]` |
| Validate config.json after a manual edit and restart | `sudo claude-rotate-admin activate` |

`add-account`, `add-device`, `remove-account` and `remove-device` are aliases.
Names are 1-64 ASCII letters, digits, `_` or `-`, starting with a letter or
digit. `add-token` asks for the token with a hidden prompt; in a script, pipe it
on stdin or pass `--token-file PATH`. Tokens never appear on the command line or
in the output. Adding a device whose name exists is refused; use `remove-user`
then `add-user` to issue a new key. `--no-restart` stores a change without
touching the service.

Manual edits remain possible with `sudoedit /etc/claude-rotate/config.json`
followed by `sudo claude-rotate-admin activate`, which checks the JSON and the
readiness rules before restarting. Supported manual settings include
`"disabled": true` and `"priority"` on an account and the rotation policy keys.
Config and token changes always require a restart; there is no hot reload.

## Switching the upstream account

`rotate` makes another account active. Without an argument it picks the next
account in configuration order that exists, is not disabled, has a non-empty
token file and is under both utilization thresholds according to the saved
state; with an argument it checks the same rules for that account and refuses
otherwise. Nothing is written when a request is refused.

The command stops the service, re-reads the state the service saved while
draining, re-checks the target, writes the new active account with a `manual`
switch event, and starts the service again. In-flight requests get the normal
drain period. If the service is not running, the file is updated and the switch
applies at the next start.

The manual choice is protected by the normal switch cooldown
(`switch_cooldown_s`, 300 s by default). After that the configured policy
applies again: `consume-first`, `priority` and the thresholds can move traffic
to another account, and a quota exhaustion or a disabled account moves it
immediately. To prefer one account durably, give it a lower `priority` in the
configuration.

The dashboard's **Select** and **Rotate** buttons switch without a restart, to
an enabled account under both thresholds, after a confirmation. A dashboard pick
is held: `consume-first` and `priority` leave it alone until it reaches a
threshold, runs out of quota or is disabled, or until **Resume auto**. `status` shows the active account from the saved state and,
while the service runs, from the live `/rotate/status` response together with
`storage_errors`, per-account last-seen times and upstream status. A present
token file says nothing about whether the token is still valid; only real
upstream traffic does.

## Other providers

Providers are set in `config.json` under `providers` (see the README's "Other
providers"); edit it with `sudoedit` and run `activate`. A static bearer token goes
in `/etc/claude-rotate/tokens/` like an account token; `activate` restores its
mode. A device reaches a provider only if its entry lists it: `add-user NAME
--providers openai` mints such a key and prints it with the base URL to use. To
give an existing device OpenAI without handing out a new key, run `grant NAME
openai`; `revoke NAME openai` takes it away. For several devices, pass
`--no-restart` to each and restart once. An object entry written by hand needs
both `key` and a nonempty `providers` list; run `check` before `activate`, since
`activate` stops and disables the service when the configuration is not ready.

For an `openai-siwc` provider, sign in on a machine with a browser with
`python3 siwc_login.py login`, copy the file to the server, then:

```text
sudo claude-rotate-admin install-credential openai --file openai.credential.json
rm openai.credential.json
```

The command checks the file, brings the service to a stopped state, writes
`/var/lib/claude-rotate/credentials/openai.json` as the service user with mode 0600
(keeping the previous one as `.prev`), and starts the service again, also when the
installation failed. It reports the installation and the restart separately. If
the new file is in place but the directory could not be synced, it says so: the
service runs on the new credential, and a power loss before the disk catches up
could bring back the previous file, so check the disk and install the same file
again. Delete every other copy of the file: a second holder that refreshes it
kills it for both.

`status` (and `status --json`) lists each provider with its state (`ok`,
`unavailable` or `down`), whether its credential is on disk, the access token's
remaining minutes and the client and host ids. A provider that is down or
unavailable answers 503 with the reason. "NOT ON DISK" (`unsaved` in JSON) means
the credential in memory could not be written: the access token in hand keeps
serving, no further refresh is made until the save, retried every minute, works,
and a restart before then needs a new sign-in. Fix the disk first and do not
restart the service until the flag is gone.
A refused refresh needs a new sign-in: run `siwc_login.py login --client-id ID
--host-id ID` with the ids from `status` to reuse the registration, then
`install-credential` again. A failing refresh that was not refused (OpenAI
unreachable, a 5xx) is retried every minute and shown as a panel alert; requests
keep working while the access token in hand lasts.

### Image generation

With `"images": true` in the provider entry (see the README's "Image generation"),
Codex's image requests go to the ChatGPT backend with a separate Codex login:

```sh
# laptop: a login used for nothing else
d=$(mktemp -d); CODEX_HOME=$d codex login
scp $d/auth.json vpn1:; rm -r $d
# server
sudo claude-rotate-admin install-credential openai --images --file auth.json; rm auth.json
```

The login's access token lasts 10 days; the proxy refreshes it 10 minutes before
expiry, writing the new tokens first, as for the provider's own credential. `status`
prints an `images:` line under the provider (state, minutes left, the backend's
last answer, a failing usage query) and one `quota` line per limit and window: image
quota (`imagegen_premium`) from the image answers, model quota (`codex`, 5 hours and
weekly) read every 5 minutes from the ChatGPT backend with the same login. A refused refresh takes
image generation down with a reason naming `codex login`; the provider's other
requests go on. Make a new login and install it the same way. Image requests get
503 while the login is missing or down, 429 when 2 run and 8 wait.

To turn image generation off, remove `"images": true` and run `activate`; image
requests then get OpenAI's 401 again until the teams remove the header. To end the
login itself, delete `credentials/<provider>.codex.json` and its `.prev`, then revoke
the session in ChatGPT's settings.

### Moving a credential from an earlier build

Builds of the `multi-provider` branch before this one kept the credential at
`<state dir>/<provider>-credential.json` (or at a `credential_file` set in the
provider entry) and wrote `openai-credential.json` from `siwc_login.py`. The
proxy now reads only `<state dir>/credentials/<provider>.json` and refuses to
start while a provider entry still has `credential_file`. To move: remove
`credential_file` from the entry, stop the service, and install the file the
server last wrote, not the one from the sign-in machine (the server's refreshes
have spent that one):

```sh
sudo systemctl stop claude-rotate
sudo cp /var/lib/claude-rotate/openai-credential.json /tmp/openai.json
sudo claude-rotate-admin install-credential openai --file /tmp/openai.json
sudo rm /tmp/openai.json /var/lib/claude-rotate/openai-credential.json*
```

## Tailscale and dashboard

```sh
sudo tailscale serve status
```

Use its reported HTTPS URL as clients' `ANTHROPIC_BASE_URL`. Their
`CLAUDE_CODE_OAUTH_TOKEN` is a **device key**. Keep the application bound to
`127.0.0.1:8484`; Tailscale Serve handles tailnet access. Serve is configured
separately from this service. See [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve).

Open the dashboard on a tailnet-connected client:

```text
https://YOUR-TAILSCALE-HOST/rotate/panel?key=YOUR-DEVICE-KEY
```

Treat that URL as a password because it includes the key. Every device key can
view the dashboard; there is no separate administrator role. JSON endpoints
`/rotate/status` and `/rotate/stats` also accept `Authorization: Bearer KEY`,
which avoids putting the key in a URL.

To open the dashboard without a key from any tailnet user's device, set
`"panel_tailnet": true` in the config and restart the service; then
`https://YOUR-TAILSCALE-HOST/rotate/panel` works on its own. It relies on the
`Tailscale-User-Login` header that Serve adds, so tagged devices and Funnel
traffic still need a key, and the service refuses to start with it unless
`bind` is loopback. The API itself always requires a device key.

## Updates and rollback

Run `sudo ./install.sh` from the reviewed newer checkout. It builds a new
release and virtual environment at a new final directory from
`requirements.lock`, switches `current` atomically and restarts the service.
Previous releases are kept for rollback; nothing is installed into the active
release. Check real client traffic after switching. Dependency upgrades,
especially uvicorn, require the runner tests and service acceptance checks.

To roll back, follow the [manual rollback procedure](deploy/README.md#immutable-upgrades-and-rollback)
with a previous release directory. A release from before provider support does not
start on a config with object-form device entries (`{"key", "providers"}`): keep a
copy of `config.json` from before the first such entry and restore it when rolling
back to one. Its `credentials/` directory in the state directory can stay. A release
from before image generation refuses `"images"` in a provider entry: remove the key
first, and have the teams remove the `x-openai-actor-authorization` header, which an
older release would forward to OpenAI.
The [Debian systemctl reference](https://manpages.debian.org/bookworm/systemd/systemctl.1.en.html)
documents service-control commands.
