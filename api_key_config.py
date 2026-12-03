"""Shared API-key set and device-pin validation for the gateway and admin CLI."""
import copy
import json
import re
import secrets
import shlex
import stat
from collections import Counter
from pathlib import PurePath
from urllib.parse import urlsplit

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PROVIDER = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# Known providers' upstreams. A set on one stores none. Anthropic and OpenAI take no other
# URL. An openrouter set may store another (an EU endpoint, a proxy), used as stored, as
# before this was a default. An upstream is the URL before /v1 (clients use .../NAME/v1):
# a URL given with a new set loses a trailing /v1; a stored one is used as it is.
API_ORIGINS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
               "openrouter": "https://openrouter.ai/api"}
FIXED_ORIGINS = {"anthropic", "openai"}
RESERVED = {"v1", "api", "rotate", "docs", "redoc"}


class ConfigError(ValueError):
    pass


def token_name(key: str) -> str:
    return f"api-key.{key}.token"


def is_token_name(filename: str) -> bool:
    return (filename.startswith("api-key.") and filename.endswith(".token")
            and NAME.fullmatch(filename[8:-6]) is not None)


def valid_upstream(value) -> bool:
    if not isinstance(value, str) or re.search(r"[\s?#@\\]", value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in ("http", "https") and bool(url.hostname) and url.username is None
                and (url.port is None or 0 < url.port < 65536))
    except ValueError:
        return False


def without_v1(url: str) -> str:
    url = url.rstrip("/")
    return url[:-3].rstrip("/") if url.endswith("/v1") else url


def is_origin(provider: str, value, *, v1=False) -> bool:
    """Whether value is a known provider's upstream up to a trailing /, or with `v1` also /v1."""
    origin = API_ORIGINS.get(provider)
    if origin is None or not valid_upstream(value):
        return False
    url, known = urlsplit(without_v1(value) if v1 else value.rstrip("/")), urlsplit(origin)
    return (url.scheme.lower(), url.netloc.lower(), url.path, url.query) == (known.scheme, known.netloc, known.path, "")


def set_upstream(label: str, provider: str, upstream, *, given=False) -> str:
    """The upstream a set on this provider uses; raises ConfigError naming `label`. `given`: a
    URL given with a new set, which loses a trailing /v1. Anthropic and OpenAI, which never
    stored a URL, accept theirs with /v1 anywhere."""
    if given and isinstance(upstream, str):
        upstream = without_v1(upstream)
    origin = API_ORIGINS.get(provider)
    if origin is not None and (upstream is None or is_origin(provider, upstream, v1=provider in FIXED_ORIGINS)):
        return origin
    if provider in FIXED_ORIGINS:
        raise ConfigError(f"{label}: {provider} always uses {origin}; leave the URL out, or give the set "
                          "a provider name of its own for another OpenAI-compatible endpoint")
    if upstream is None:
        raise ConfigError(f"{label} needs an upstream URL: only {', '.join(API_ORIGINS)} have a default one")
    if not valid_upstream(upstream):
        raise ConfigError(f"{label} needs an HTTP(S) upstream URL with a host and no credentials, query or fragment")
    return upstream.rstrip("/")


def older_release_sets(sets: dict) -> dict:
    """The sets as a release before the default OpenRouter upstream reads them: openrouter sets
    with their upstream, anthropic and openai sets without one."""
    older = {}
    for name, spec in sets.items():  # a malformed entry is left as it is, for the release to refuse
        if isinstance(spec, dict) and spec.get("provider") == "openrouter":
            upstream = spec.get("upstream")
            spec = spec | {"upstream": API_ORIGINS["openrouter"]
                           if upstream is None or is_origin("openrouter", upstream) else upstream}
        elif isinstance(spec, dict) and spec.get("provider") in API_ORIGINS:
            spec = {field: value for field, value in spec.items() if field != "upstream"}
        older[name] = spec
    return older


