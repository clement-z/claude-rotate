# Security

The gateway holds every account credential and lends the pool to every
registered device. It is built for a trusted private deployment: no tenant
isolation, no per-device quota, no administrator role. Any key with the
`anthropic` grant can use all Claude accounts and view the panel; changing
routing from the panel also needs the panel PIN code.

There is no administrator identity either (backlog CR-033). Whoever holds a key
with the `anthropic` grant, or reaches the panel as a tailnet user with
`panel_tailnet`, and knows the panel PIN code can add and revoke devices, change
grants and pins, add and remove API keys and restart the gateway. A new device
key from the panel can reach every provider, so the PIN code guards every
credential the gateway holds: keep it to the people who administer the host.
With `panel_tailnet`, the gateway trusts `Tailscale-User-Login` from any loopback
client (CR-028), so any process on the server, or anything that tunnels to the
port, that knows the PIN code can add a device without a device key. The panel
never revokes the key or `anthropic` grant of the device it runs as, nor that
grant from the last device holding it; root's `claude-rotate-admin` can.

## Network

Keep `bind` at `127.0.0.1` and publish with Tailscale Serve
(`tailscale serve --bg http://127.0.0.1:8484`), never Funnel. Restrict tailnet
access to the users and devices that need it. Binding to the server's Tailscale
IP also works; avoid `0.0.0.0` unless a firewall closes every other interface.
The gateway speaks plain HTTP, so the transport must be private.

`panel_tailnet: true` opens the panel and its JSON endpoints to any request that
carries `Tailscale-User-Login`. Serve sets that header for tailnet users (not
tagged devices, not Funnel) and strips client copies. The setting requires a
loopback bind, but the gateway trusts the header from anything that connects on
loopback: a process on the server, an SSH tunnel, or a Cloudflare Tunnel, which
passes a client-sent header through. Never enable it while anything other than
Tailscale Serve forwards to the port. The panel shows account and device names, the last 4 characters of device keys and
usage, never tokens or message content. Proxy routes always need a device key.

Panel writes (`/rotate/switch`, `/rotate/device-pin`, the usage reset writes,
`/rotate/access`, `/rotate/restart`) accept only `application/json`, refuse requests a browser marks cross-site
(`Sec-Fetch-Site`), and the panel forbids framing, so another page in a tailnet
user's browser cannot send a write or trick a click. Each write also needs an
unlock by the panel PIN code: an `HttpOnly`, `SameSite=Strict` cookie valid for
5 minutes, bound to the identity that entered the code and held in memory. The
code is stored as a salted PBKDF2-SHA256 hash and compared in constant time. 5
wrong codes from one identity within 15 minutes lock out that identity for 15
minutes; 20 from everyone together lock out everyone, so one user cannot lock
out the others with a few guesses. A restart clears lockouts. Revoking a device,
removing a grant or an API key, replacing a key's secret and restarting also
need `"confirm": true`. The panel asks before every one of its writes: adding a
device or an API key, each Access change (one dialog listing its steps), a
revocation, a removal and a restart. A refusal of the PIN code never blocks root:
`claude-rotate-admin` then writes the files and restarts, or does so at once with
`--offline`.
Answers and audit records name devices, sets and keys but carry no secret; the
one exception is the new key `add_device` returns once, which the panel shows
until dismissed and never stores.

## Host

Run the Debian unit ([deploy/README.md](deploy/README.md)): a dedicated
unprivileged user, root-owned code, config and tokens `0640 root:claude-rotate`
in `0750` directories, private `0700` state and log directories, no core dumps.
Device keys, grants, pins and API keys live in the state directory
(`access.json`, `api-keys/`, `0600`), writable by the service user so the panel
can change them; the account tokens and `config.json` stay read-only to it.
`migrate-access` leaves the pre-migration config and, after `--finish`, the API key
files in a root-only `/etc/claude-rotate/pre-access-TIME-ID/`; delete it once a
rollback to an older release is ruled out, since it keeps revoked keys. Until
`--finish`, `config.json` and `tokens/` still hold the devices and keys as copied:
a device revoked in between keeps a line there, which only an older release reads.
Give the host nothing else to do: a compromise of the process, its user or the
host exposes every credential at once. `setup.sh` keeps a standalone checkout's
config and tokens at `0600` in a `0700` directory; protect hand-made files the
same way. `phase0_proxy.py` is an unauthenticated loopback diagnostic; never run
it as a shared service.

