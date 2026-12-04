# Operations reference

Everything here runs on the server as root. Installation, file layout, service
limits, upgrades and tailnet access are in [deploy/README.md](deploy/README.md);
the trust model is in [SECURITY.md](SECURITY.md).

## Admin commands

`claude-rotate-admin` works from any directory. A command that changes the
configuration validates it, takes the lock shared with `install.sh`, writes files
atomically with the [right modes](deploy/README.md#layout-and-permissions) and
restarts the service. It prints `is live` only after systemd reports the service
active; otherwise `NOT live` and exit code 2 ([exit codes](deploy/README.md#installer)).
`--no-restart` stores a change without touching the service, so several changes
can share one restart. Names are 1-64 ASCII letters, digits, `_` or `-`, starting
with a letter or digit.

The device and API key commands (`add-user`, `remove-user`, `grant`, `revoke`,
`pin-device`, `unpin-device`, `add-api-key`, `remove-api-key`, `pin-api-key-set`,
`unpin-api-key-set`) change `access.json` and `api-keys/` in the state directory,
not `config.json`. With the service running and a panel PIN code set, they ask
for the [panel PIN code](#panel-pin-code) and go through the gateway, which applies
the change at once, without a restart, and they print `gateway updated: ... is
live`, or the gateway's message when nothing changed; `--no-restart` changes
nothing there. Otherwise, or with `--offline`, they write the files as the service
user and restart as above. On a host not yet migrated they run
`migrate-access` first, which copies and leaves `config.json` as it is.

| Command | What it does |
| --- | --- |
| `status [--json]` | Service, accounts with quota readings, devices with effective pins, providers, runway, pending usage resets, storage errors, last startup error. Live when the service answers, from saved state otherwise. |
| `add-token NAME [--token-file F]` | Add an account or replace its token. Reads the token from a hidden prompt, stdin or the file; it never appears in arguments or output. Alias `add-account`. |
| `remove-token NAME` | Remove an account and delete its token file. Alias `remove-account`. |
| `add-user NAME [--providers LIST]` | Mint a device key and print the device's settings and panel link. Without `--providers` the key reaches the Claude accounts only. Refuses an existing name. Alias `add-device`. |
| `remove-user NAME` | Revoke a device. Alias `remove-device`. |
| `grant NAME LIST`, `revoke NAME LIST` | Change which providers an existing key reaches, keeping the key. |
| `pin-device NAME ACCOUNT --mode strict\|fallback`, `unpin-device NAME` | Set or clear a [device pin](#device-pins). |
| `add-api-key SET KEY [--provider P] [--upstream URL] [--token-file F]`, `remove-api-key SET KEY` | Manage [API key sets](#api-key-sets). |
| `pin-api-key-set DEVICE SET`, `unpin-api-key-set DEVICE PROVIDER` | Pin a device to an API key set on that set's provider path, or remove the pin. |
| `install-credential PROVIDER [--images] [--file F]` | Install a [Sign in with ChatGPT credential](#chatgpt-and-codex), or with `--images` a Codex login. |
| `rotate [ACCOUNT]` | [Manual switch](#manual-switch) with a brief restart. |
| `set-url URL` | Set `public_url`, the base URL `add-user` prints. No restart. |
| `set-panel-pin` | Set the [panel PIN code](#panel-pin-code). |
| `resets [--json]`, `add-reset TARGET TYPE EXPIRES [--note N]`, `reset-applied ID`, `remove-reset ID` | [Usage resets](#usage-resets). |
| `ratelimits [--json] [--last N]` | Latest Claude rate-limit headers per account and model, and recent upstream 429s. See [Audit log](#audit-log-and-rate-limit-headers). |
| `quota-rate [--days N] [--min-step POINTS] [--json]` | [Quota rate](#quota-rate) report. Works with the service stopped. |
| `activate` | Validate `config.json` after a manual edit, then enable and restart the service, or stop and disable it if the configuration is not ready. |
| `check` | Exit 0 if the configuration is complete, 3 if setup is needed, 1 if invalid. Run it before `activate` after a hand edit. |
| `init` | Create or adopt `/etc/claude-rotate`; run by `install.sh`. |
| `migrate-access [--finish\|--revert\|--keep-config\|--keep-access]` | Copy `devices` and `api_key_sets` from `config.json`, and the `tokens/api-key.*.token` files, to `access.json` and `api-keys/` in the state directory, keeping `config.json` in `/etc/claude-rotate/pre-access-TIME-ID/`; `config.json` and `tokens/` stay as they are. `--finish`, once the new release runs, removes the copies from `config.json` and moves the key files into that backup. `--revert`, with the service stopped, puts `access.json`'s entries and keys back into `config.json` and `tokens/` for an older release (an `openrouter` set without an `upstream` gets `https://openrouter.ai/api`, which older releases need) and renames `access.json` and `api-keys/` with a `.reverted-TIME` suffix. When both hold differing entries it refuses and lists their names; `--keep-access` keeps what this release runs on, `--keep-config` (refused when `config.json` lists no devices) what an older release ran on: it also moves `api-keys/` files of keys `config.json` no longer lists into the backup and restarts a running service. An interrupted `--finish` is completed only while `config.json` and `tokens/` are as it left them; otherwise they are compared as above. `install.sh` runs the copy and `--finish`; reruns do nothing. |

The service runs only with at least one enabled account token and one device
key; otherwise the admin stops and disables it, so an unconfigured install does
not restart in a loop.

## Configuration

`/etc/claude-rotate/config.json` (`config.json` next to `rotator.py` on a
standalone checkout) is read once at startup. Edit it with `sudoedit`, run
`claude-rotate-admin check`, then `activate`.

| Key | Default | Meaning |
| --- | --- | --- |
| `bind`, `port` | `127.0.0.1`, `8484` | Listener. Keep loopback behind Tailscale Serve. |
| `public_url` | none | Base URL printed by `add-user`; set with `set-url`. |
| `accounts[]` | required | `{name, token_file}` per subscription, plus optional `priority` (lower is preferred, default 100), `disabled` (`true` benches it), `billing` (plan timeline, see [Billing](#billing)) and `weight` (weekly quota relative to Max for accounts without `billing`, default 1). |
| `devices{}` | required | `name: "device key"` for Claude access only, or `name: {key, providers, account_pin, api_key_pins}`. `providers` lists grants, `anthropic` being the Claude accounts; it may be omitted only when `account_pin` is set. Once migrated it lives in `access.json` in the state directory, same form; see [Devices](#devices). |
| `providers{}` | `{}` | [Other providers](#other-providers) and [ChatGPT and Codex](#chatgpt-and-codex). |
| `api_key_sets{}` | `{}` | [API key sets](#api-key-sets); written by the admin. In `access.json` once migrated. |
| `strategy` | `consume-first` | Or `least-used`. See [Routing](#routing). |
| `switch_threshold` | `0.8` | 5h utilization that triggers a switch. |
| `switch_threshold_7d` | `0.98` | Threshold for the 7d and Fable 7d claims. |
| `switch_cooldown_s` | `300` | Minimum seconds between voluntary switches; hard limits ignore it. |
| `switch_margin` | `0.05` | A threshold switch needs a candidate this much less used. |
| `consume_first_margin_s` | `3600` | Proactive switch only when the candidate's weekly reset is this much sooner. |
| `hold_max_s` | `0` | Seconds a request may wait when its model family is blocked on every account; 0 is off. |
| `refresh_idle_s` | `1800` | An account without quota headers for this long gets a 1-token `claude-haiku-4-5` probe (about 9 tokens of quota). 0 turns ordinary probes off; rejected tokens are still checked every 5 minutes. |
| `panel_tailnet` | `false` | Open the panel to tailnet users without a key. Needs a loopback `bind`, and is safe only with Tailscale Serve alone in front ([SECURITY.md](SECURITY.md#network)). |
| `panel_pin_hash` | none | Written by `set-panel-pin`. |
| `plans{}` | built in | `name: {price, weight}`. See [Billing](#billing). |
| `prices_per_mtok{}` | `{}` | Price overrides. See [Prices](#prices). |
| `alerts` | see below | `device_tokens_per_hour` (5000000) and `util_warn` (0.8) for panel alerts, `missing_quota_headers_after` (5), `runway_low_minutes` (60), `reset_reminders` (`[1440, 120, 30, 10]`), `webhook`. See [Alerts](#alerts). |
| `max_request_bytes`, `max_response_bytes` | 32 MiB each | Request body limit (413 above it) and buffered response limit (502 above it). |
| `max_concurrent_requests` | `0` (no limit) | Proxy requests in flight, streams and holds included; 503 with `Retry-After` above it. |
| `max_image_request_bytes`, `max_image_bytes_in_flight`, `max_concurrent_images` | 32 MiB, 64 MiB, 2 | Limits under a provider with `"images": true`. See [Image generation](#image-generation-and-web-search). |
| `memory_shed_percent` | `90` | Under a memory limit, refuse large bodies above this percent of it; 0 is off. See below. |
| `audit_max_bytes` | 16 MiB | Audit log rotation size, at least 4096. Rotated files are compressed and kept; see [Audit log](#audit-log-and-rate-limit-headers). `audit_backups` from older releases is accepted and ignored. |
| `audit_keep_days` | 0 (keep all) | Deletes compressed audit files rotated more than this many days ago. |
| `audit_cache_records`, `audit_cache_bytes` | 100000, 32 MiB | Audit records kept in memory for analytics. |

Each limit from `max_request_bytes` to `audit_cache_bytes`, and `refresh_idle_s`,
can be overridden by an environment variable of the same name in upper case
with a `CLAUDE_ROTATE_` prefix, for example `CLAUDE_ROTATE_MAX_REQUEST_BYTES`,
`CLAUDE_ROTATE_MAX_RESPONSE_BYTES`, `CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS`,
`CLAUDE_ROTATE_MAX_IMAGE_REQUEST_BYTES`, `CLAUDE_ROTATE_MAX_IMAGE_BYTES_IN_FLIGHT`,
`CLAUDE_ROTATE_MAX_CONCURRENT_IMAGES`, `CLAUDE_ROTATE_AUDIT_MAX_BYTES`,
`CLAUDE_ROTATE_AUDIT_KEEP_DAYS`, `CLAUDE_ROTATE_AUDIT_BACKUPS` (ignored), `CLAUDE_ROTATE_AUDIT_CACHE_RECORDS`,
`CLAUDE_ROTATE_AUDIT_CACHE_BYTES`, `CLAUDE_ROTATE_MEMORY_SHED_PERCENT` and
`CLAUDE_ROTATE_REFRESH_IDLE_S`. The
Debian unit sets several of them ([unit defaults](deploy/README.md#unit-defaults)).
`CLAUDE_ROTATE_CONFIG`, `CLAUDE_ROTATE_STATE` and `CLAUDE_ROTATE_AUDIT` set the
config, state and audit paths. Invalid values fail startup.

Under a memory limit (systemd's `MemoryHigh`, else `MemoryMax`), the gateway
reads its own cgroup's `memory.current`, less the page cache in `memory.stat`,
at most once a second. Above `memory_shed_percent` (90) of the limit, while
another large body is in flight, it first returns the heap's free blocks to the
system (glibc's `malloc_trim`) and reads again; if still above, a request whose
body is over 1 MiB, or of undeclared length, gets 503 with `Retry-After: 5`
before its body is read, audited with `refused: "memory pressure"`. Smaller
requests and the panel keep working, and with no large body in flight nothing
is refused, since refusing would free nothing. After each large request (at
most once a second) the gateway also runs a full garbage collection and trims
the heap, so memory follows what is in use. Past `MemoryHigh` the kernel slows
every allocation of the process and the event loop can stall until the watchdog
kills it, cutting every stream. Where the cgroup files cannot be read (no cgroup
v2, macOS) this is off, and the journal says so once at start.

## Accounts and devices

### Claude tokens

`claude setup-token` opens the same browser sign-in as `/login` (with a
paste-a-code fallback on a headless host) and prints an `sk-ant-oat01-` token
valid for about a year. It requires a Pro, Max, Team or Enterprise subscription
and saves the token nowhere. The account that finishes the browser sign-in owns
the token, whatever the CLI is logged in as, so keep one browser profile per
account, or use `CLAUDE_CONFIG_DIR=~/.claude-acct2 claude setup-token` for a
separate CLI login. After `add-token`, send one request and check that the new
account's meter moves.

There is no CLI to list or revoke setup tokens; revoke them in claude.ai
settings. Subscription tokens serve Claude Code traffic, which is all the
gateway forwards on its Claude routes.

After three upstream 401s on inference or probes, the gateway confirms with its
own inference probe and then marks the account **Token rejected**, excludes it
from automatic and fallback routing, raises `auth_failed` and rechecks it every
5 minutes. A 2xx from an inference request or a probe, or valid quota headers on
any answer, restores it; a 2xx from a metadata path such as `/v1/models` does
not. If every enabled token is rejected, requests take turns over them and get
the upstream answer. Renew with `claude setup-token` and `add-token NAME` for the
existing account.

### Devices

A device key is what the device sends as `CLAUDE_CODE_OAUTH_TOKEN` (or as the
bearer token on a provider path). A key in string form reaches the Claude
accounts only. The object form lists its grants; a request to a provider not
granted gets 403. Use `add-user NAME --providers anthropic,openai` for a new key,
or `grant`/`revoke` to change an existing one. Revoking is `remove-user`, or
**Revoke** in the panel. Empty, duplicate and placeholder keys fail startup. Name
devices `<user>-<machine>` and the per-device tables read as per-person tables.

Devices, their grants and pins, and the [API key sets](#api-key-sets) live in
`/var/lib/claude-rotate/access.json` (`{"version": 1, "devices": {...},
"api_key_sets": {...}}`, the config's form) and their secrets in
`/var/lib/claude-rotate/api-keys/`, owned by the service user with mode `0600`.
`install.sh` copies them there once with `migrate-access` and, after the new
release has started, removes the copies with `migrate-access --finish`. The gateway reads
`access.json` when it exists and ignores, with a startup warning, any `devices` or
`api_key_sets` left in `config.json`; without it, it reads `config.json`, and its
first live change writes `access.json` from what it runs on. A change from the
panel or through the gateway applies to the next request: a new key works, a
revoked key gets 401, and open connections stay up.

## Routing

Automatic traffic has two routes. A model ID containing `fable`
(case-insensitive) uses the Fable route; everything else uses the default route.
The 7d claim and any reported 5h claim apply to both; Fable 7d applies to Fable
only. Other claims are learned per account and family. A weekly reading without
a 5h header retires that window. Routes and readings survive restarts in
`state.json`.

Automatic routing prefers accounts below each applicable threshold. When every
account with quota is over a soft threshold, the active one keeps serving. A
claim that is rejected or at 100% blocks the families it applies to until its
reset or a bounded recheck.

- `consume-first` (default) uses the account whose weekly window resets soonest,
  so quota that would expire unused is spent first. It also switches below the
  threshold when another usable account resets at least
  `consume_first_margin_s` sooner. A passed reset counts as advanced by whole
  weeks until a new reading arrives.
- `least-used` compares 5h utilization if present, else the highest applicable
  utilization.
- `switch_cooldown_s` and `switch_margin` stop ping-pong at a threshold. A quota
  rejection always switches at once.
- An ambiguous 429 paces that account and family for a bounded `Retry-After`
  rather than switching. A repeated ambiguous Fable 429 can exclude the account
  from Fable for a while. An unexplained aggregate rejection blocks the family
  until a recheck.
- When every account with a usable token is blocked for a family, the earliest
  relief is the first account whose blockers all end. With `hold_max_s` the
  request waits for it or the deadline, then reselects. If everything is still
  blocked, the request makes one upstream attempt, cycling per family from the
  account due to recover first, so stale readings get refreshed.

Accounts with a lower `priority` form a tier that is used first. A backup tier
serves only when every preferred account is spent, and traffic returns after the
cooldown when a preferred account resets (`priority_recovery`). `"disabled":
true` takes an account out of rotation but keeps it on the panel; a disabled
active account is replaced before the next request, and with every account
disabled requests get 503 without reaching Anthropic.

Every switch is an event in `/rotate/status` `recent_events` and in the panel's
recent switches, with a reason: `quota_exhausted`, `utilization>=<threshold>`,
`consume_first`, `priority_recovery`, `account_disabled`, `auth_failed` or
`manual`. A 429 without a switch has its verdict in the request's `rate_limits`
audit entries.

### Manual switch

`claude-rotate-admin rotate [ACCOUNT]` picks the next account in configuration
order that exists, is enabled, has a non-empty token file and is under both
thresholds by the saved state, or checks the same for ACCOUNT, and refuses
otherwise. It stops the service, re-reads the state saved during the drain,
writes the new active account for every eligible route with a `manual` event and
starts the service. The cooldown then protects the choice; after it the policy
applies again. For a durable preference, use `priority`.

The panel's **Select** and **Rotate** switch without a restart, to an enabled
account under both thresholds. A panel pick holds until the account reaches a
threshold, runs out or is disabled, or until **Resume auto**. Device pins take
precedence over both.

## Device pins

```json
"devices": {
  "laptop": {"key": "<device key>", "account_pin": {"account": "acct-1", "mode": "strict"}}
}
```

- `strict` uses the account whenever it is enabled, even above a threshold or
  with a quota block, and returns its first 429 to the client. A disabled or
  unavailable account gives 503.
- `fallback` uses the account while it has quota for the requested family and
  falls back to automatic routing otherwise, returning when it is eligible again.

Set pins with `pin-device`/`unpin-device` or the saved account pin in the
panel's device **Access**; the entry above is in `access.json` once migrated. A
pin needs the `anthropic` grant; revoking that grant clears the pin. Clear or
reassign pins before removing their account. An Anthropic account pin and an
Anthropic API key pin are mutually exclusive. The panel's device **Edit** sets a
pin until restart, **Auto until restart** overrides a saved pin, and **Use
config** removes the override.

## The panel

`/rotate/panel?key=KEY` opens for any key with the `anthropic` grant, and with
`panel_tailnet` for any tailnet user without a key. The page drops the key from
the address bar and polls with headers, so a reload needs the original link.

- Headline: when the general weekly quota runs out and which reset brings it
  back, weekly quota left, burn rate, requests in 24 h, 7-day API-equivalent
  cost, the runway, and alerts (a device over `device_tokens_per_hour`, an
  account over `util_warn`, a broken billing entry, a failing provider).
- Account cards: one meter per quota reading (5h, 7d, Fable 7d) with time to
  reset and any block, the active account per family, **Select**, **Rotate** and
  **Resume auto**. A reading more than 10 minutes older than the account's last
  answer shows its age.
- OpenAI cards: meters for the plan's latest figures per limit and window
  (5h, 7d, images 24h), warning at 90%. The images meter shows only above 5%
  used; the images badge shows whether images work.
- Section explanations sit behind the (i) button in each section title (Weekly
  quota, Quota rates, Subscriptions, By model for the cost figures, Usage
  resets): hover for the text, or press to show it under the title.
- Weekly quota chart: one band per provider, stacked on one vertical scale: each
  `openai-siwc` provider at the bottom, Anthropic above. A band's height is the
  provider's weekly capacity in Claude Max weeks: the summed plan weights of the
  enabled accounts for Anthropic (two Ultra accounts are 4), the provider's
  `weight` for OpenAI (see [ChatGPT and Codex](#chatgpt-and-codex)). Each band
  has its own 0% baseline and its limit line in the provider's colour, with ticks
  at 0 and 100% (and 50% when the band has room) of that provider's own limit.
  Inside its band, each line shows the share of the provider's weekly quota used,
  with a sentence per provider above the chart. Anthropic is red; each
  `openai-siwc` provider is blue, its line ending at its last reading. Each has
  a dashed projection when there is enough history; the OpenAI sentence gives the
  run-out time when it comes before the window's reset, as the Anthropic one does,
  and the reason when there is no projection.
  The legend names the lines ("Anthropic", and "OpenAI" or the provider names when
  more than one is configured), the projection and the hatching; no names are
  written inside the plot. Each line ends in a dot with its percentage at the
  bottom right, or the top right at the bottom of its band, or to the left of the
  dot when the dot is at the plot's right edge (no projection on a narrow chart);
  labels that would overlap stack in the order of their dots. An OpenAI dot shows no percentage
  once its weekly window has reset. Red hatching (45°) fills the Anthropic band
  for time when every Anthropic account is at its limit, blue hatching (135°) an
  OpenAI band for time when that provider's weekly window is at 100%, past or
  projected. The switch in the title picks the range: 3, 7, 14 or 30 days back,
  from the first reading at the earliest, and the projection up to that many
  days ahead (at most 7.5); its hover title says since when there is history,
  and so does a note by the buttons when the history is shorter than the range.
  The default is 7 days, 3 when the chart is under 600 px wide; a choice is
  remembered in the browser's local storage. Tap or hover for values. Drag the
  chart (mouse or one finger) to move through time; the wheel or a two-finger
  pinch zooms around the pointer, down to 3 hours; a double click or double tap,
  or a range button, returns to the range. With the chart focused the left and
  right arrows move a tenth of the window and + and - zoom. The window stays
  between the oldest reading, archive included, and the end of the projection.
  When it reaches past the loaded history, the panel asks both endpoints for
  more (`?days=` at least doubled, up to 365) once the window has been still for
  400 ms, and draws what it has meanwhile. There is no inertia. A vertical swipe
  on a phone still scrolls the page. **Table** covers the same
  window with a row every 3, 6, 12 or 24 hours (longer beyond 31 days): a % column per provider, and an
  "Anthropic used" column with the summed usage of the combined limit, such as
  "140% of 200%". After now only the projections have values; the tooltip and
  the cells of a line without one show "–". With several OpenAI providers the table can
  scroll sideways. The Anthropic line
  is `weekly` in `/rotate/status`: the enabled accounts' general weekly use
  summed against their combined capacity (each account weighted by plan),
  sampled every 30 minutes into `usage_history.json` and kept 31 days, then
  moved to the [history archive](#history-archive). Its
  projection spends the last 24 h rate consume-first and drops at each projected
  reset. The OpenAI lines come from `/rotate/quota-history`, where the Codex
  weekly window (`limit` `codex`, `minutes` 10080) also carries `projection`
  (`[time, used %]` pairs), `eta` (first time at 100%, or null) and `note` (why
  there is no projection, or null). The same method: the rise over the last 24 h
  divided by the time in it with quota left, idle time since the last reading
  included, from the latest reading, flat at 100% until `resets_at`, 0 there,
  then the same rate. A new window starts when the last known `resets_at` has
  passed (or, with none known, when usage drops); a reset time that moves with no
  drop is the same window. A reading whose own `resets_at` is behind it still
  shows the old window: it starts no new one, and as the latest reading the
  projection starts from 0. There is no projection when less than an hour of the
  last 24 h had quota left, when usage did not rise, or when no reading carries a
  reset time; a window already at 100% then still shows flat at 100% until its
  reset and 0 after it.
- Quota rates: the [quota rate](#quota-rate) summary, recomputed every 10 minutes.
  The images row shows only above 5% used.
- Subscriptions: per account or provider with `billing`, the last 13 billing
  periods with prorated price, weekly quota use, hours at the limit and
  API-equivalent cost. The last column shows the most of the combined weekly
  quota used in any 7 days, and the same with this account one plan down or up:
  over 100% means every account would have run out.
- Devices: every device, and removed ones with history, with last seen, last
  model, pin, usage over 24 h, 7 d, 30 d and all time, and a 30-day cost trend.
  **Add device** mints a key for the chosen providers, after a confirmation, and
  shows the key, the `export` lines and the panel link once. Per device,
  **Access** edits its providers, saved account pin and API key set pins; **Save**
  checks the combination, lists the steps in one confirmation (an unpin before the
  revocation it needs) and sends them in order, stopping at the first refusal.
  **Revoke** removes its key after a confirmation.
- API keys: each set with its provider, upstream and keys in order, with
  **Remove**; a form adds a key (set, provider and upstream for a new set, name,
  secret, order) after a confirmation, or replaces an existing key's secret. A
  secret is never shown; the field is cleared once the key is saved.
- Gateway: **Restart gateway**, after a confirmation. The gateway answers, lets
  requests in flight finish for up to 30 s, saves its state and exits; systemd
  starts it again after `RestartSec` (10 s) plus its startup, and the panel waits
  until it answers. The button shows only when something will start the gateway
  again: under systemd, where `deploy/systemd_runner.py` (seeing `NOTIFY_SOCKET`)
  sets `CLAUDE_ROTATE_SUPERVISOR=systemd`, or under launchd with the example plist's
  label (`XPC_SERVICE_NAME` equal to `com.example.claude-rotate`, `KeepAlive`
  true; keep that label if you copy the plist). A shell's `INVOCATION_ID` or
  `XPC_SERVICE_NAME` alone does not count. Otherwise `/rotate/status` has
  `restart_available: false` and `POST /rotate/restart` answers 409 `"reason":
  "no_supervisor"`.
- By model, by account (24 h), by API key and API key use by device (24 h), and
  recent switches.
- Usage resets, the last card.

The 24 h figures come from the audit log, priced at read time. Longer periods
come from `device_usage.json` (daily totals per device and model for 31 days,
per account for 400 days, and all-time totals), updated with every request,
saved every minute and priced when recorded. If the file is missing or unusable
at startup, the gateway rebuilds it from the audit logs and from
`usage_history.json`, at current prices. Up to about 32 MB of logs this happens
before it starts; with more (a year of compressed logs can take minutes), it
starts at once and rebuilds in a thread: 500 records at a time on the event
loop, then a pause as long as that took. Meanwhile a panel banner says the 7 d,
30 d, all-time and trend figures, billing and API key costs are partial,
`/rotate/stats` has `periods.rebuilding`, and the journal gets a warning every 5
minutes. Nothing is saved until the rebuild ends, so a stop in between leaves
the file as it was and the next start does the same rebuild again; a record the
rebuild cannot add is skipped and counted (one warning). The rebuild costs time
and loses nothing the logs still hold, but do not delete the file to refresh
prices or counts.

### JSON endpoints

All take the same access as the panel, preferably as `Authorization: Bearer KEY`.

| Endpoint | Returns |
| --- | --- |
| `GET /rotate/status` | Accounts with `claims`, `active_by_family` (`active_account` is the default route), effective `device_pins` with their source, `recent_events`, `providers` with `quotas`, `runway`, `usage_resets`, `storage_errors`, and health: `last_loop_ok`, `refresh_loop_dead`, `quota_by_family` with `all_accounts_spent` and `earliest_relief`. Per account: `last_quota_header_at`, `answers_without_quota_headers` and token rejection state. `?days=N` (1 to 365) keeps only the last N days of `weekly.series` and the newest sample before them; above 31 the older part comes from the [history archive](#history-archive). `weekly.history_from` is the oldest time with history, archive included, and with archived history `weekly.archive_step` the thinning step in seconds and `weekly.archive_until` the first live sample: points before it come from the archive. |
| `GET /rotate/stats` | Rollups, alerts, the longer `periods`, `billing` and `provider_billing`, paid API totals. |
| `GET /rotate/quota-rate` | The last [quota rate](#quota-rate) summary with its computation time, or `"status": "computing"`; read errors in `source_errors`. |
| `GET /rotate/quota-history` | Observed OpenAI quota series per provider, with `as_of`; the Codex weekly entry adds `projection`, `eta` and `note`. `?days=N` (1 to 365) keeps only the last N days of points and the newest one before them, so a provider with no reading in the range keeps its last one; the projection still uses the live points. Above 31 the older points come from the [history archive](#history-archive). `history_from` is the oldest time with a reading, archive included, or null; with archived points, `archive_step` is their thinning step in seconds and each entry's `archive_until` its first live point. |
| `GET /rotate/ratelimits` | The rate-limit header table behind `claude-rotate-admin ratelimits`. |

### Panel PIN code

Every panel write needs the panel PIN code: `POST /rotate/switch` (`{"account":
NAME}` or `{"auto": true}`), `POST /rotate/device-pin` (`{"device", "account_pin":
{"account", "mode"}}`, `"account_pin": null` for auto until restart, or
`"use_config": true`), the three [usage reset](#usage-resets) writes, `POST
/rotate/access` and `POST /rotate/restart`. It is separate from a device's
`account_pin`.

`POST /rotate/access` takes `{"action": ..., fields}` and applies one change to
`access.json` and the running gateway:

| Action | Fields |
| --- | --- |
| `add_device` | `device`, optional `providers` (default `["anthropic"]`); answers the new `key` and the client `lines`, the only time a key is sent |
| `remove_device` | `device`, `"confirm": true` |
| `grant`, `ungrant` | `device`, `providers`; `ungrant` needs `"confirm": true` |
| `pin_account`, `unpin_account` | `device`, and `account` and `mode` to pin |
| `pin_key_set`, `unpin_key_set` | `device`, and `set` to pin or `provider` to unpin |
| `add_api_key` | `set`, `api_key` (the name), `secret`, optional `provider` and `upstream` for a new set and `position` (0 first); replacing an existing key's secret needs `"confirm": true` |
| `remove_api_key` | `set`, `api_key`, `"confirm": true` |

The panel never revokes the key or the `anthropic` grant of the device it runs as,
nor takes that grant from the last device holding it: both get 409 with `"reason":
"own_device"` or `"last_admin"`. The admin commands unlock as another device with
that grant when the target is the one they would use; for the last one they write
the files and restart, with a warning.

The rules are the admin's: a refusal is 400 with the reason and changes nothing,
a missing confirmation adds `"reason": "confirm"`, a field of the wrong JSON type
is 400, and a failed write of `access.json` is 500 with `"reason": "storage"`: the
gateway keeps its previous tables, but a new or replaced secret may already be on
disk and a removed one deleted. Answers carry names, never a secret. Each change
is audited as `access_ACTION` with the names it touched, and `add_api_key` with
the set's provider, upstream and the key's position. `POST /rotate/restart` with
`{"confirm": true}` is audited as `restart`, answers `{"restarting": true}`, then
shuts the gateway down cleanly.

`set-panel-pin` asks twice for 6 to 64 digits, stores a salted PBKDF2-SHA256 hash
as `panel_pin_hash` and restarts. Without it, writes get 403 with `"reason":
"no_pin"`. With it, a write without an unlock gets 401 `"reason": "locked"`, and
the panel asks for the code. `POST /rotate/unlock` with `{"pin": "..."}` sets an
`HttpOnly`, `SameSite=Strict` cookie for `/rotate` (`Secure` over HTTPS) that
unlocks writes for 5 minutes from entry, for the identity that entered it (the
`Tailscale-User-Login`, or the device key's name). After 5 wrong codes from one
identity within 15 minutes, that identity is locked out for 15 minutes; after 20
from all identities together, everyone is. A lockout is logged, recorded as a
`panel_pin_locked` event, and each failure is audited. Unlocks and lockouts live
in memory: a restart clears both. The admin's reset, device and API key commands
unlock as the first device with the `anthropic` grant, so a lockout of that device
blocks the reset commands too. The device and API key commands do not wait for it:
when the gateway refuses unlocking, they say so, write the files and restart the
service, and `--offline` does that without asking the gateway; root can always
revoke a key. Writes accept only same-origin JSON.

## Runway

An orchestrator can read `runway` from `GET /rotate/status` before it starts more
agents:

```json
"runway": {
  "anthropic": {
    "default": {"minutes_left": 110, "next_reset": 1796180000, "rate_per_hour": 60.0,
                "left_percent": 110.0, "claim": "5h", "relieved": false, "accounts": 2,
                "claims": {"7d": {"minutes_left": 240, "...": "..."}, "5h": {"minutes_left": 110, "...": "..."}},
                "devices": {"laptop": 0.5, "ci": 0.5}},
    "fable": {"...": "same shape, with 7d_oi among the claims"}
  },
  "chatgpt": {
    "codex": {"minutes_left": 180, "next_reset": 1796300000, "rate_per_hour": 18.0,
              "left_percent": 54.0, "window_minutes": 10080, "devices": {"laptop": 1.0}}
  }
}
```

Both Claude families can be stopped by `7d` and `5h`, Fable also by `7d_oi`. A
claim is `relieved` when its next reset comes before it runs out. `claim` is the
claim that runs out first among those not relieved (or the soonest, with
`relieved: true`), with its figures at the top and every claim under `claims`.
A usable account with no reading for a claim yet counts as a full allowance and
as one of `unknown_accounts`; such a claim does not open `runway_low`. Each
`openai-siwc` provider has one entry per limit (its weekly window, else its
longest).

`minutes_left` is quota left divided by the burn over the last 30 minutes and
ignores resets, so compare it with `next_reset` (Unix seconds). `rate_per_hour`
and `left_percent` are percent of one window, summed over accounts by plan
weight. `devices` splits the last 30 minutes' API-equivalent cost by device over
the requests that spend the binding claim. `minutes_left` is `null` with a `note`
for the first 10 minutes after a start, when nothing was spent, or before any
reading. Readings change only when an account answers, so a light burn can read
as zero.

## Alerts

```json
"alerts": {
  "webhook": {"url": "https://ntfy.sh/TOPIC", "format": "ntfy",
              "events": ["auth_failed", "family_spent", "refresh_loop"]}
}
```

`"format": "ntfy"` posts a plain-text body with `Title`, `Priority` and `Tags`
headers. `"format": "json"` posts `event`, `state`, `time` (Unix seconds),
`detail` and the affected account, provider, API key set, family or operation.
The URL is HTTP or HTTPS without user info or a fragment. Omit `events` for all
nine:

| Event | When |
| --- | --- |
| `family_spent` | Quota blocks every account with a usable token for a family until a reset (not the 5-minute blocks after bursts). |
| `auth_failed` | A gateway probe confirms a rejected token. |
| `provider_down` | A provider is down or unavailable. |
| `api_key_set_failing` | An API key set is down or degraded by unusable key files, or one of its keys answered the last request with 401 or 402. Anthropic answers a reached spend limit with a plain 400, which neither moves to the next key nor raises this. |
| `refresh_loop` | Minute maintenance stopped or went 3 minutes without a successful cycle. |
| `storage_error` | A storage operation failed within the last 5 minutes. |
| `runway_low` | A runway claim runs out within `runway_low_minutes` before its next reset. Clears above 1.5 times that or when a reset comes first. |
| `quota_headers_missing` | `missing_quota_headers_after` consecutive inference or probe answers lack a valid quota header. |
| `reset_expiring` | A recorded usage reset is about to expire, or expired unused. One-shot, `state` `reminder` or `expired`. |

The evaluator runs every 30 seconds from 2 minutes after startup. It sends one
`active` and one `cleared` per condition, at least 60 seconds apart, and
coalesces quick transitions. A failed delivery is retried after 60 seconds,
doubling to 15 minutes; the journal logs only the start and the end of a failure.
Open alerts are kept in `open_alerts.json`, so a restart does not repeat them and
sends `cleared` for one that ended. `storage_errors.json` keeps the last 32
failing operations for 7 days; `status` lists them.

## Usage resets

Claude and Codex sometimes offer a banked usage reset that expires if unused.
The gateway cannot see them, so record each one in the panel's Usage resets card
or with `add-reset TARGET TYPE EXPIRES [--note NOTE]`. TARGET is a Claude account
or an `openai-siwc` provider; TYPE is `5h`, `weekly` or `fable` (Claude only);
EXPIRES is ISO 8601 with an offset or `YYYY-MM-DD HH:MM` in the server's zone.

```sh
sudo claude-rotate-admin add-reset acct-1 weekly "2026-12-10 23:00" --note "from claude.ai"
sudo claude-rotate-admin resets
sudo claude-rotate-admin reset-applied a1b2c3d4e5f6    # after applying it in Claude or Codex
sudo claude-rotate-admin remove-reset a1b2c3d4e5f6
```

`add-reset`, `reset-applied` and `remove-reset` go to the running gateway over
loopback and ask for the panel PIN code, so they fail while the service is
stopped or before `set-panel-pin`. `resets` reads live status and falls back to
`usage_resets.json` when the gateway does not answer.

Marking a reset applied makes the gateway forget what it refilled and re-read the
account. `5h` clears the 5h reading; `weekly` the 7d reading and both families'
quota blocks, but not a block from the Fable 7d claim (record a separate `fable`
reset for that); `fable` the Fable 7d reading and the Fable block. Then it probes
the account. If the reset was not really applied, the next 429 brings the block
back. For a Codex provider it re-reads the plan usage, which needs the images
login; without it the figures update with the next answer.

Reminders go out as `reset_expiring`, at the minutes before expiry in
`alerts.reset_reminders` and once at expiry. ntfy priority is 5 within 10 minutes
of expiry, 4 otherwise. Sent reminders are recorded, so a restart does not repeat
them; after downtime only the latest due one is sent. If `alerts.webhook.events`
lists events, include `reset_expiring`; the panel and `add-reset` warn when
reminders have nowhere to go.

Records live in `usage_resets.json`; applied and expired ones are dropped after
30 days. The writes are `POST /rotate/resets` (`{"target", "type", "expires_at"}`
in Unix seconds, optional `"note"`), `POST /rotate/resets/applied` and
`POST /rotate/resets/delete` (`{"id", "confirm": true}`). Each is audited as a
record with an `admin` field, which usage figures skip.

## OpenAI-compatible endpoint

`POST /v1/chat/completions` takes OpenAI-format chat requests, streaming
included, and serves them from the rotated Claude accounts:

```sh
curl https://HOST/v1/chat/completions -H "Authorization: Bearer DEVICE-KEY" \
  -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-5","max_tokens":256,"messages":[{"role":"user","content":"hello"}]}'
```

Text only: tool use gets 400. `max_tokens`/`max_completion_tokens` must be
positive JSON integers. When the family is exhausted it returns 503 with
`Retry-After`; a strict pin passes through its first 429. Responses carry
`x-rotate-account` and the upstream quota headers.

## Other providers

Each entry under `providers` gets its own path prefix; the bare root stays the
Claude accounts.

```json
"providers": {
  "openrouter": {"kind": "static-bearer", "upstream": "https://openrouter.ai/api",
                 "token_file": "tokens/openrouter.token"}
}
```

- `static-bearer`: requests under the prefix go to `upstream` (a base URL without
  user info, query or fragment) with `Authorization: Bearer <token_file content>`
  in place of the device key. The token file sits with the account tokens.
- `prefix` defaults to `/<name>`. It is one path segment; `/v1`, `/api`,
  `/rotate`, `/docs`, `/redoc` and `/anthropic` are refused.

Under a prefix, every method is forwarded with the same limits, admission and
header hygiene as the Claude passthrough (what is dropped: [SECURITY.md](SECURITY.md#other-providers)).
Nothing is paced or rotated; a 429 goes back to the client. Answers are relayed
as they arrive unless the upstream gives a length, in which case they are
buffered up to `max_response_bytes`. Usage from Responses, Chat Completions and
Anthropic-format answers is audited with a `provider` field and counted per
device.

## ChatGPT and Codex

An `openai-siwc` provider holds one Sign in with ChatGPT credential and uses the
ChatGPT plan ([OpenAI's flow](https://developers.openai.com/siwc/token-sharing-open-source)).
Setup is in the [README](README.md#codex). The credential lives at
`credentials/<name>.json` in the state directory and talks only to
`https://api.openai.com` and `https://auth.openai.com`, fixed in the code.
`status` shows the client and host ids; `siwc_login.py login --client-id ID
--host-id ID` signs in again to the same registration.

The access token lasts an hour. The gateway refreshes it 10 minutes before expiry
and not before `earliest_refresh_at`, one refresh at a time, writes the new
tokens to disk first (the previous file stays as `.prev`), and refreshes once on
a 401, replaying only with a new token. Such refreshes are made at most once
every 10 minutes. Failed refreshes back off from 30 s to 5 minutes. A refused
refresh (`invalid_grant`, `invalid_client`, `refresh_token_reused`, `_expired`,
`_invalidated`) or a 200 without usable tokens takes the provider down until a
new credential is installed; the refusal is noted in the file, so a restart stays
down. When a refresh answer is lost, the gateway notes it, backs off and sends the
same refresh token once more; if OpenAI had rotated it, that try is refused as
reused and the provider goes down.

`weight` sizes the provider's band in the panel's weekly chart: its weekly
capacity in Max units (a Claude Max account is 1, an Ultra account 2). It is a
positive number, default 1. OpenAI and Anthropic publish no common unit, so the
value for a ChatGPT plan is an estimate. For ChatGPT Pro $100, public
measurements in December 2026 put a full week at roughly 0.3-0.45 of an Ultra
week, so 0.6-0.9; start at 0.8. `claude-rotate-admin quota-rate` gives your own
ratio. The panel demo uses 0.9:

```json
"providers": {"openai": {"kind": "openai-siwc", "weight": 0.9}}
```

Provider states in `status` and `/rotate/status`: `ok`; `unavailable` when the
access token expired and no refresh can be made yet; `down` after a refusal or
without a credential (503 with the reason). `unsaved` (`NOT ON DISK` in `status`)
means the credential in memory could not be written: the access token keeps
serving, no refresh is made until the save works (retried every minute), and a
restart before then needs a new sign-in. Fix the disk and do not restart until
the flag is gone. A crash between a refresh answer and the file rename also needs
a new sign-in.

### Codex settings

Codex sends `POST /openai/v1/responses` with `store: false` and `stream: true`,
which the plan route requires. `model_catalog_url` makes Codex fetch
`/openai/v1/models` through the gateway; without it, Codex (0.169.0) has no
catalog for its own providers and runs unknown models with a generic prompt,
no `apply_patch` and a default context window. `model_catalog_json = "<file>"`
uses a saved copy instead. Codex shows no plan usage in `/status` in this mode.
The route refuses some request fields and tools (`max_output_tokens`,
`temperature`, image generation, file search, hosted MCP, `tool_search`); those
errors pass through. An operation the route does not allow at all gets OpenAI's
401 `rejected_by_hardened_oauth_boundary`, relayed without a refresh.

### Context window variants

The catalog keeps `gpt-6.2-astra` and `gpt-6.2-sol` and adds two variants of each
when the base is in the upstream catalog:

| Slug | Catalog window | Usable at 95% |
| --- | ---: | ---: |
| `gpt-6.2-astra-600k`, `gpt-6.2-sol-600k` | 632,000, capped at the base maximum | 600,400 |
| `gpt-6.2-astra-828k`, `gpt-6.2-sol-828k` | the base maximum (872,000 today) | 828,400 |

`model_variants` on the provider replaces these; `[]` disables them:

```json
"model_variants": [
  {"slug": "gpt-6.2-astra-512k", "base": "gpt-6.2-astra",
   "context_window": 540000, "display_suffix": " (512k)"}
]
```

`context_window` is a positive integer capped at the base's
`max_context_window`, or `"max"`. `display_suffix` is appended to the base's
display name. When two variants give the same window, the first is advertised. In
JSON request bodies the gateway replaces the variant slug with the base and keeps
every other byte; gzip and deflate bodies are decoded for this, other encodings
are forwarded as is. A body nested too deep to parse gets 413. Bodies over
64 KiB are parsed one at a time; a parse costs two to three times the body in
memory, up to about 20 times for a body of empty arrays. The audit records
`model` and `model_variant`, totals group by base, and `/rotate/stats` gives the
device's `last_model_variant`. If upstream starts listing a configured slug, the
slug is left to upstream until upstream catalogs have omitted it for 7 days.

To check a variant, run `codex exec --json --skip-git-repo-check -m
gpt-6.2-astra-600k "Reply with ok."` and look for `"model_context_window":600400`
in that thread's rollout file under `~/.codex/sessions/`. A client
`model_context_window` setting overrides every catalog window.

On the Debian unit's 4 MiB request limit, a request near the `-828k` window can
be too large: 828,400 tokens at 6 bytes each is about 4.74 MiB. Raise
`CLAUDE_ROTATE_MAX_REQUEST_BYTES` ([overrides](deploy/README.md#resource-overrides))
to the largest body your workload sends.

### Image generation and web search

The plan route refuses images. Codex's `image_gen` tool is one request to
`<base_url>/images/generations` or `/images/edits`. With `"images": true` on the
provider, the gateway sends those, and Codex's web search (`POST /alpha/search`),
to `https://chatgpt.com/backend-api/codex` with a Codex ChatGPT login it holds,
billed to the same plan. These are private endpoints; read
[SECURITY.md](SECURITY.md#other-providers) first.

```sh
# laptop: a login used for nothing else
d=$(mktemp -d); CODEX_HOME=$d codex login; scp $d/auth.json server:; rm -r $d
# server
sudo claude-rotate-admin install-credential openai --images --file auth.json; rm auth.json
```

Do not run `codex logout` in that directory: it revokes the login. Add
`"images": true` to the provider and `activate`. In each Codex that should use
them, add to the provider block in `config.toml`:

```toml
http_headers = { "x-openai-actor-authorization" = "claude-rotate" }
```

Codex offers its image and web search tools to its own providers only with that
header (any value; the gateway strips it). `web_search = "disabled"` at the top
level of `config.toml` keeps a Codex off the web.

The login's access token lasts 10 days and is refreshed like the provider's
credential; a refused refresh takes only images and search down. Image requests
get 503 while the login is missing or down, and 429 when 2 run and 8 wait
(`max_concurrent_images`). Codex resends each generated image with every later
request in its thread, so under such a provider a body may reach
`max_image_request_bytes`, and bodies above `max_request_bytes` share
`max_image_bytes_in_flight` (503 with `Retry-After` beyond it, decided from the
`Content-Length` before the body is read, audited with
`refused: "large requests in flight"`; a body of undeclared length reserves
`max_image_request_bytes` until it is read). An upload holding such a share that
sends nothing for 30 seconds gets 408, audited as `refused: "request body stalled"`.
A `Content-Length` above the limit gets 413 without the body being read, and a
body with more than 4,096 members in one object or array gets 413 when the
provider maps model variants. Search uses `max_request_bytes`;
its replies are buffered up to 4 MiB or `max_response_bytes`, whichever is lower,
and audited as `route: "codex-search"` without the query or results. Image
answers are audited as `route: "codex-images"` with duration and bytes. To turn it
off, remove `"images": true` and `activate`; to end the login, delete
`credentials/<provider>.codex.json` and its `.prev` and revoke the session in
ChatGPT's settings.

### OpenAI quota

The gateway keeps the plan's latest figures per limit, shown in `/rotate/status`
(`quotas`), the panel's OpenAI cards and `status`, cached in
`provider_quotas.json`. Image answers carry the `imagegen_premium` limit (24-hour
window). Model use (`codex`, 5-hour and weekly windows) is not in the plan route's
answers, so with an images login the gateway reads it every 5 minutes from
`https://chatgpt.com/backend-api/wham/usage`, without a model call. Whether plan
route requests count against that `codex` limit is not documented; watch the
weekly figure move with Codex traffic before relying on it. Up to 16 series per
provider are kept in `provider_quota_history.json` for 31 days: the latest reading
per UTC five-minute bucket for the last 14 days, one per 30 minutes before that,
saved during maintenance and on shutdown. Older readings move to the
[history archive](#history-archive). `/rotate/quota-history` serves the
same; a 30-day demo history of the 5-hour and weekly Codex windows is about
345 KB (290 KB with 14 days kept, 620 KB for 31 days unthinned). The panel asks
both endpoints for its chart range plus a day (`?days=N`).

### History archive

History that leaves the 31-day live window is kept, compressed, in `history/` in
the state directory (`0700`, files `0600`, owned by the service user): one gzip
JSON-lines file per kind and UTC day, `weekly-YYYY-MM-DD.jsonl.gz` for the
samples of `usage_history.json` and `quota-YYYY-MM-DD.jsonl.gz` for the
`provider_quota_history.json` readings (`[provider, limit, minutes, reading]`).
The live files keep history from the start of the UTC day 31 days back; once a
day, at the first maintenance after midnight UTC, the day before that moves to
the archive. The day file is written first and renamed into place, then the live
file; a crash in between leaves the day in both, and it reads back once. If the
archive cannot be written (`history_archive` or `quota_history_archive` in
`storage_errors`), or a request is reading it, the history stays in the live
files until the next maintenance can. Readings the live file cannot keep go to
the archive too: those of a provider removed from the configuration (at the
first save after startup) and series beyond the 16 kept per provider.

Nothing reads the archive at startup or for a request of 31 days or less. A
request for more (`?days=N` up to 365 on `/rotate/status` and
`/rotate/quota-history`) reads the day files it needs in a thread of its own, keeps
the latest reading per series every 30 minutes, coarser beyond about 31 days of
archive so a year is about 1,500 points per series (300 KB for three OpenAI
series), and caches the result until the next archive write. A damaged file
gives what still reads (lines that are not JSON, or a truncated end, are
skipped) and counts as `history_archive_damaged` in `storage_errors`; when its
day is written again, that content is kept and the file itself set aside with a
`.damaged` suffix. A file that cannot be read (an I/O error) is skipped the same
way but not cached, so the next request tries again.

A month of the demo data (two Claude accounts; one OpenAI provider with three
series) is 30 KB of weekly files and 33 KB of quota files, about 240 KB on disk
with 4 KB blocks: about 3 MB a year. Files are kept until deleted. Deleting old
files is safe at any time: the chart then starts later, and `history_from`
follows after the next archive write or restart.

## API key sets

A device can be pinned to a set of paid API keys per provider path. It still
authenticates to the gateway with its device key.

```sh
sudo claude-rotate-admin add-api-key claude-paid claude-1 --provider anthropic
sudo claude-rotate-admin add-api-key claude-paid claude-2
sudo claude-rotate-admin pin-api-key-set laptop claude-paid

sudo claude-rotate-admin add-api-key router-paid router-1 --provider openrouter
sudo claude-rotate-admin grant laptop openrouter
sudo claude-rotate-admin pin-api-key-set laptop router-paid
```

| Grant | Client base URL | Upstream |
| --- | --- | --- |
| `anthropic` | `https://HOST` | `https://api.anthropic.com` with `x-api-key` and `anthropic-version` |
| `openai` | `https://HOST/openai/v1` | `https://api.openai.com` with Bearer auth |
| `openrouter` | `https://HOST/openrouter/v1` | `https://openrouter.ai/api`, or the set's `--upstream`, with Bearer auth |
| another name | `https://HOST/NAME/v1` | the set's `--upstream` (OpenAI-compatible) with Bearer auth |

The upstream is the URL before `/v1`: a client on `https://HOST/NAME/v1/chat/completions`
reaches `UPSTREAM/v1/chat/completions`. A URL given with a new set loses a trailing
`/v1`; a stored one is used as it is. Sets on one provider path share an upstream: a
new set there without `--upstream`, or with the same URL, takes the one stored there
as it is. `add-api-key` prints the provider and URL of a set it creates. A set on `anthropic`, `openai` or `openrouter`
needs no `--upstream` and stores none; that provider's URL given anyway is accepted
and not stored. `anthropic` and `openai` take no other URL: for another endpoint,
such as a proxy, give the set a provider name of its own (for example
`--provider myproxy --upstream https://proxy.example`). An `openrouter` set may take
another URL from the command line, such as `https://eu.openrouter.ai/api`; billing
from OpenRouter's reported cost applies on `openrouter.ai` and `eu.openrouter.ai`.
The panel adds `openrouter` sets on the default URL only.

`add-api-key` reads the key from a hidden prompt, stdin or `--token-file` (through
the running gateway, the panel PIN code comes first, then the key); the same set
and key name replaces it, a new name is appended. The panel's API keys card does
the same and can place a key at any position: pick a set, or New set with its name
and provider (Anthropic, OpenAI, OpenRouter, or Other with a provider name and an
OpenAI-compatible base URL before `/v1`). The URL field shows the fixed URL of a known provider
and an existing set's provider and URL, read-only. `access.json` holds only the ordered
names in `api_key_sets.SET.keys` and each device's `api_key_pins`. Key names are
unique across sets, and sets for one provider path share an upstream. Each key is
`/var/lib/claude-rotate/api-keys/api-key.KEY.token` (before migration
`/etc/claude-rotate/tokens/api-key.KEY.token`), owned by the service with mode
`0600`; a key file that is empty, has another owner or mode, or is linked to
another key or credential is skipped and its set reported degraded, or down with
no key left.

A pinned request starts with the first key. A 401, 402 or 429 replays it with the
next key, POST included, and the last answer goes to the client. Echoes of a key
in error headers or bodies are masked, including partly hidden forms like
`sk-AbCd...wxyz`. Pinned requests bypass subscription routing, pacing and model
variants. The `openai` API path can share the prefix of an `openai-siwc`
provider; unpinned devices keep using the plan. A prefix with only API key sets
needs a pin. For Claude Code through OpenRouter, use `https://HOST/openrouter`
with `ANTHROPIC_AUTH_TOKEN` set to the device key (covered by mocked tests only).

Remove in this order: `unpin-api-key-set`, `revoke`, `remove-api-key`. The last
key of a set can go once its pins are gone. The service still needs a Claude
account to start.

The panel and `/rotate/stats` show paid use by key and device (24 h, and 7 and
30 days from a daily ledger), outside the subscription totals. The list price
uses the requested model and `prices_per_mtok`. For OpenRouter the billed column
is the reported `usage.cost`; for Anthropic and OpenAI it is the list price.

## Quota rate and billing

### Billing

`billing` on an account or an `openai-siwc` provider is its plan over time:

```json
"plans": {"chatgpt-prolite": {"price": 50}},
"accounts": [{"name": "acct-1", "token_file": "tokens/acct-1.token",
              "billing": [{"from": "2026-09-14", "plan": "max"},
                          {"from": "2026-10-20", "plan": "ultra", "renews": true}]}],
"providers": {"openai": {"kind": "openai-siwc",
                         "billing": [{"from": "2026-11-01", "plan": "chatgpt-prolite"}]}}
```

The first `from` sets the monthly renewal day. Upgrades on claude.ai or
chatgpt.com usually start a new cycle and credit unused time: set `"renews":
true` then, so the shortened period is prorated, and leave it off when the
renewal date stays. Record a downgrade on the renewal date it takes effect. A
broken entry is ignored and shown as a panel alert. Built-in plans are `pro`
($20, weight 0.2), `max` ($100, 1) and `ultra` ($200, 2); `weight` is weekly quota
relative to Max and Claude plans need it. OpenAI plans need only a `price`, under
a name of their own; an OpenAI provider's capacity is its own `weight`. The Subscriptions card flags a configured OpenAI plan that
differs from the one ChatGPT reports.

### Prices

API-equivalent cost uses the built-in list prices in `pricing.py` (Claude from
the 2026-11-27 list; GPT Standard short-context rates from the 2026-11-19 and
2026-11-27 lists). `prices_per_mtok` changes or adds entries as `[input, output]`
or `[input, output, cached input]` USD per million tokens; the longest pattern in
the model ID wins. Without a cached price, cache reads cost 0.1x input. Claude
cache writes cost 1.25x input for 5 minutes and 2x for an hour; OpenAI 1.25x for
30 minutes and 2.5x for 12 hours; an unsplit count uses the short rate. Fast mode
doubles the covered models' rates; Haiku 5.5 uses its higher tier above 100,000
prompt tokens. A provider model with no price counts as $0. OpenAI requests above 272K
input tokens are understated (long-context rates). Image tokens and other media
charges are not covered.

### Quota rate

`claude-rotate-admin quota-rate [--days N] [--min-step POINTS] [--json]`
estimates the API-equivalent dollars and tokens behind one quota percentage
point, per limit. Readings form stretches: intervals between readings that end
once usage rose by the step (default 5 points); a drop or reported reset starts
a new segment. The audit's requests between a stretch's start and end give its
cost and tokens. A report covers the stretches that start in the last N days
(default 14, 1 to 365).

What is read: the audit log (the live file and the rotated files, compressed or
not), the weekly samples of `usage_history.json`, the OpenAI readings of
`provider_quota_history.json`, and the [history archive](#history-archive) for
samples older than 31 days (OpenAI readings older than 14 days are one per 30
minutes). Stretches that start before the oldest audit record have no requests
to price and are skipped.

The gateway keeps the stretches in `quota_rate_cache.json.gz` in the state
directory (`0600`) and reads each audit line once. Its worker thread runs 2
seconds after start, once a rebuild of `device_usage.json` (which reads the same
files) has finished, then every 10 minutes: it reads only the audit lines and
history samples written since the last run, folds those over 2 hours old into
the stretches and reports 14 days to the panel. It saves the file after a build
and then hourly, so a restart reads at most an hour of audit again. The last 2 hours
stay unfolded because a request is written when it completes, with the time its
headers arrived; a line written over 2 hours after its time (a stream that long)
is left out and counted (`audit.late` in `--json`). The first run builds the
cache from the audit files and history of the last 366 days, as does the first
run after a change of the effective price table (`prices_per_mtok` or the
built-in one), of the accounts or OpenAI providers, or of `PARSER_VERSION` in
`quota_rate.py`, which a release bumps when it changes what is read, folded or
stored. A build first reads the last 15 days and reports them, so the panel
leaves Computing… within seconds, then right away builds the whole cache. The
worker rests about as long as it reads (15 ms at a time), so a build takes about
twice its CPU time and the event loop keeps the GIL half of it. A damaged or partly written cache file, a rotated audit file
gone from among the ones read, or a live audit file replaced without a rotation
also rebuilds it. Rotated files removed from the old end (`audit_keep_days`)
keep the stretches read from them, but a later rebuild cannot recover those, so
with `audit_keep_days` set the history a report can reach shrinks to the
retention after a rebuild. Deleting the file is safe: the next run
rebuilds it. A failed save shows `quota_rate_cache` in `storage_errors`; the
report still updates.

The command answers from the gateway's cache when it was computed with the same
`prices_per_mtok`, accounts, providers, step and release and covers the N days
(built from that far back, or from the oldest audit record), adding the lines
written since in memory; it leaves the file alone. Otherwise, or with the cache
missing or damaged, it scans the audit files that reach into the N days and the
history since then, a line at a time, oldest first: about half a second of CPU
per day of audit at 3 MB a day on a desktop CPU, more on a small VPS. The two
can differ in the first segment of each limit: the cache started its reading
filter at its oldest reading, a scan at the oldest line it read, so the first
stretches until a reset or drop can start at other readings. The first output line says which; `--json` has it in
`computed_from`.

The summary shows each limit's latest use, Value ($/$) (API-equivalent dollars
at full use of the window per subscription dollar, which needs `billing`),
output tokens per point, dollars and time left, and the number of priced
intervals. Time left projects the last 24 h of readings to an exhaustion time
and compares it with the reset; readings older than 4 hours give a stale
projection. The general weekly fit estimates how much quota Fable uses per API
dollar relative to other models. The panel's Quota rates card shows the same
with default settings, computed in a worker thread after startup and every
10 minutes.

With `billing`, each stretch is valued against the plan in force at its end (a
plan change inside a stretch counts from the stretch's end). Value is the median
over stretches of each one's API-equivalent dollars per subscription dollar of
its plan; stretches before the first billing entry use the first plan. On the
weekly limits (7d, Fable 7d, an OpenAI 7-day window), cost and tokens per point,
dollars left and the Fable fit are in points of the current plan: a stretch on a
plan of weight w counts current weight / w times, so after an upgrade from Max
to Ultra a Max point counts as half an Ultra point. `weight` is weekly quota, so
the 5-hour and other limits are not scaled: their figures mix points of each
plan, and only their Value is matched to the plan. An OpenAI plan without a
`weight` is not scaled. When a series' stretches span plans, the details list
them.

Caveats: usage outside the gateway raises readings too; unobserved resets skew
estimates; whole-point readings, common on OpenAI, can leave too few intervals.
OpenAI series use Responses and Chat Completions requests; that Sign in with
ChatGPT traffic counts against the Codex limit is unconfirmed, and image requests
carry no token counts.

## Audit log and rate-limit headers

The audit log (`audit.jsonl`) has one JSON record per request, including
non-message answers. It rotates by size ([limits](#configuration)), analytics read
it incrementally, and the panel warns when totals are partial.

A full `audit.jsonl` is renamed `audit-STAMP.jsonl`, STAMP its rotation time in
UTC to the microsecond (`audit-20261203T040000.123456Z.jsonl`), so names sort in
time order. A thread then compresses it to `audit-STAMP.jsonl.gz` (`0600`): it
writes a temporary `.audit-STAMP.jsonl.gz.tmp`, syncs it, renames it into place
and only then removes the plain file. Readers take the `.gz` when both exist, so
a crash at any point loses nothing and counts nothing twice; the next start
finishes the job, and also renames the `audit.jsonl.N` copies of earlier
releases (from their modification times, order kept) and compresses them. A
failed compression keeps the plain file and shows `audit_compress` in
`storage_errors`. Nothing is deleted unless `audit_keep_days` is set, which
removes compressed files rotated before then. An 8 MiB file of typical records
(about 490 bytes each) compresses to about 0.93 MiB at gzip level 6; at 3 MB a
day that is about 130 MB a year. A damaged `.gz` is skipped with a warning by every reader: the
`quota-rate` scan, `ratelimits` (which scans the newest 32 MiB, uncompressed)
and the rebuild of `device_usage.json`. Fields of note:

- `rate_limits`: upstream 429s, retried ones included, with arrival time,
  account, verdict, `Retry-After`, rate-limit headers and error type; the first
  nine and the latest are kept, the rest counted in `rate_limits_omitted`.
- `util` and `util_at`: the last answer's utilization per claim and when it
  arrived.
- `ratelimit`: raw `anthropic-ratelimit-*` headers for Fable answers and for
  answers whose claim set changed; stripped with `ratelimit_truncated` if the
  record would be too large.
- `provider`, `model_variant`, `route`, `upstream_error`, `refresh_after_401` on
  provider requests; `api_key` and costs on pinned requests.

`claude-rotate-admin ratelimits` shows the latest headers per account and model
(16 models per account, idle probes included) and the last 5 upstream 429s
(`--last N`, up to 100). The table is saved in `ratelimit_headers.json` every
minute and on shutdown, so it works offline. Run it after a Fable-only 429 to
see which claim Anthropic reported.

## Backups

Back up `/etc/claude-rotate` (config and tokens) and, from the state directory,
`access.json` and `api-keys/` (devices, their keys and the API keys) as secrets.
Restored `access.json` and API key files must again be owned by the service user
with mode `0600`.

Do not count on a copy of `credentials/`: the ChatGPT and Codex refresh tokens
rotate at every refresh, so a restored copy holds a spent token. After a restore,
sign in again and `install-credential`. A copy taken with the service stopped,
for a host move, works until the new host first refreshes it; never start the
old host again.

The rest of the state directory is rebuildable. `state.json` comes back from
upstream answers, minus the events history. `device_usage.json` is rebuilt from
the audit logs (in a thread when they are large; see [the panel](#the-panel)),
losing all-time totals, billing-period use and the paid API ledger older than
the oldest log. `usage_history.json`, `provider_quotas.json` and
`provider_quota_history.json` only feed charts and meters. `quota_rate_cache.json.gz`
is rebuilt from the audit files and history when missing. `history/`, the
[history archive](#history-archive), holds the chart's history older than 31
days and is not rebuildable: copy it if you want to keep that history. The
same goes for the compressed audit files in `/var/log/claude-rotate`
(`audit-*.jsonl.gz`): they hold every request since the install and rebuild
`device_usage.json`.

## Troubleshooting

- 401 with `claude-rotate: unknown device key`: the device key is not in
  `devices`. Check it or issue a new one.
- 401 from Anthropic: the client must send `anthropic-beta: oauth-2025-04-20`
  (Claude Code does). Otherwise the token may be expired or revoked; the panel
  and `status` show Token rejected. Renew it with `add-token`.
- A request hangs: the family is blocked on every account and `hold_max_s` is
  set. Look for a `hold` in `recent_events`; set `hold_max_s` to 0 to fail fast.
- Config edits do nothing: run `claude-rotate-admin activate`.
- The VS Code extension uses the same `ANTHROPIC_BASE_URL` and
  `CLAUDE_CODE_OAUTH_TOKEN`; start VS Code from a shell that has them.
- Zlib or Brotli errors on the client: the gateway forces `accept-encoding:
  identity` upstream and drops `content-encoding`; a change to that broke it.
- Clients get 502 from Tailscale Serve and the journal shows `Watchdog timeout`
  then a restart: the event loop stalled for 45 seconds and systemd killed the
  gateway. After 20 seconds of stall the gateway writes every thread's stack to
  the journal, and again every 20 seconds while the stall lasts: a
  `Timeout (0:00:20)!` line followed by one `Thread 0x... (most recent call first):`
  block per thread, innermost call first. A second dump with the same stack
  means the loop is stuck there; a different one means it is crawling. The
  stacks hold file names, line numbers and function names, no request data or
  credentials. Send the maintainer the journal from a minute before the timeout
  to the restart, for example
  `journalctl -u claude-rotate --since 23:41 --until 23:43`.
  `CLAUDE_ROTATE_STALL_DUMP_S` in a drop-in changes the 20 seconds (at least 1,
  and below `WatchdogSec` or no dump shows); 0 turns the dump off. Outside
  systemd's watchdog nothing is armed. Send as well, before any restart, the
  service's memory counters, each line prefixed with its file name:

  ```
  grep . /sys/fs/cgroup/system.slice/claude-rotate.service/memory.{peak,events,pressure}
  ```

  A growing `high` count in `memory.events` and a large `full` total in
  `memory.pressure` mean the service sat above `MemoryHigh` and the kernel held
  it back. The stack then shows wherever the gateway happened to allocate (a
  socket read, a body being collected), not a code path that loops.

## Development

`python3 tests/run_all.py` runs the offline suite against a mocked upstream.
`rotator.py` is the Claude side, the panel and the alerts; `providers.py` the other
providers; `siwc_login.py` the sign-in helper; `phase0_proxy.py` a loopback-only
logging passthrough for checking header behavior, not part of the service.
Keep these working: forward client headers untouched except `Authorization`;
force `accept-encoding: identity` and drop `content-encoding`; read quota from
`anthropic-ratelimit-unified-<claim>-*`; parse SSE `usage` while streaming chunks
through untouched.

`tests/load_images.py` is a load test outside the suite: Codex clients (4 by
default) generating images back to back through a gateway run with the Debian
unit's environment, pinned to CPU 0, in a user scope with the unit's memory
limits when `systemd-run --user --scope` works, against a fake TLS upstream on
127.0.0.1 (no real endpoint is reachable from the gateway it starts). It runs for
`--duration` seconds (300 by default) and prints the event loop's worst lag,
probe latencies, the longest gap between watchdog pings, peak RSS, the cgroup's
memory counters, CPU time and every answer's status; `--root` runs another
checkout, `--help` lists the load settings. Run it with the venv's python, on
Linux with `taskset` and `openssl`; the memory scope needs a user systemd manager
with the memory controller delegated, and the report says when the limits did
not apply.