def key_sets(cfg: dict) -> dict:
    table = cfg.get("api_key_sets", {})
    if not isinstance(table, dict):
        raise ConfigError("api_key_sets must be an object")
    if not table:
        return table
    providers = cfg.get("providers", {})
    if not isinstance(providers, dict):
        raise ConfigError("providers must be an object")
    prefixes = {spec.get("prefix", "/" + name): name for name, spec in providers.items()
                if isinstance(spec, dict) and isinstance(spec.get("prefix", "/" + name), str)}
    origins, keys = {}, set()
    for index, (name, spec) in enumerate(table.items(), 1):
        label = f"api_key_sets entry {index}"
        if not NAME.fullmatch(name) or not isinstance(spec, dict):
            raise ConfigError(f"{label} needs a valid set name and an object")
        provider = spec.get("provider")
        if not isinstance(provider, str) or not PROVIDER.fullmatch(provider) or provider in RESERVED:
            raise ConfigError(f"{label} needs a valid provider")
        if "keys" not in spec or set(spec) - {"provider", "upstream", "keys"}:
            raise ConfigError(f"{label} holds provider, keys and, unless the provider is one of "
                              f"{', '.join(API_ORIGINS)}, upstream; nothing else")
        upstream = set_upstream(label, provider, spec.get("upstream"))
        if provider != "anthropic":
            registered = prefixes.get("/" + provider)
            shared_openai = (provider == "openai" and registered == "openai"
                             and providers["openai"].get("kind") == "openai-siwc")
            if (registered is not None or provider in providers) and not shared_openai:
                raise ConfigError(f"{label} conflicts with an existing provider name or prefix")
        if origins.setdefault(provider, upstream) != upstream:
            raise ConfigError(f"{label}: sets on the same provider path must use the same upstream")
        names = spec["keys"]
        if (not isinstance(names, list) or not names
                or not all(isinstance(key, str) and NAME.fullmatch(key) for key in names)
                or len(set(names)) != len(names)):
            raise ConfigError(f"{label} needs a nonempty ordered list of distinct key names")
        for key in names:
            if key in keys:
                raise ConfigError(f"{label}: a key name must be unique across sets")
            keys.add(key)
    filenames = {token_name(key) for key in keys}
    for spec in [*cfg.get("accounts", []), *providers.values()]:
        token_file = spec.get("token_file") if isinstance(spec, dict) else None
        if isinstance(token_file, str) and PurePath(token_file).name in filenames:
            raise ConfigError("a token file reserved for API key sets is referenced by an account or provider")
    return table


def device_pins(entry: dict, grants: list, sets: dict) -> dict:
    pins = entry.get("api_key_pins", {})
    if not isinstance(pins, dict) or any(
        provider not in grants or not isinstance(name, str) or name not in sets or sets[name]["provider"] != provider
        for provider, name in pins.items()
    ):
        raise ConfigError("api_key_pins must map granted providers to API key sets on the same provider")
    if "anthropic" in pins and "account_pin" in entry:
        raise ConfigError("an Anthropic API key pin conflicts with account_pin")
    return pins


def credential_identity(path, *, follow_symlinks=True):
    try:
        info = path.stat(follow_symlinks=follow_symlinks)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise ConfigError("unable to check credential file identity") from None
    return (info.st_dev, info.st_ino) if stat.S_ISREG(info.st_mode) else None


def other_credentials(cfg: dict, config_dir, state_dir):
    providers = cfg.get("providers") or {}
    for spec in [*cfg.get("accounts", []), *providers.values()]:
        if isinstance(spec, dict) and isinstance(spec.get("token_file"), str):
            yield config_dir / spec["token_file"]
    for name, spec in providers.items():
        if PROVIDER.fullmatch(name) and isinstance(spec, dict) and spec.get("kind") == "openai-siwc":
            yield state_dir / "credentials" / f"{name}.json"
            if spec.get("images") is True:
                yield state_dir / "credentials" / f"{name}.codex.json"


