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

This registers device `maria-laptop` with a new key, restarts the service and
prints the block to send back: the export lines, any provider base URLs and the
panel link, built from `public_url` (set it once with `set-url`). Send it over a
private channel; the key is a bearer credential.

Revoke with `sudo claude-rotate-admin remove-user maria-laptop`. It takes effect
at once and restarts the gateway, which drops every device's open connections;
clients reconnect and retry. The panel's device list and `status` show each
device with its last-seen time.

On a standalone checkout, `./setup.sh onboard maria laptop` does the same.
`<username>-<machine>` names make the per-device panel tables per-person tables.
