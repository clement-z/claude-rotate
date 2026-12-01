"""Shared API-key set and device-pin validation for the gateway and admin CLI."""
import re
import stat
from collections import Counter
from pathlib import PurePath
from urllib.parse import urlsplit

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PROVIDER = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
API_ORIGINS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com"}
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
    for name, spec in table.items():
        if not NAME.fullmatch(name) or not isinstance(spec, dict):
            raise ConfigError("api_key_sets needs valid set names and objects")
        provider = spec.get("provider")
        label = f"API key set '{name}'"
        if not isinstance(provider, str) or not PROVIDER.fullmatch(provider) or provider in RESERVED:
            raise ConfigError(f"{label} needs a valid provider")
        native = provider in API_ORIGINS
        fields = {"provider", "keys"} if native else {"provider", "upstream", "keys"}
        if set(spec) != fields or (not native and not valid_upstream(spec["upstream"])):
            needed = "provider and keys" if native else "provider, keys and an HTTP(S) upstream"
            raise ConfigError(f"{label} needs {needed}")
        if provider != "anthropic":
            registered = prefixes.get("/" + provider)
            shared_openai = (provider == "openai" and registered == "openai"
                             and providers["openai"].get("kind") == "openai-siwc")
            if (registered is not None or provider in providers) and not shared_openai:
                raise ConfigError(f"{label} conflicts with an existing provider name or prefix")
        upstream = API_ORIGINS[provider] if native else spec["upstream"].rstrip("/")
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


def shared_key_files(cfg: dict, sets: dict, config_dir, state_dir) -> list[str]:
    """Keys, in configured order, whose token file is also another key's, account's or
    provider's credential. Each is unusable: the secret behind it has another owner."""
    if not sets:
        return []
    others = {credential_identity(path) for path in other_credentials(cfg, config_dir, state_dir)}
    identities = {key: credential_identity(config_dir / "tokens" / token_name(key), follow_symlinks=False)
                  for spec in sets.values() for key in spec["keys"]}
    counts = Counter(identities.values())
    return [key for key, identity in identities.items()
            if identity is not None and (identity in others or counts[identity] > 1)]


def shared_key_message(key: str) -> str:
    return f"API key '{key}' shares a credential file with another key, account or provider"


def validate_key_identities(cfg: dict, sets: dict, config_dir, state_dir) -> None:
    if shared := shared_key_files(cfg, sets, config_dir, state_dir):
        raise ConfigError(shared_key_message(shared[0]))