## Credentials and requests

- Send device keys as `Authorization: Bearer`. A `?key=` in a panel link can end
  up in access logs and copied links; the panel drops it from the address bar and
  polls with headers. Private responses are `no-store` and `no-referrer`.
- Empty, duplicate and the example config's placeholder keys fail startup.
  Revoke a device with **Revoke** in the panel or `claude-rotate-admin
  remove-user`: through the running gateway the key is refused from its next
  request, without a restart. Requests already running are not cut.
- Toward Anthropic the passthrough removes local query keys, cookies, referrers
  and Tailscale and forwarding headers, and keeps no cookies between requests. It
  forwards other API headers and allows every path and method, except path
  segments that decode to `.` or `..` or hide a separator (400). A device key is
  permission to use the shared upstream identity.
- Body and buffered-response limits, the admission limit and the image limits
  are in [OPERATIONS.md](OPERATIONS.md#configuration). Waits poll for client
  disconnects every second; a network operation already running finishes or
  times out on its own.
- Tokens never appear in the audit log, status, alerts or error bodies; a refused
  refresh shows only the OAuth error code. Echoes of a paid API key in upstream
  errors are masked.

## Other providers

- A device key reaches only what its entry grants; anything else gets 403. Give an
  agent container a key with only what it needs. Only keys with the `anthropic`
  grant open the panel; with `panel_tailnet`, tailnet identity is a separate way in.
- Under a provider prefix the device key (`Authorization`, `x-api-key`, `?key=`),
  cookies and forwarding headers are dropped; the provider's own credential is
  the only one sent, and only to its upstream. Upstream `Set-Cookie` is dropped
  and upstream clients keep no cookies. Provider answers get
  `Content-Security-Policy: default-src 'none'; sandbox`, so provider HTML cannot
  run script on the gateway's origin.
- The upstream URL is built from the raw path and must stay under the configured
  base. For a static upstream under a base path, segments that would turn into a
  dot segment or separator after further decoding or `;` stripping are refused.
  That covers common re-readings, not all: if the bearer token is valid for other
  applications on the same origin, prefer an upstream at the root of its own
  origin. Static upstream URLs may not carry user info.
- The ChatGPT credential sits in `/var/lib/claude-rotate/credentials`, mode 0600
  and owned by the service, since every refresh rotates the refresh token and the
  service writes the replacement. `install-credential` writes it as the service
  user. The `.prev` copy is dead after the next refresh. The OpenAI origins are
  fixed in the code, so no configuration can send the refresh token elsewhere.
- One holder per ChatGPT credential: a second holder that refreshes kills it for
  both, so delete the copy on the sign-in machine. OpenAI documents this route for
  a user's own open-source or self-hosted tool and says nothing about a gateway
  serving several of one person's agents. To cut the gateway off, disconnect it
  in ChatGPT's settings.
- With `"images": true` the gateway also holds a Codex ChatGPT login
  (`credentials/<provider>.codex.json`) and uses it for image generation, web
  search (which forwards the conversation items Codex sends) and a read of plan
  usage every 5 minutes, all at `https://chatgpt.com/backend-api`, fixed in the
  code. These are private endpoints of the Codex CLI. OpenAI's Terms of Use
  (effective 2026-01-01) forbid circumventing rate limits or restrictions and
  programmatically extracting data or output, and this use can be read as either.
  An action against the account would also end the plan route for every device.
  The requests come from httpx on the server without Codex's cookies or version
  header; they do not pass as the Codex CLI.
- That login is broader than the Sign in with ChatGPT token: it reaches Codex
  cloud tasks and the account's connectors. The gateway keeps only its access and
  refresh tokens and account id. Deleting the file does not end the login; revoke
  it in ChatGPT's settings.
- The `x-openai-actor-authorization` header that turns on Codex's image tool is
  dropped before any upstream, on every path.

## Limits

A compromised authorized client can use all admitted capacity. SSE content and
response metadata from Anthropic are trusted. Storage failures are best effort:
requests continue from memory and audit records can be lost. Rotated audit
files and the journal need disk monitoring. `requirements.lock` pins the tested
Debian 12 / Python 3.11 versions without hashes; keep dependencies updated and
scan what is installed. Tests use dummy credentials and a mocked upstream.
