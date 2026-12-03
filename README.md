# claude-rotate

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

A self-hosted gateway for coding agents. It runs on a Debian box behind
Tailscale, holds your Claude subscriptions and rotates between them, so every
device and agent draws from the pool through one revocable device key. The same
gateway serves ChatGPT plan usage to Codex through Sign in with ChatGPT, and can
pin a device to paid Anthropic, OpenAI or OpenRouter API keys instead.

One Python process, one `config.json`, JSON state files, no database.

> Terms of service. Rotating Claude subscriptions you own and pay for, to keep
> working past one account's limit, is a gray area under Anthropic's consumer
> terms. Each account's limits still apply. Do not use it to share or resell
> subscription access; use the API for shared or commercial work. Your risk.

## How it works

```mermaid
flowchart LR
  subgraph clients["Devices, each with its own device key"]
    cc["Claude Code"]
    cx["Codex"]
    oc["Other OpenAI-compatible clients"]
  end
  subgraph box["Debian box on the tailnet"]
    gw["claude-rotate<br/>127.0.0.1:8484<br/>behind Tailscale Serve"]
    files[("config.json, tokens/<br/>state.json, audit.jsonl")]
  end
  cc -->|HTTPS over Tailscale| gw
  cx -->|HTTPS over Tailscale| gw
  oc -->|HTTPS over Tailscale| gw
  gw -->|rotated setup-tokens or API keys| anth["Anthropic API"]
  gw -->|Sign in with ChatGPT login or API keys| oai["OpenAI and ChatGPT backend"]
  gw -->|API keys| other["OpenRouter and other<br/>OpenAI-compatible endpoints"]
  gw --- files
  gw -->|webhook| ntfy["ntfy, phone"]
```

For each Claude request the gateway maps the device key to a device, picks an
account, swaps in that account's `claude setup-token` token and forwards the
request unchanged. Anthropic's answers carry exact quota readings
(`anthropic-ratelimit-unified-*` headers), so the gateway switches on measured
use rather than on guesses: it spends the account whose weekly quota resets
soonest, moves on at a threshold or on a quota 429, paces burst 429s on the
same account, and records usage per device and model.

## Features