def shared_key_files(cfg: dict, sets: dict, config_dir, state_dir, keys_dir) -> list[str]:
    """Keys, in configured order, whose token file is also another key's, account's or
    provider's credential. Each is unusable: the secret behind it has another owner."""
    if not sets:
        return []
    others = {credential_identity(path) for path in other_credentials(cfg, config_dir, state_dir)}
    identities = {key: credential_identity(keys_dir / token_name(key), follow_symlinks=False)
                  for spec in sets.values() for key in spec["keys"]}
    counts = Counter(identities.values())
    return [key for key, identity in identities.items()
            if identity is not None and (identity in others or counts[identity] > 1)]


def shared_key_message(key: str) -> str:
    return f"API key '{key}' shares a credential file with another key, account or provider"


# Devices, their grants and pins, and the API key sets live in the state directory once
# migrated: ACCESS_NAME holds them in the config's form and KEYS_DIR_NAME the key secrets.
ANTHROPIC = "anthropic"
PLACEHOLDER = "REPLACE-WITH"
ACCESS_NAME = "access.json"
KEYS_DIR_NAME = "api-keys"
ACCESS_VERSION = 1
ACCESS_FIELDS = ("devices", "api_key_sets")
DEVICE_FIELDS = {"key", "providers", "account_pin", "api_key_pins"}
DESTRUCTIVE = {"remove_device", "ungrant", "remove_api_key"}


def object_fields(value):
    return value if isinstance(value, dict) else {}


def access_doc(cfg: dict) -> dict:
    return {"version": ACCESS_VERSION, **{field: copy.deepcopy(cfg.get(field) or {}) for field in ACCESS_FIELDS}}


def parse_access(text: str) -> dict:
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        raise ConfigError(f"{ACCESS_NAME} is not valid JSON") from None
    if (not isinstance(doc, dict) or set(doc) != {"version", *ACCESS_FIELDS} or doc["version"] != ACCESS_VERSION
            or type(doc["version"]) is not int or any(not isinstance(doc[field], dict) for field in ACCESS_FIELDS)):
        raise ConfigError(f"{ACCESS_NAME} must hold version {ACCESS_VERSION}, devices and api_key_sets")
    return doc


def access_text(doc: dict) -> str:
    return json.dumps(doc, indent=2) + "\n"


def valid_secret(secret) -> bool:
    return (isinstance(secret, str) and 0 < len(secret) <= 8192
            and all(33 <= ord(ch) <= 126 for ch in secret))


def device_key(entry):
    """The key of a devices entry: a string, or {"key": ..., "providers": [...]}."""
    if isinstance(entry, dict):
        entry = entry.get("key")
    return entry if isinstance(entry, str) else None


def device_providers(entry):
    """The string and pin-only forms grant the Claude accounts."""
    if not isinstance(entry, dict):
        return [ANTHROPIC]
    return entry.get("providers", [ANTHROPIC] if "account_pin" in entry else None)


def device_account_pin(entry):
    return entry.get("account_pin") if isinstance(entry, dict) else None


def device_entry(key: str, names: list, pin=None, key_pins=None):
    """The smallest form of a devices entry: the plain key when it only reaches the Claude accounts."""
    if names == [ANTHROPIC] and pin is None and not key_pins:
        return key
    entry = {"key": key} if names == [ANTHROPIC] and not key_pins else {"key": key, "providers": names}
    if key_pins:
        entry["api_key_pins"] = key_pins
    if pin is not None:
        entry["account_pin"] = pin
    return entry


def valid_account_pin(pin, accounts) -> bool:
    return (isinstance(pin, dict) and set(pin) == {"account", "mode"}
            and isinstance(pin["account"], str) and pin["account"] in accounts
            and pin["mode"] in ("strict", "fallback"))


def known_providers(cfg: dict) -> set:
    table = cfg.get("providers") or {}
    key_providers = {spec["provider"] for spec in object_fields(cfg.get("api_key_sets")).values()
                     if isinstance(spec, dict) and isinstance(spec.get("provider"), str)}
    return {ANTHROPIC} | (set(table) if isinstance(table, dict) else set()) | key_providers


