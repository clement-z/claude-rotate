# Team onboarding

How a team member gets Claude Code (and optionally Codex) through claude-rotate.

## For team members

Send the admin your username and a name for the machine (`maria`, `laptop`),
one request per machine. Names are ASCII letters, digits, `_` or `-`, starting
with a letter or digit; `<username>-<machine>` must fit in 64 characters.

You get back two `export` lines and a panel link. Put the lines in your shell
profile, open a new terminal and run `claude`; no Anthropic login needed. For
Codex you also get a base URL to use with the same key.

The key belongs to that one machine. Do not share it, commit it or reuse it on
another machine; ask for another key. If the machine is lost or the key leaks,
tell the admin.

## For the admin

```sh
sudo claude-rotate-admin add-user maria-laptop
sudo claude-rotate-admin add-user maria-laptop --providers anthropic,openai   # with Codex
```

This registers device `maria-laptop` with a new key (live at once through the
running gateway after the panel PIN code, or with a restart otherwise) and prints
the block to send back; the panel's **Add device** does the same: the export lines, any provider base URLs and the
panel link, built from `public_url` (set it once with `set-url`). Send it over a
private channel; the key is a bearer credential.

Revoke with **Revoke** on the device in the panel, or `sudo claude-rotate-admin
remove-user maria-laptop`. With the service running and a panel PIN code set,
both take effect at the device's next request without a restart, and other
devices keep their connections. Without a PIN code, or with `--offline`, the
command restarts the gateway, which drops every device's open connections; clients
reconnect and retry. The panel's device list and `status` show each
device with its last-seen time.

On a standalone checkout, `./setup.sh onboard maria laptop` does the same.
`<username>-<machine>` names make the per-device panel tables per-person tables.