- Rotation across Claude subscriptions, with priority tiers, benched accounts
  and a separate route for Fable models. [Routing](OPERATIONS.md#routing)
- Device keys: devices never hold an account token; revoke one device without
  touching the others. [Accounts and devices](OPERATIONS.md#accounts-and-devices)
- Device pins to one Claude account, strict or with fallback.
  [Device pins](OPERATIONS.md#device-pins)
- Paid API key sets for Anthropic, OpenAI, OpenRouter or any OpenAI-compatible
  endpoint, tried in order on 401, 402 and 429. [API key sets](OPERATIONS.md#api-key-sets)
- ChatGPT plan usage for Codex through Sign in with ChatGPT, with larger
  context-window model variants, image generation and web search.
  [ChatGPT and Codex](OPERATIONS.md#chatgpt-and-codex)
- Other upstreams behind a static bearer token, each under its own path.
  [Other providers](OPERATIONS.md#other-providers)
- An OpenAI-format `/v1/chat/completions` endpoint on the Claude pool, text
  only. [OpenAI-compatible endpoint](OPERATIONS.md#openai-compatible-endpoint)
- A web panel with quota meters, a weekly quota chart, usage and API-equivalent
  cost per device and model. [The panel](#the-panel)
- Runway: minutes of quota left at the current burn, for orchestrators that
  start agents. [Runway](OPERATIONS.md#runway)
- Webhook alerts to ntfy or any JSON endpoint. [Phone alerts](#phone-alerts)
- Reminders before a banked usage reset expires. [Usage resets](OPERATIONS.md#usage-resets)
- Value per subscription dollar from quota readings and list prices.
  [Quota rate and billing](OPERATIONS.md#quota-rate-and-billing)
- A hardened systemd service with immutable releases and rollback.
  [Debian service](deploy/README.md)

## Quick start

You need a Debian 12 host with Tailscale, and a machine with a browser for the
sign-ins. Full details: [deploy/README.md](deploy/README.md).

### Server

```sh
git clone <this repo> && cd claude-rotate
sudo ./install.sh                                  # stays stopped until it has an account and a device
sudo tailscale serve --bg http://127.0.0.1:8484    # HTTPS on the tailnet only
sudo claude-rotate-admin set-url https://HOST.TAILNET.ts.net
```

### Claude accounts

For each subscription, run `claude setup-token` and finish the browser sign-in
as that account (one browser profile per account works). It prints a token
valid for about a year and stores it nowhere. Paste it into:

```sh
sudo claude-rotate-admin add-token acct-1
sudo claude-rotate-admin add-token acct-2
```

### Devices

```sh
sudo claude-rotate-admin add-user alice-laptop     # first device: starts the service
sudo claude-rotate-admin set-panel-pin             # needed for any change from the panel
```

`add-user` prints the lines for that device's shell profile and its panel link:

```sh
export ANTHROPIC_BASE_URL=https://HOST.TAILNET.ts.net
export CLAUDE_CODE_OAUTH_TOKEN=dev-alice-laptop-0123abcd...
```

Then run `claude` as usual. The key is a bearer credential for that one device.
See [ONBOARDING.md](ONBOARDING.md) for handing keys to other people.

### Codex

Add the provider with `sudoedit /etc/claude-rotate/config.json`, then run
`sudo claude-rotate-admin activate`:

```json
"providers": {"openai": {"kind": "openai-siwc"}}
```

Sign in on the machine with a browser, move the credential to the server, and
give the device access:

```sh
python3 siwc_login.py login       # writes ~/.config/claude-rotate/openai.credential.json
scp ~/.config/claude-rotate/openai.credential.json server:
rm ~/.config/claude-rotate/openai.credential.json*
# on the server
sudo claude-rotate-admin install-credential openai --file openai.credential.json
rm openai.credential.json
sudo claude-rotate-admin grant alice-laptop openai
```

The gateway must be the only holder of that credential: any other copy that
refreshes it kills it for both. In `~/.codex/config.toml`:

```toml
model_provider = "gateway"

[model_providers.gateway]
name = "claude-rotate"
base_url = "https://HOST.TAILNET.ts.net/openai/v1"
wire_api = "responses"
env_key = "CLAUDE_ROTATE_KEY"        # export CLAUDE_ROTATE_KEY=<device key>
requires_openai_auth = false
supports_websockets = false
model_catalog_url = "https://HOST.TAILNET.ts.net/openai/v1/models"
```

Images and web search need a second login; see
[Image generation and web search](OPERATIONS.md#image-generation-and-web-search).

## The panel

Open `https://HOST.TAILNET.ts.net/rotate/panel?key=DEVICE-KEY`, or set
`panel_tailnet` to open it without a key from the tailnet
([SECURITY.md](SECURITY.md)). It shows when the general weekly quota runs out,
a meter per account and quota window, and one "Weekly quota" chart with a band
per provider: each OpenAI (Codex) provider in blue at the bottom, Anthropic in red
above, each band as tall as that provider's weekly capacity in Claude Max weeks
(two Ultra accounts are 4, an OpenAI provider its configured `weight`). Inside
its band a line shows the share of the provider's own limit used, from 0 to
100%, with a projection and a sentence per provider above the chart that says
when the quota runs out. Red hatching marks time, past or projected, when every
Anthropic account is at its limit, and blue hatching when an OpenAI provider is
at 100%. The legend names the lines; each line ends in a dot with its percentage.
A switch picks 3, 7, 14 or 30 days back (7 by default, 3 on a phone, remembered
by the browser); the chart never scrolls sideways. Tap for values, or switch to a
table. The OpenAI cards keep their quota meters; the images meter shows only
above 5% used. The (i) button next to a section title explains it. Below
come quota rates, subscriptions
with their billing periods, devices with their pins, usage and API-equivalent
cost by device, model and API key, recent switches, and the usage resets card
at the bottom. Switching accounts, editing a device pin and recording a usage
reset all need the panel PIN code, which unlocks changes for 5 minutes. Details:
[The panel](OPERATIONS.md#the-panel).

![The panel on a desktop: weekly quota headline, account meters and the weekly quota chart](screenshots/panel.png)

![The panel on a phone](screenshots/panel-phone.png)

## Phone alerts

The gateway posts to a webhook when a model family runs out on every account,
a token or provider fails, storage fails, runway runs low or a usage reset is
about to expire. For ntfy, add to `/etc/claude-rotate/config.json` and run
`sudo claude-rotate-admin activate`:

```json
"alerts": {
  "webhook": {"url": "https://ntfy.sh/claude-rotate-PICK-A-LONG-RANDOM-TOPIC", "format": "ntfy"}
}
```

The URL cannot carry credentials, so on a public ntfy server the topic name is
the secret; or run your own ntfy server. On Android, turn on instant delivery
for the subscription in the ntfy app. It keeps a foreground service connected;
without it, notifications can arrive late. Event list and delivery rules:
[Alerts](OPERATIONS.md#alerts).

## Limits

- One process, one host. Do not run several uvicorn workers; state lives in
  that process.
- Config changes need a restart (`claude-rotate-admin` does it for you). There
  is no hot reload.
- Claude quota readings come from undocumented `anthropic-ratelimit-unified-*`
  headers. If Anthropic changes them, rotation falls back to reacting to 429s.
- A switch moves traffic to an account whose prompt cache is cold.
- Setup tokens last about a year and are renewed by hand. A dead token shows
  as "Token rejected" and raises the `auth_failed` alert.
- Every device with Claude access shares the same pool. There are no per-device
  quotas or tenant isolation; give keys to people and agents you trust.
- The gateway speaks plain HTTP on loopback. Privacy on the wire comes from
  Tailscale (or another private transport).
- Whether Sign in with ChatGPT traffic counts against the Codex weekly limit is
  not documented by OpenAI. Images and web search use private ChatGPT
  endpoints; read [SECURITY.md](SECURITY.md) first.
- API-equivalent cost is an estimate at list prices, not a bill.

## Documentation

| Document | For |
| --- | --- |
| [OPERATIONS.md](OPERATIONS.md) | Admin commands, config keys, routing, pins, panel, alerts, usage resets, providers, API keys, quota rate |
| [deploy/README.md](deploy/README.md) | Debian install, file layout and permissions, limits, upgrade and rollback, tailnet access, other hosts |
| [SECURITY.md](SECURITY.md) | Trust model, credentials, what each provider route exposes |
| [ONBOARDING.md](ONBOARDING.md) | Giving a device key to a team member |

## Licence

[MIT](LICENSE) © 2026 John Doxaras. Use it only with accounts you own and pay
for, at your own risk.