def check_devices(devices: dict, configured, sets: dict) -> tuple[dict, dict, dict, dict]:
    """Keys, grants, account pins and API key pins by device name, from the devices table."""
    if not isinstance(devices, dict):
        raise ConfigError("devices must map names to nonempty device keys")
    keys, grants, pins, key_pins = {}, {}, {}, {}
    for index, (name, entry) in enumerate(devices.items(), 1):
        field = f"devices entry {index}"
        if isinstance(entry, dict):
            if "account_pin" in entry:
                pin = entry["account_pin"]
                if not valid_account_pin(pin, configured):
                    raise ConfigError(f"{field}: account_pin needs a configured account and mode strict or fallback")
                pins[name] = pin
            names = entry.get("providers", [ANTHROPIC] if name in pins else None)
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names) \
                    or set(entry) - DEVICE_FIELDS:
                raise ConfigError(f"{field}: an object needs \"key\" and a nonempty \"providers\" "
                                  "list unless it has an account_pin")
            if name in pins and ANTHROPIC not in names:
                raise ConfigError(f"{field}: account_pin requires the anthropic grant")
            key_pins[name] = device_pins(entry, names, sets)
            grants[name], entry = names, entry.get("key")
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError("devices must map names to nonempty device keys")
        keys[name] = entry
    if len(set(keys.values())) != len(keys):
        raise ConfigError("device keys must be unique")
    if any(PLACEHOLDER in key for key in keys.values()):
        raise ConfigError(
            "placeholder device key(s) in config.json — the example "
            "value is public and must never be a valid credential. "
            "Run: ./setup.sh add-device <name> (it replaces the placeholder).")
    return keys, grants, pins, key_pins


# ---- admin actions, shared by the gateway's /rotate/access and the admin CLI. Each
# changes cfg["devices"] and cfg["api_key_sets"] in place, or raises ConfigError having
# changed nothing; the caller validates the result, then stores it.

