# Debian service

The supplied unit targets a small Debian 12 VPS (1-2 GB RAM, systemd, cgroup v2)
with one asyncio uvicorn worker on `127.0.0.1:8484`, published to the tailnet by
Tailscale Serve. It needs no public listener, only outbound HTTPS. Day-to-day
administration is in [OPERATIONS.md](../OPERATIONS.md).

## Installer

Run from a reviewed checkout, as root. It is safe to rerun.

```sh
sudo ./install.sh                                # install or upgrade
sudo claude-rotate-admin add-token acct-1        # paste the output of: claude setup-token
sudo claude-rotate-admin add-user alice-laptop   # first device: enables and starts the service
sudo claude-rotate-admin status
```

`install.sh` installs missing prerequisites (`python3`, `python3-venv`,
`openssl`, `adduser`, `ca-certificates`; `--no-apt` fails instead), creates or
reuses the `claude-rotate` system user, and builds a root-owned release under
`/opt/claude-rotate/releases/<id>` from `requirements.lock`. The id derives from
the source files, so identical source reuses its release. It creates
`/etc/claude-rotate/config.json` with no accounts or devices, or adopts an
existing one and normalizes its ownership and modes. Before an upgrade changes
anything it records the running release and its unit in
`/opt/claude-rotate/rollback` and `rollback.service`, then checks the
configuration as the service user with the new unit's environment and drop-ins.
Before that check it runs `claude-rotate-admin migrate-access`, which copies
devices, grants, pins and API key sets from `config.json` and `tokens/` into the
state directory and leaves both as they are, so the check sees the copied layout
and the running release still starts from `config.json` (see [Upgrade and
rollback](#upgrade-and-rollback)). Once the check passes it installs the admin
command, switches `current` atomically and restarts. Only when the new release is
running does it run `migrate-access --finish`, which takes the copies out of
`config.json` and moves `tokens/api-key.*.token` into the backup directory; a
failed `--finish` is a warning, and the release ignores the copies until a rerun. A fresh install stays disabled and stopped and prints
`installed: setup needed`.

The installer refuses to proceed when the unit, the admin wrapper or `current`
exist but were not created by this project, or when a managed path is a symbolic
link. Install, uninstall and the admin command share the lock
`/run/claude-rotate.lock`; `install.sh` hands its lock to the admin through
`CLAUDE_ROTATE_LOCK_FD`. `CLAUDE_ROTATE_PREFIX` relocates every fixed path, for
the tests only.

`claude-rotate-admin` exit codes: 0 done, 1 refused with nothing changed, 2
stored but the service failed to (re)start, 3 stored but the configuration is
still incomplete (service left disabled).

## Everyday commands

| Action | Command |
| --- | --- |
| Status | `sudo systemctl status claude-rotate --no-pager` |
| Follow logs | `sudo journalctl -u claude-rotate -f` |
| Last 100 log lines | `sudo journalctl -u claude-rotate -n 100 --no-pager` |
| Restart, stop, start | `sudo systemctl restart\|stop\|start claude-rotate` |
| Disable or enable at boot | `sudo systemctl disable --now claude-rotate`, `enable --now` |
| Health | `sudo systemctl show claude-rotate -p ActiveState -p NRestarts -p MemoryCurrent -p MemoryMax` |

A running process proves nothing about tokens or upstream availability. After an
install or upgrade, check `claude-rotate-admin status`, an authenticated
`/rotate/status` and one streamed request through the tailnet. Monitor disk
space, restart counts and `storage_errors`.

## Layout and permissions

| Path | Owner and mode | Contents |
| --- | --- | --- |
| `/opt/claude-rotate/releases/<id>/` | root, `0755`/`0644` | Code, `.venv/`, `installed-requirements.txt`, marker `.claude-rotate-release` (`.claude-rotate-building` during a build) |
| `/opt/claude-rotate/current` | root symlink | The active release, switched atomically |
| `/usr/local/sbin/claude-rotate-admin` | root `0755` | Runs the admin from `current` with the release's interpreter |
| `/etc/systemd/system/claude-rotate.service` | root `0644` | Copy of `deploy/claude-rotate.service` |
| `/etc/claude-rotate/`, `tokens/` | `root:claude-rotate 0750` | `config.json`, account and static bearer tokens (`0640 root:claude-rotate`); before migration, API keys `tokens/api-key.KEY.token` (service user, `0600`) |
| `/etc/claude-rotate/pre-access-TIME-ID/` | root `0700` | Left by `migrate-access`: `config.json` as it was before the copy, and after `--finish` the `tokens/api-key.*.token` files it moved; `access-migration.json` (root `0600`) records it between the copy and `--finish`. `pre-revert-TIME-ID/` holds `config.json` before a `--revert`. |
| `/var/lib/claude-rotate/` | `claude-rotate 0700` | `access.json` (devices, grants, pins, API key sets), `api-keys/api-key.KEY.token` (`0700` directory), `state.json`, `credentials/` (ChatGPT and Codex logins), `device_usage.json`, `usage_history.json`, `usage_resets.json`, `provider_quotas.json`, `provider_quota_history.json`, `quota_rate_cache.json.gz` (quota-rate stretches), `history/` (`0700`: the chart's history older than 31 days, gzip day files), `ratelimit_headers.json`, `open_alerts.json`, `storage_errors.json`; files `0600` |
| `/var/log/claude-rotate/` | `claude-rotate 0700` | `audit.jsonl` and its rotations, compressed and kept as `audit-STAMP.jsonl.gz` (`audit_keep_days` caps them) |

The service reads config and tokens through its group and writes only its state
and log directories, `access.json` and the API keys included, which is how the
panel adds devices and keys without root; code, `config.json` and account tokens
are read-only to it. The umask is
`0077`. Relative token paths resolve against `/etc/claude-rotate`. Do not run
`setup.sh` there: its `0600` modes lock the service out. Never copy a developer
checkout or its virtualenv into `/opt`, and never `git pull` or `pip install`
into a release. `requirements.lock` pins the tested Debian 12 / Python 3.11
versions; it is not a hash-verified supply chain.

Backups: [OPERATIONS.md](../OPERATIONS.md#backups).

## Unit defaults

| Setting | Value |
| --- | --- |
| Paths | `CLAUDE_ROTATE_CONFIG=/etc/claude-rotate/config.json`, `CLAUDE_ROTATE_STATE=/var/lib/claude-rotate/state.json`, `CLAUDE_ROTATE_AUDIT=/var/log/claude-rotate/audit.jsonl` |
| Request body | `CLAUDE_ROTATE_MAX_REQUEST_BYTES=4194304` (4 MiB) |
| Buffered response | `CLAUDE_ROTATE_MAX_RESPONSE_BYTES=8388608` (8 MiB) |
| Proxy requests in flight | `CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS=48` |
| Audit cache | `CLAUDE_ROTATE_AUDIT_CACHE_RECORDS=10000`, `CLAUDE_ROTATE_AUDIT_CACHE_BYTES=8388608` |
| Audit rotation | `CLAUDE_ROTATE_AUDIT_MAX_BYTES=8388608` |
| Memory | `MemoryHigh=512M`, `MemoryMax=768M`, `MemorySwapMax=128M`, `MALLOC_MMAP_THRESHOLD_=262144` (glibc returns freed blocks of 256 KiB and up at once), `MALLOC_ARENA_MAX=2` (threads share two heaps) |
| Tasks, files | `TasksMax=64`, `LimitNOFILE=4096` |

These fit a 2 GiB VPS with room for Tailscale. The 48-request limit covers the
whole request, body, holds and streams included; panel and status routes are
exempt. Overload gets 503 with `Retry-After`, oversized bodies 413, oversized
buffered responses 502; streams are not capped. Each request keeps its body in
memory until it ends, so 48 requests can hold 192 MiB. Under a provider with
`"images": true` bodies may reach 32 MiB, capped together by
`max_image_bytes_in_flight` (64 MiB). uvicorn's own `limit_concurrency=96` also
counts idle keep-alive connections, which it keeps 30 seconds (longer than the
5-second `Retry-After` of its 503s). There is no CPU quota.

`MemoryHigh` is where the kernel starts slowing every allocation of the
service. The event loop then stalls, and a stall past `WatchdogSec=45s` gets
the service killed and restarted 10 seconds later, cutting every stream; the
clients see 502 from Tailscale Serve meanwhile. `MemoryMax` is the hard ceiling
(an out-of-memory kill). The gateway keeps below `MemoryHigh` by refusing large
bodies with 503 before reading them: beyond `max_image_bytes_in_flight`, and
while it is above 90% of `MemoryHigh` (OPERATIONS.md, Configuration).

Measured with `tests/load_images.py` on one CPU, 300 s per run: Codex agents
generating images back to back, request bodies growing to 28 MiB. With these
limits, 4, 6 and 8 such agents ran with no loop stall over 0.04 s and no
`memory.high` event; the cgroup peaked at 247-288 MB and fell to 104-165 MB once
they stopped. They completed 86, 116 and 136 image turns; the requests beyond
`max_image_bytes_in_flight` got 503 and were retried, and 8 of 144 turns at 8
agents failed after 4 retries. Until a large request's body and parsed text were
freed when it ended rather than at the next full garbage collection, 4 agents
stalled the loop for 140 s at these limits and 19-68 s at `MemoryHigh=768M`.
`max_image_bytes_in_flight` is what bounds throughput now; raise it with care,
since a body costs 3-4 times its size while it is read, parsed and sent.

### Resource overrides

Use `systemctl edit claude-rotate.service`, for example on a larger host:

```ini
[Service]
MemoryHigh=768M
MemoryMax=1G
Environment=CLAUDE_ROTATE_MAX_REQUEST_BYTES=8388608
Environment=CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS=64
```

Then `systemctl daemon-reload` and `systemctl restart claude-rotate`. Above 64
requests the runner's 96-connection guard answers first; raising it means
changing `LIMIT_CONCURRENCY` in `deploy/systemd_runner.py`. Other state or log
paths need ownership and sandbox write allowances in the drop-in. Never put
tokens in the unit or a drop-in.

## Runtime behavior

The runner reports ready once uvicorn listens and sends watchdog pings from
uvicorn's event loop. A stalled loop is killed after 45 seconds (SIGKILL, core
dumps off, so credentials never reach a dump); 20 seconds into the stall, and
every 20 seconds after, the runner writes every thread's stack, without
variables, to the journal (see Troubleshooting in OPERATIONS.md). `Restart=always` retries every
10 seconds without a rate limit, so a bad config restarts in a loop;
`claude-rotate-admin status` shows the last startup error. A stop gives uvicorn
30 seconds to drain and kills the rest by 40; streams and held requests can be
cut. There is no zero-downtime restart.

An invalid `state.json` is moved to `state.json.corrupt-<timestamp>` and the
gateway starts with default routing. One written by a newer release (after a
rollback) is moved to `state.json.newer-<timestamp>`; move it back before
starting the newer release again. State writes sync the file and directory. If
storage fails, the gateway keeps serving from memory, counts the failure in
`storage_errors` and logs it, rate-limited, to the journal; audit records and
state can be lost until storage is fixed. An audit record that cannot fit even
after truncation is skipped and counted.

HTTP access logging is off because panel links carry device keys. Treat the
journal and the audit log as sensitive.

## Tailnet access

Install and enroll Tailscale with its Debian instructions, then:

```sh
sudo tailscale serve --bg http://127.0.0.1:8484
sudo tailscale serve status
sudo claude-rotate-admin set-url https://HOST.TAILNET.ts.net
```

Clients use that URL as `ANTHROPIC_BASE_URL`. Serve must pass SSE unbuffered;
check a streamed request over the tailnet. Do not enable Funnel. Review the
tailnet access policy and existing Serve routes before changing them. With
`panel_tailnet` the panel opens for tailnet users without a key
([SECURITY.md](../SECURITY.md)). See the
[Serve reference](https://tailscale.com/docs/reference/tailscale-cli/serve).

Other ways to reach it. The gateway speaks plain HTTP and device keys are bearer
secrets, so never expose the port publicly.

- Same LAN: `bind` to the LAN address; anyone on that network can read keys off the wire.
- Plain WireGuard: `bind` to the server's WireGuard address.
- ZeroTier or NetBird: like Tailscale, `bind` to the overlay address.
- SSH tunnel: keep the loopback `bind` and forward port 8484.
- Cloudflare Tunnel: makes the gateway internet-reachable; put Cloudflare Access in front.

`panel_tailnet` trusts a `Tailscale-User-Login` header from anything that connects
on loopback. Never enable it while an SSH tunnel, Cloudflare Tunnel or anything
else forwards to the port; it is safe only when Tailscale Serve is the only thing
in front.

## Upgrade and rollback

`sudo ./install.sh` from a newer reviewed checkout builds a new release, switches
`current` and restarts. Old releases stay for rollback. If an upgrade fails after
the configuration check, the installer prints the commands to restore the release
and unit that ran before; `/opt/claude-rotate/rollback` and `rollback.service`
keep them until an upgrade activates. After that, keep your own copy of the unit
before an upgrade that changes it, or take it from the matching checkout. Test
dependency upgrades, uvicorn especially, before promoting them.

To roll back or promote by hand, as root:

```sh
systemctl stop claude-rotate.service
ln -s /opt/claude-rotate/releases/RELEASE /opt/claude-rotate/current.next
mv -Tf /opt/claude-rotate/current.next /opt/claude-rotate/current
# if the unit differs: install the matching unit and systemctl daemon-reload
systemctl start claude-rotate.service
```

State and config compatibility must be checked per release:

- Before compressed history and audit logs: an older release ignores
  `history/` in the state directory and `audit-*.jsonl.gz` in the log directory
  (its charts end at 31 days and its quota-rate and rebuild read only
  `audit.jsonl` and `audit.jsonl.N`). Nothing needs moving to roll back; the
  newer release reads them again after an upgrade.

- Before family routing and device pins: the upgrade migrates `state.json` one
  way. Copy `state.json` and `config.json` before it; to roll back, stop, restore
  both and switch `current`. The older release rejects `account_pin`.
- Before provider support: object-form devices (`{"key", "providers"}`) stop
  the old release with "devices must map names to nonempty device keys". Restore
  a config from before the first such entry. `credentials/` can stay.
- Before image generation: remove `"images"` from provider entries and have
  Codex users drop the `x-openai-actor-authorization` header, which an older
  release would forward.
- From usage resets on, every panel write needs the panel PIN code: run
  `set-panel-pin` after upgrading, and add `reset_expiring` to
  `alerts.webhook.events` if that list is explicit.
- Before devices and API keys moved to the state directory: until the new release
  has started, `config.json` and `tokens/` keep their devices and keys, so the
  printed rollback commands work as they are. After `--finish`, an older release
  finds no devices in `config.json` and does not start. To roll back, stop the
  service and, before switching `current`, run the new release's admin:
  `sudo /opt/claude-rotate/releases/NEW/.venv/bin/python -I
  /opt/claude-rotate/releases/NEW/deploy/claude_rotate_admin.py migrate-access
  --revert` (`install.sh` prints it with the path filled in). It keeps the current
  `config.json` in `pre-revert-TIME-ID/`, writes `access.json`'s devices, grants,
  pins and API key sets into it (changes since the upgrade included, so a
  revocation holds), copies `api-keys/` back to `tokens/` (service user, `0600`)
  and renames `access.json` to `access.json.reverted-TIME`, so the next upgrade
  copies afresh. Other config changes since the upgrade (accounts, PIN code, URL)
  stay. If both `config.json` and `access.json` hold entries that differ, for
  example after a hand restore of an old `config.json`, `migrate-access` and
  `install.sh` refuse and list the differing names: choose with `migrate-access
  --keep-access` (what this release runs on) or `--keep-config` (what the older
  release ran on). `install.sh` prints both with the new release's paths, since
  `claude-rotate-admin` still runs the old release there.
- A credential from a build that kept it at `<state dir>/<provider>-credential.json`
  or in `credential_file`: remove `credential_file`, stop the service, and install
  the server's last copy (not the sign-in machine's, which is spent) with
  `install-credential`, then delete the old file.

## Removal

```sh
sudo ./uninstall.sh                     # keeps /etc/claude-rotate, state, logs and the service user
sudo ./uninstall.sh --purge [--yes]     # deletes them too, the history archive (state/history/) and compressed audit logs included
sudo ./uninstall-legacy.sh [--purge]    # also removes the manual releases 89ec74a and 89ec74a-recovery.*
```

The scripts take the shared lock and check every target first: the unit must
carry this project's `ExecStart`, the wrapper its marker, `current` must point
into `releases/`, and no managed path may be a symlink. Any failure aborts with
nothing removed. They stop the service and delete only after systemd reports it
inactive. Unknown directories under `releases/` and drop-ins are kept and
reported. `--purge` asks for confirmation unless `--yes`, refuses symlinked data
directories, and removes the user only when it is a system account with home
`/nonexistent`, a nologin shell, primary group `claude-rotate` and no running
process. Home checkouts, Tailscale
Serve routes and other services are never touched. Reruns exit 0.

## Migration

A manual install already in this layout (including releases `89ec74a` and
`89ec74a-recovery.*`): `sudo ./uninstall-legacy.sh`, then `sudo ./install.sh`,
which adopts `/etc/claude-rotate`. Expect a short outage. Running `install.sh`
alone also works, but leaves the old release directories; delete those by hand
after checking `readlink /opt/claude-rotate/current`, since either uninstall
script would remove the whole installation.

A service running from a home checkout has a unit the installer refuses to
replace. Stop and disable it, back up its config, tokens, state and logs (copy a
ChatGPT or Codex credential only now, with the service stopped), move its unit
aside and `daemon-reload`. Copy `config.json` and the tokens into
`/etc/claude-rotate`, with token paths as `tokens/NAME.token` and a loopback
bind, then run `sudo ./install.sh` and verify before retiring the old checkout.

## Other hosts

Without systemd, run it from a checkout:

```sh
pip install -r requirements.txt
./setup.sh                         # config.json, tokens/, logs/ next to the script
./setup.sh add-account acct-1      # paste the output of: claude setup-token
./setup.sh add-device my-laptop    # prints the device's settings
./setup.sh onboard maria laptop    # same, for device maria-laptop, with a welcome block
python3 rotator.py
```

`setup.sh` keeps `config.json` and tokens at `0600` in a `0700` directory.
Restart `rotator.py` after every config change. For macOS, read the comments in
`deploy/com.example.claude-rotate.plist`: launchd needs the full `python3` path
and a checkout on a local disk.