def check_name(name, what: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ConfigError(f"invalid {what} {name!r}: use 1-64 ASCII letters, digits, '_' or '-', "
                          "starting with a letter or digit")
    return name


def provider_list(cfg: dict, names, what: str, also=()) -> list:
    """Distinct provider names, each configured or in `also`."""
    allowed = known_providers(cfg) | set(also)
    if (not isinstance(names, list) or not names or any(not isinstance(n, str) or n not in allowed for n in names)
            or len(set(names)) != len(names)):
        raise ConfigError(f"{what} must list distinct names from: {', '.join(sorted(allowed))}; nothing changed")
    return names


def new_device_key(name: str, devices: dict) -> str:
    taken = {device_key(entry) for entry in devices.values()}
    while (key := f"dev-{name}-{secrets.token_hex(16)}") in taken:
        pass
    return key


def usable_device(cfg: dict, name) -> tuple:
    check_name(name, "device name")
    entry = cfg["devices"].get(name)
    key = device_key(entry)
    if not key or PLACEHOLDER in key:
        raise ConfigError(f"no device '{name}' with a usable key; nothing changed")
    names = device_providers(entry)
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise ConfigError(f"device '{name}' has a malformed providers list; fix the config by hand; nothing changed")
    if isinstance(entry, dict) and set(entry) - DEVICE_FIELDS:
        raise ConfigError(f"device '{name}' has unknown fields; nothing changed")
    return entry, key, names


def done(message: str, changed=True, **fields) -> dict:
    return {"changed": changed, "message": message, **fields}


def add_device(cfg: dict, body: dict) -> dict:
    name = check_name(body["device"], "device name")
    devices = cfg["devices"]
    if name in devices:
        raise ConfigError(f"device '{name}' already exists; nothing changed. "
                          "To issue a new key: remove-user then add-user")
    names = (provider_list(cfg, body["providers"], body.get("what", "providers"))
             if body.get("providers") is not None else [ANTHROPIC])
    removed = [k for k, v in devices.items() if PLACEHOLDER in (device_key(v) or "")]
    for placeholder in removed:
        del devices[placeholder]
    key = new_device_key(name, devices)
    devices[name] = device_entry(key, names)
    return done(f"device '{name}' registered", device=name, key=key, providers=names, removed_placeholders=removed)


def remove_device(cfg: dict, body: dict) -> dict:
    name = check_name(body["device"], "device name")
    if name not in cfg["devices"]:
        raise ConfigError(f"device '{name}' does not exist; nothing changed")
    del cfg["devices"][name]
    return done(f"device '{name}' removed", device=name)


def change_grants(cfg: dict, body: dict) -> dict:
    """A result of the Claude accounts alone is stored as the plain string."""
    grant = body["action"] == "grant"
    name = body["device"]
    entry, key, before = usable_device(cfg, name)
    # A provider no longer configured can still be revoked: that is how such an entry is repaired.
    names = provider_list(cfg, body["providers"], body.get("what", "providers"), also=() if grant else before)
    key_pins = object_fields(object_fields(entry).get("api_key_pins"))
    if not grant and (pinned := set(names) & key_pins.keys()):
        raise ConfigError(f"unpin the API key set for {', '.join(sorted(pinned))} before revoking its grant")
    after = before + [n for n in names if n not in before] if grant else [n for n in before if n not in names]
    was = ", ".join(before)
    if after == before:
        return done(f"device '{name}' already reaches {was}; nothing changed", changed=False, device=name)
    if not after:
        raise ConfigError(f"that would leave '{name}' with no grant; to revoke its key use "
                          "remove-user; nothing changed")
    cfg["devices"][name] = device_entry(key, after, device_account_pin(entry) if ANTHROPIC in after else None,
                                        key_pins)
    return done(f"device '{name}' now reaches {', '.join(after)} (was {was}); its key is unchanged",
                device=name, providers=after)


def pin_account(cfg: dict, body: dict) -> dict:
    name = body["device"]
    entry, key, names = usable_device(cfg, name)
    key_pins = object_fields(object_fields(entry).get("api_key_pins"))
    if body["action"] == "unpin_account":
        if device_account_pin(entry) is None:
            return done(f"device '{name}' has no account pin", changed=False, device=name)
        pin = None
    else:
        pin = {"account": body["account"], "mode": body["mode"]}
        if ANTHROPIC in key_pins:
            raise ConfigError("unpin the Anthropic API key set first")
        check_name(pin["account"], "account name")
        if pin["account"] not in {acct["name"] for acct in cfg["accounts"] if isinstance(acct, dict)}:
            raise ConfigError(f"account '{pin['account']}' is not configured; nothing changed")
        if pin["mode"] not in ("strict", "fallback"):
            raise ConfigError("mode must be strict or fallback; nothing changed")
        if ANTHROPIC not in names:
            raise ConfigError(f"device '{name}' needs the anthropic grant; nothing changed")
        if pin == device_account_pin(entry):
            return done(f"device '{name}' already has that account pin", changed=False, device=name)
    cfg["devices"][name] = device_entry(key, names, pin, key_pins)
    text = f"{pin['account']} ({pin['mode']})" if pin else "none"
    return done(f"device '{name}' account pin: {text}", device=name, account_pin=pin)


def pin_key_set(cfg: dict, body: dict) -> dict:
    name = body["device"]
    entry, key, names = usable_device(cfg, name)
    sets = key_sets(cfg)
    updated = dict(device_pins(object_fields(entry), names, sets))
    if body["action"] == "unpin_key_set":
        if updated.pop(body["provider"], None) is None:
            return done(f"device '{name}' has no API key pin for {body['provider']}", changed=False, device=name)
    else:
        spec = sets.get(body["set"])
        if spec is None or spec["provider"] not in names:
            raise ConfigError("pinning needs a configured API key set and its provider grant")
        if updated.get(spec["provider"]) == body["set"]:
            return done(f"device '{name}' is already pinned to {body['set']}", changed=False, device=name)
        updated[spec["provider"]] = body["set"]
    new = device_entry(key, names, device_account_pin(entry), updated)
    device_pins(object_fields(new), names, sets)
    cfg["devices"][name] = new
    return done(f"device '{name}' API key pins: " + (", ".join(f"{p} {s}" for p, s in updated.items()) or "none"),
                device=name, api_key_pins=updated)


def add_api_key(cfg: dict, body: dict) -> dict:
    """Adds the key's name to its set; the caller stores the secret. `replacing` tells it the name existed."""
    set_name, name = check_name(body["set"], "API key set name"), check_name(body["api_key"], "API key name")
    table = key_sets(cfg)
    spec = table.get(set_name)
    provider, upstream = body.get("provider"), body.get("upstream")
    label = f"API key set '{set_name}'"
    created = spec is None
    if (other := next((n for n, s in table.items() if n != set_name and name in s["keys"]), None)) is not None:
        raise ConfigError(f"API key '{name}' is already in set '{other}'; key names are unique across sets")
    if created:
        if provider is None:
            raise ConfigError(f"{label} is new: give its provider (--provider)")
        if not PROVIDER.fullmatch(provider) or provider in RESERVED:
            raise ConfigError(f"{label}: the provider name must be 1-32 lowercase ASCII letters, digits, '_' or '-', "
                              f"starting with a letter or digit, and not one of {', '.join(sorted(RESERVED))}")
        # Sets on one provider path share an upstream: a new one beside them takes theirs as stored.
        peer = next((s for s in table.values() if s["provider"] == provider), None)
        if peer is not None and (upstream is None or isinstance(peer.get("upstream"), str)
                                 and upstream.rstrip("/") == peer["upstream"].rstrip("/")):
            url = set_upstream(label, provider, peer.get("upstream"))
            spec = {"provider": provider, "keys": []} | ({"upstream": peer["upstream"]} if "upstream" in peer else {})
        else:
            url = set_upstream(label, provider, upstream, given=True)
            spec = {"provider": provider, "keys": []} | ({} if url == API_ORIGINS.get(provider) else {"upstream": url})
    else:
        url = set_upstream(label, spec["provider"], spec.get("upstream"))
        if (provider is not None and provider != spec["provider"]) or (
                upstream is not None and upstream != spec.get("upstream")
                and set_upstream(label, spec["provider"], upstream, given=True) != url):
            raise ConfigError(f"{label} exists with provider {spec['provider']} at {url}; the provider and URL of "
                              "an existing set are fixed")
    replacing = name in spec["keys"]
    position = body.get("position")
    if position is not None and (type(position) is not int or not 0 <= position <= len(spec["keys"]) - replacing):
        raise ConfigError("position must be an index into the set's keys")
    if not replacing or position is not None:
        keys = [k for k in spec["keys"] if k != name]
        keys.insert(len(keys) if position is None else position, name)
        cfg["api_key_sets"] = table | {set_name: spec | {"keys": keys}}
    try:
        key_sets(cfg)
    except ConfigError as exc:  # say which set, as the panel and the CLI show no entry numbers
        entry = re.match(r"api_key_sets entry (\d+)", str(exc))
        names = list(cfg["api_key_sets"])
        if entry is None or not 0 < int(entry[1]) <= len(names):
            raise
        raise ConfigError(f"API key set '{names[int(entry[1]) - 1]}'" + str(exc)[entry.end():]) from None
    stored = cfg["api_key_sets"][set_name]
    message = (f"API key '{name}' in new set '{set_name}' ({stored['provider']} at {url})" if created
               else f"API key '{name}' in '{set_name}'")
    return done(message, set=set_name, api_key=name, replacing=replacing, keys=stored["keys"],
                provider=stored["provider"], upstream=url, position=stored["keys"].index(name),
                **({"set_created": True} if created else {}))


def remove_api_key(cfg: dict, body: dict) -> dict:
    """Takes the key's name out of its set, and the set out when it was the last; the caller deletes the secret."""
    set_name, name = check_name(body["set"], "API key set name"), check_name(body["api_key"], "API key name")
    sets = key_sets(cfg)
    spec = sets.get(set_name)
    if spec is None or name not in spec["keys"]:
        if any(name in configured["keys"] for configured in sets.values()):
            raise ConfigError("API key belongs to a different set")
        raise ConfigError("no such API key in this set")
    if len(spec["keys"]) > 1:
        spec["keys"].remove(name)
        return done(f"removal of API key '{name}'", set=set_name, api_key=name)
    if any(set_name in object_fields(object_fields(e).get("api_key_pins")).values() for e in cfg["devices"].values()):
        raise ConfigError("unpin the devices before removing the last key in this set")
    del sets[set_name]
    provider = spec["provider"]
    if provider not in known_providers(cfg) and any(provider in (device_providers(e) or ())
                                                    for e in cfg["devices"].values()):
        raise ConfigError(f"revoke the '{provider}' device grants before removing its last key set")
    return done(f"removal of API key '{name}'", set=set_name, api_key=name, set_removed=True)


ACTIONS = {  # action: (function, required fields, optional fields)
    "add_device": (add_device, {"device"}, {"providers"}),
    "remove_device": (remove_device, {"device"}, set()),
    "grant": (change_grants, {"device", "providers"}, set()),
    "ungrant": (change_grants, {"device", "providers"}, set()),
    "pin_account": (pin_account, {"device", "account", "mode"}, set()),
    "unpin_account": (pin_account, {"device"}, set()),
    "pin_key_set": (pin_key_set, {"device", "set"}, set()),
    "unpin_key_set": (pin_key_set, {"device", "provider"}, set()),
    "add_api_key": (add_api_key, {"set", "api_key"}, {"provider", "upstream", "position"}),
    "remove_api_key": (remove_api_key, {"set", "api_key"}, set()),
}


def apply(cfg: dict, body: dict) -> dict:
    """Run one action ({"action": ..., fields}) on cfg. "what" names the providers field in refusals."""
    action = ACTIONS.get(body.get("action")) if isinstance(body.get("action"), str) else None
    if action is None:
        raise ConfigError(f"action must be one of: {', '.join(ACTIONS)}")
    function, required, optional = action
    for field, value in body.items():
        kind = list if field == "providers" else int if field == "position" else str
        if not (isinstance(value, kind) and type(value) is not bool):
            raise ConfigError(f"{field} must be a {'list' if kind is list else 'whole number' if kind is int else 'string'}")
    fields = set(body) - {"action", "what"}
    if not required <= fields or fields - required - optional:
        raise ConfigError(f"{body['action']} needs {', '.join(sorted(required))}"
                          + (f" and optional {', '.join(sorted(optional))}" if optional else ""))
    if not isinstance(cfg.get("devices"), dict):
        raise ConfigError("devices must map names to nonempty device keys")
    cfg["api_key_sets"] = copy.deepcopy(object_fields(cfg.get("api_key_sets")))
    return function(cfg, body)


def public_url(cfg: dict) -> str:
    url = cfg.get("public_url")
    return url if isinstance(url, str) and url else "http://<this-host>:8484"


def device_lines(cfg: dict, name: str, key: str, names) -> list[str]:
    """What a new device's owner sets on that machine; holds the key, so it is shown once."""
    url = public_url(cfg)
    lines = [f"device '{name}' registered. On that machine set:"]
    if ANTHROPIC in names:
        lines += [f"  export ANTHROPIC_BASE_URL={shlex.quote(url)}", f"  export CLAUDE_CODE_OAUTH_TOKEN={shlex.quote(key)}"]
    else:
        lines.append(f"  device key: {key}")
    for provider in names:
        spec = (cfg.get("providers") or {}).get(provider)
        if provider != ANTHROPIC and isinstance(spec, dict):
            base = url + spec.get("prefix", "/" + provider) + ("/v1" if spec.get("kind") == "openai-siwc" else "")
            lines.append(f"  {provider}: base URL {base}, this key as the bearer token")
    if ANTHROPIC in names:
        lines.append(f"Dashboard: {url}/rotate/panel?key={key}")
    if not cfg.get("public_url"):
        lines.append("(set the real URL once with: sudo claude-rotate-admin set-url https://HOST)")
    lines.append("The key is a bearer credential for this device only; do not share or commit it.")
    return lines
