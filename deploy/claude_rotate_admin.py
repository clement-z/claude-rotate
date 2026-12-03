"""claude-rotate-admin: root-only administration of an installed claude-rotate service.

Standard library only. Shipped inside every release as deploy/claude_rotate_admin.py
and run through /usr/local/sbin/claude-rotate-admin from any working directory.
It edits /etc/claude-rotate (config and tokens), rewrites the saved rotation state
only while the service is stopped, and drives systemd. Tokens are read from a hidden
prompt, stdin or a file, never from the command line, and are never printed.

CLAUDE_ROTATE_PREFIX prefixes every fixed path; it exists for tests and must be
empty on a real host.
"""

import argparse
import base64
import fcntl
import getpass
import grp
import hashlib
import heapq
import http.cookies
import importlib
import json
import math
import os
import pwd
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

def release_modules(*names):
    # The installed admin runs with -I and must leave its release files alone.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return tuple(importlib.import_module(name) for name in names)
    finally:
        sys.dont_write_bytecode = bytecode
        sys.path.pop(0)


api_key_config, = release_modules("api_key_config")

PREFIX = os.environ.get("CLAUDE_ROTATE_PREFIX", "")


def P(path: str) -> Path:
    return Path(PREFIX + path) if PREFIX else Path(path)


ETC = P("/etc/claude-rotate")
CONFIG = ETC / "config.json"
TOKENS = ETC / "tokens"
STATE_DIR = P("/var/lib/claude-rotate")
STATE = STATE_DIR / "state.json"
ACCESS = STATE_DIR / api_key_config.ACCESS_NAME  # devices and API key sets, once migrated
MIGRATION = ETC / "access-migration.json"  # the copy step's record, until migrate-access --finish
API_KEYS = STATE_DIR / api_key_config.KEYS_DIR_NAME
STARTUP_ERROR = STATE_DIR / "startup_error.json"
RATELIMIT_HEADERS = STATE_DIR / "ratelimit_headers.json"
RATELIMIT_HEADERS_MAX_BYTES = 8 * 1024 * 1024
AUDIT_PATH = P("/var/log/claude-rotate/audit.jsonl")
OPT = P("/opt/claude-rotate")
CURRENT = OPT / "current"
RELEASES = OPT / "releases"
UNIT = P("/etc/systemd/system/claude-rotate.service")
UNIT_NAME = "claude-rotate.service"
# One lock serializes install.sh, uninstall.sh and every admin command.
LOCK = P("/run/claude-rotate.lock")
SERVICE_USER = "claude-rotate"
SERVICE_GROUP = "claude-rotate"
EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
CREDENTIALS = STATE_DIR / "credentials"  # as providers.OpenAISiwc: credentials/<provider>.json
CRED_MAX_BYTES = 64 * 1024
ANTHROPIC = "anthropic"  # the Claude accounts, as a device grant
MODEL_FAMILIES = ("default", "fable")
TOKEN_PREFIX = "sk-ant-oat01-"
PLACEHOLDER = "REPLACE-WITH"
EXIT_OK, EXIT_REFUSED, EXIT_NOT_LIVE, EXIT_SETUP_NEEDED = 0, 1, 2, 3


class NotDurable(Exception):
    """The new file is in place, but the directory entry may not have reached the disk."""


class Refused(Exception):
    """Nothing was changed; the message explains why."""


class Throttled(Refused):
    """The gateway refuses unlocking for now: too many wrong panel PIN codes."""


def _print(stream, parts):
    try:
        print(*parts, file=stream, flush=True)
    except BrokenPipeError:
        # The reader left (`| head`): finish the work, send the rest of the output nowhere.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())
        os.close(devnull)


def out(*parts):
    _print(sys.stdout, parts)


def err(*parts):
    _print(sys.stderr, parts)


# ---------------------------------------------------------------- identity, paths


def require_root():
    if os.geteuid() != 0 and not PREFIX:
        raise Refused("claude-rotate-admin must run as root: sudo claude-rotate-admin ...")


def service_ids():
    """(uid, gid) of the service identity; falls back to the caller under the test prefix."""
    try:
        return pwd.getpwnam(SERVICE_USER).pw_uid, grp.getgrnam(SERVICE_GROUP).gr_gid
    except KeyError:
        if PREFIX and os.geteuid() != 0:
            return os.getuid(), os.getgid()
        raise Refused(f"service identity '{SERVICE_USER}' is missing; run install.sh first")


def owner_uid():
    return 0 if os.geteuid() == 0 else os.getuid()


def refuse_symlink(path: Path, what: str):
    if path.is_symlink():
        raise Refused(f"{what} {path} is a symbolic link; refusing to operate through it")


def check_fixed_tree():
    """Every managed path and its ancestors inside the prefix must be real directories."""
    for path in (ETC, TOKENS, STATE_DIR, OPT, RELEASES, UNIT.parent, LOCK.parent):
        probe = path
        while True:
            if probe.is_symlink():
                raise Refused(f"{probe} is a symbolic link; refusing to operate through it")
            if str(probe) == PREFIX or probe == probe.parent or (PREFIX and not str(probe).startswith(PREFIX + "/")):
                break
            probe = probe.parent
    refuse_symlink(CONFIG, "config")
    refuse_symlink(STATE, "state file")
    refuse_symlink(CURRENT.parent, "release root")


class AdminLock:
    """Blocking exclusive lock shared with install.sh and uninstall.sh (flock on one file).

    install.sh already holds the lock on file descriptor CLAUDE_ROTATE_LOCK_FD when it
    calls the admin; that descriptor is validated (same inode as the lock file, lock
    obtainable on its open file description) and reused instead of a second flock,
    which would deadlock against the parent. It is never unlocked here, because an
    unlock would release the parent's lock too.
    """

    def __init__(self):
        self.fd = None
        self.inherited = False

    def __enter__(self):
        LOCK.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        refuse_symlink(LOCK, "lock file")
        inherited = os.environ.get("CLAUDE_ROTATE_LOCK_FD")
        if inherited:
            try:
                fd = int(inherited)
                held = os.fstat(fd)
                target = os.stat(LOCK)
            except (ValueError, OSError):
                raise Refused("CLAUDE_ROTATE_LOCK_FD does not refer to an open lock file")
            if (held.st_dev, held.st_ino) != (target.st_dev, target.st_ino):
                raise Refused(f"CLAUDE_ROTATE_LOCK_FD is not {LOCK}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("the inherited lock descriptor is not held by the caller; "
                              "another claude-rotate command is running")
            self.fd, self.inherited = fd, True
            return self
        self.fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if not self.inherited:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
        self.fd = None


# ---------------------------------------------------------------- systemd


def systemctl_available():
    return shutil.which("systemctl") is not None


def systemctl(*args, timeout=90):
    return subprocess.run(["systemctl", *args], text=True, capture_output=True, timeout=timeout)


def is_active():
    return systemctl("is-active", "--quiet", UNIT_NAME).returncode == 0


QUIESCENT = {"inactive", "failed"}


def active_state():
    """systemd ActiveState, or 'unknown'. Only inactive/failed mean no process can start."""
    return unit_properties().get("ActiveState") or "unknown"


def unit_installed():
    return UNIT.is_file()


def unit_properties():
    props = {}
    if not systemctl_available():
        return props
    result = systemctl("show", UNIT_NAME, "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts",
                       "-p", "UnitFileState", "-p", "MainPID")
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value
    return props


def journal_hint():
    return f"inspect: journalctl -u {UNIT_NAME} -n 50 --no-pager"


# ---------------------------------------------------------------- config


def validate_name(name: str, what="name"):
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise Refused(f"invalid {what} {name!r}: use 1-64 ASCII letters, digits, '_' or '-', "
                      "starting with a letter or digit")


device_key = api_key_config.device_key
device_providers = api_key_config.device_providers
device_pin = api_key_config.device_account_pin
device_entry = api_key_config.device_entry
known_providers = api_key_config.known_providers
public_url = api_key_config.public_url


def valid_pin_shape(pin):
    return (isinstance(pin, dict) and set(pin) == {"account", "mode"}
            and isinstance(pin["account"], str) and pin["mode"] in ("strict", "fallback"))


def parse_providers(text: str) -> list:
    """A comma-separated list; api_key_config.provider_list checks the names."""
    return [n.strip() for n in text.split(",")]


def token_path(acct: dict) -> Path:
    # Same resolution as rotator.load_config: relative to the config directory.
    return CONFIG.parent / str(acct.get("token_file", ""))


def inside_tokens_dir(path: Path, directory: Path = TOKENS) -> bool:
    try:
        resolved_parent = path.parent.resolve(strict=True)
    except OSError:
        return False
    try:
        tokens = directory.resolve(strict=True)
    except OSError:
        return False
    return resolved_parent == tokens and not path.is_symlink()


def load_config(overlay=True) -> dict:
    """config.json, with the devices and API key sets of access.json once migrated."""
    refuse_symlink(CONFIG, "config")
    if not CONFIG.is_file():
        raise Refused(f"{CONFIG} does not exist; run install.sh (or claude-rotate-admin init)")
    try:
        cfg = json.loads(CONFIG.read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"{CONFIG} is not valid JSON ({exc}); fix it before using the admin")
    if not isinstance(cfg, dict):
        raise Refused(f"{CONFIG} must contain a JSON object")
    if overlay and ACCESS.exists():
        cfg.update({field: doc[field] for doc in [read_access()] for field in api_key_config.ACCESS_FIELDS})
    accounts = cfg.setdefault("accounts", [])
    devices = cfg.setdefault("devices", {})
    if not isinstance(accounts, list) or not all(isinstance(a, dict) and isinstance(a.get("name"), str)
                                                  and isinstance(a.get("token_file"), str) for a in accounts):
        raise Refused("config 'accounts' must be a list of objects with string 'name' and 'token_file'")
    if not isinstance(devices, dict):
        raise Refused("config 'devices' must be an object mapping device names to keys")
    names = [a["name"] for a in accounts]
    if len(set(names)) != len(names):
        raise Refused("config 'accounts' has duplicate names")
    return cfg


def read_regular(path: Path, limit=16 * 1024 * 1024, binary=False):
    """A file the service user may have replaced: no symlink, no FIFO, a regular file only."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb" if binary else "r") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError("not a regular file")
            return handle.read(limit)
    except (OSError, UnicodeError) as exc:
        raise Refused(f"{path} could not be read ({type(exc).__name__}: {exc})")


def read_access() -> dict:
    refuse_symlink(ACCESS, "access file")
    return api_key_config.parse_access(read_regular(ACCESS))


def write_config(cfg: dict, entries=None):
    """Write config.json. Once access.json exists, its devices and API key sets are not written
    here: config.json keeps the entries it has on disk (until migrate-access --finish), or the
    given entries ({} removes them)."""
    if ACCESS.exists() or entries is not None:
        if entries is None:
            entries = config_entries(json.loads(CONFIG.read_text())) if CONFIG.exists() else {}
        cfg = {k: v for k, v in cfg.items() if k not in api_key_config.ACCESS_FIELDS} | entries
    _, gid = service_ids()
    fd, tmp = tempfile.mkstemp(dir=ETC, prefix=".config.json.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(cfg, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(tmp, owner_uid(), gid)
        os.chmod(tmp, 0o640)
        os.replace(tmp, CONFIG)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(ETC)


def fsync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_private_file(path: Path, data: str, mode: int, uid: int, gid: int):
    """Atomic replace inside path.parent with ownership/mode set before the rename."""
    refuse_symlink(path, "target")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(tmp, uid, gid)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(path.parent)


def token_status(acct: dict) -> dict:
    path = token_path(acct)
    info = {"token_file": acct.get("token_file"), "present": False}
    try:
        st = os.lstat(path)
    except OSError:
        return info
    info["present"] = stat.S_ISREG(st.st_mode)
    info["symlink"] = stat.S_ISLNK(st.st_mode)
    info["bytes"] = st.st_size
    info["mode"] = oct(st.st_mode & 0o777)
    return info


def readiness(cfg: dict):
    """Can the service start and serve: at least one enabled account with a non-empty
    token file, and only valid device keys (mirrors rotator.load_config, stricter on
    disabled/empty tokens)."""
    problems, warnings = [], []
    usable = []
    for acct in cfg["accounts"]:
        status = token_status(acct)
        if not status["present"]:
            warnings.append(f"account '{acct['name']}' has no token file ({acct.get('token_file')}); "
                            "it is skipped at startup")
        elif status.get("bytes") == 0:
            warnings.append(f"token file for account '{acct['name']}' is empty")
        elif acct.get("disabled"):
            warnings.append(f"account '{acct['name']}' is disabled")
        else:
            usable.append(acct["name"])
    if not usable:
        problems.append("no enabled account with a non-empty token file: sudo claude-rotate-admin add-token NAME")
    devices = cfg["devices"]
    if not devices:
        problems.append("no device key: sudo claude-rotate-admin add-user NAME")
    bad = [k for k, v in devices.items() if not (device_key(v) or "").strip()]
    if bad:
        problems.append(f"device(s) with an empty key: {', '.join(bad)}")
    placeholders = [k for k, v in devices.items() if PLACEHOLDER in (device_key(v) or "")]
    if placeholders:
        problems.append(f"placeholder device key(s) from the example config: {', '.join(placeholders)}; "
                        "remove them (remove-user) and use add-user")
    keys = [device_key(v) for v in devices.values() if device_key(v)]
    if len(set(keys)) != len(keys):
        problems.append("device keys are not unique")
    known = known_providers(cfg)
    keys_dir = API_KEYS if ACCESS.exists() else TOKENS
    try:
        sets = api_key_config.key_sets(cfg)
        shared = api_key_config.shared_key_files(cfg, sets, CONFIG.parent, STATE_DIR, keys_dir)
    except ValueError as exc:
        problems.append(str(exc))
        sets, shared = {}, []
    try:
        service_uid = service_ids()[0] if sets else None
    except Refused:
        service_uid = None
    for spec in sets.values():
        for name in spec["keys"]:
            path = keys_dir / api_key_config.token_name(name)
            status = token_status({"token_file": str(path)})
            if name in shared:
                warnings.append(f"{api_key_config.shared_key_message(name)} and will be skipped")
            elif (not status["present"] or status.get("mode") != "0o600" or not status.get("bytes")
                    or not inside_tokens_dir(path, keys_dir)):
                warnings.append(f"API key '{name}' needs a nonempty, regular 0600 token file and will be skipped")
            elif service_uid is not None and path.lstat().st_uid != service_uid:
                # A 0600 file the service cannot open is skipped like any other unusable key.
                warnings.append(f"API key '{name}' token file is not owned by the service user and will be skipped")
    account_names = {account["name"] for account in cfg["accounts"]}
    for k, v in devices.items():
        names = device_providers(v)
        if not isinstance(names, list) or not names or any(not isinstance(n, str) or n not in known for n in names) \
                or (isinstance(v, dict) and set(v) - {"key", "providers", "account_pin", "api_key_pins"}):
            problems.append(f"device '{k}': an object needs \"key\" and a nonempty \"providers\" list "
                            f"of names from: {', '.join(sorted(known))}")
        elif isinstance(v, dict):
            try:
                api_key_config.device_pins(v, names, sets)
            except ValueError as exc:
                problems.append(f"device '{k}': {exc}")
        if isinstance(v, dict) and "account_pin" in v:
            pin = device_pin(v)
            if (not valid_pin_shape(pin) or pin["account"] not in account_names
                    or not isinstance(names, list) or ANTHROPIC not in names):
                problems.append(f"device '{k}': account_pin needs a configured account, "
                                "mode strict or fallback, and the anthropic grant")
    return not problems, problems, warnings


def public_url(cfg: dict) -> str:
    url = cfg.get("public_url")
    return url if isinstance(url, str) and url else "http://<this-host>:8484"


def bind_address(cfg: dict):
    host = cfg.get("bind", "127.0.0.1")
    if not isinstance(host, str) or host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    port = cfg.get("port", 8484)
    return host, port if isinstance(port, int) else 8484


# ---------------------------------------------------------------- state (rotation)


def read_state():
    refuse_symlink(STATE, "state file")
    if not STATE.exists():
        return None
    statefile = statefile_module()
    try:
        state = json.loads(STATE.read_text())
        statefile.check_state(state)
    except statefile.NewerStateVersion as exc:
        raise Refused(f"{STATE} has state version {exc.version}, written by a newer release; on its next "
                      f"start the service will move it to {STATE.name}.newer-<time>, keep it, and start "
                      "with default rotation state. Move it back before starting the newer release again")
    except OSError as exc:
        raise Refused(f"{STATE} could not be read ({type(exc).__name__})")
    except (ValueError, RecursionError) as exc:
        reason = "not valid JSON" if isinstance(exc, (json.JSONDecodeError, RecursionError)) else str(exc)
        raise Refused(f"{STATE} is damaged ({reason}); on its next start the service will quarantine it "
                      f"as {STATE.name}.corrupt-<time> and start with default rotation state")
    return state


def default_state(cfg: dict) -> dict:
    # Same shape as rotator.load_state when no file exists.
    first = cfg["accounts"][0]["name"] if cfg["accounts"] else None
    return {"active_account": first, "accounts": {a["name"]: {} for a in cfg["accounts"]}, "events": []}


def write_state(state: dict):
    uid, gid = service_ids()
    if not STATE_DIR.exists():
        STATE_DIR.mkdir(mode=0o700)
        os.chown(STATE_DIR, uid, gid)
    refuse_symlink(STATE_DIR, "state directory")
    write_private_file(STATE, json.dumps(state, indent=2), 0o600, uid, gid)


def effective_utilization(info: dict, now: float):
    """(util_5h, util_7d) with a passed reset counting as zero, like rotator."""
    util_5h = info.get("util_5h", 0.0) or 0.0
    util_7d = info.get("util_7d", 0.0) or 0.0
    if info.get("reset_5h") and now >= info["reset_5h"]:
        util_5h = 0.0
    if info.get("reset_7d") and now >= info["reset_7d"]:
        util_7d = 0.0
    return util_5h, util_7d


CLAIM_LABELS = {"5h": "5h", "7d": "7d", "7d_oi": "Fable 7d"}
KNOWN_CLAIMS = {"5h": MODEL_FAMILIES, "7d": MODEL_FAMILIES, "7d_oi": ("fable",)}
CLAIM_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def state_number(value):
    return value if type(value) in (float, int) and 0 <= value < 1e15 else None


def object_fields(value):
    return value if isinstance(value, dict) else {}


def claim_status(value):
    return value if isinstance(value, str) and CLAIM_ID.fullmatch(value) else None


def status_claims(cfg: dict, info: dict, now: float) -> dict:
    thresholds = {"5h": cfg.get("switch_threshold", 0.8), "7d": cfg.get("switch_threshold_7d", 0.98),
                  "7d_oi": cfg.get("switch_threshold_7d", 0.98)}
    claims = info.get("claims")
    if not isinstance(claims, dict):
        claims = {claim: {"utilization": info.get(f"util_{claim}"), "reset": info.get(f"reset_{claim}"),
                          "seen_at": info.get("last_seen")}
                  for claim in ("5h", "7d") if state_number(info.get(f"util_{claim}")) is not None
                  or state_number(info.get(f"reset_{claim}"))}
    learned = object_fields(info.get("learned_claims"))
    result = {}
    for claim, reading in claims.items():
        if not CLAIM_ID.fullmatch(claim) or not isinstance(reading, dict):
            continue
        families = [f for f in MODEL_FAMILIES
                    if f in KNOWN_CLAIMS.get(claim, ())
                    or (isinstance(learned.get(f), list) and claim in learned[f])]
        reset = state_number(reading.get("reset")) or None
        utilization = state_number(reading.get("utilization"))
        status = claim_status(reading.get("status"))
        expired = reset is not None and reset <= now
        current = None if expired else utilization
        until = max(reset or 0, state_number(reading.get("recheck_at")) or 0)
        reason = None
        if until > now:
            if status == "rejected":
                reason = "rejected"
            elif utilization is not None and utilization >= 1:
                reason = "exhausted"
        result[claim] = {
            "label": CLAIM_LABELS.get(claim, claim), "families": list(families),
            "utilization": utilization, "effective_utilization": current, "reset": reset,
            "seen_at": state_number(reading.get("seen_at")), "status": status,
            "freshness": "awaiting_reading" if expired or (current is None and not status) else "current",
            "threshold": thresholds.get(claim), "block_reason": reason, "blocked_until": until if reason else None,
        }
    return result


def active_family_blocks(info: dict, now: float) -> dict:
    return {f: block for f, block in object_fields(info.get("blocks_by_family")).items()
            if f in MODEL_FAMILIES and isinstance(block, dict) and (state_number(block.get("until")) or 0) > now}


def claim_eligibility(claims: dict, blocks: dict, family: str) -> list:
    reasons = []
    for claim, reading in claims.items():
        if family not in reading["families"]:
            continue
        utilization = reading["effective_utilization"]
        threshold = reading["threshold"]
        if reading["block_reason"]:
            reasons.append(f"{claim} window is exhausted")
        elif threshold is not None and utilization is not None and utilization >= threshold:
            reasons.append(f"{claim} window at {utilization:.0%} (threshold {threshold:.0%})")
    if family in blocks:
        reasons.append(f"{family} temporarily blocked")
    return reasons


def account_unavailable(acct: dict, status: dict) -> list:
    reasons = []
    if acct.get("disabled"):
        reasons.append("disabled in config")
    if not status["present"]:
        reasons.append(f"token file {acct.get('token_file')} is missing")
    elif status.get("bytes") == 0:
        reasons.append("token file is empty")
    return reasons


def account_eligibility(cfg: dict, state, name: str, family: str = "default"):
    """Why an account cannot be made active, or [] when it can."""
    by_name = {a["name"]: a for a in cfg["accounts"]}
    acct = by_name.get(name)
    if acct is None:
        return [f"account '{name}' is not in the configuration"]
    reasons = account_unavailable(acct, token_status(acct))
    info = ((state or {}).get("accounts") or {}).get(name) or {}
    if isinstance(info, dict):
        if info.get("auth_failed") is True:
            reasons.append("token rejected upstream")
        now = time.time()
        reasons += claim_eligibility(status_claims(cfg, info, now), active_family_blocks(info, now), family)
    return reasons


# ---------------------------------------------------------------- activation


def activate(cfg: dict, *, restart: bool = True, what: str = "change") -> int:
    """Bring the unit in line with the configuration. Returns the exit code."""
    ready, problems, warnings = readiness(cfg)
    for warning in warnings:
        out(f"warning: {warning}")
    if not restart:
        out(f"{what} stored; NOT live until: sudo systemctl restart {UNIT_NAME}")
        return EXIT_OK
    if not systemctl_available() or not unit_installed():
        out(f"{what} stored; the systemd unit is not installed, so nothing is live. Run install.sh.")
        return EXIT_NOT_LIVE
    if not ready:
        active = is_active()
        result = systemctl("disable", "--now", UNIT_NAME)
        if result.returncode == 0:
            state = "stopped and disabled" if active else "left disabled"
            out(f"{what} stored; service {state}: setup needed")
        else:
            out(f"{what} stored; could not disable the service: {result.stderr.strip()}")
        for problem in problems:
            out(f"  - {problem}")
        return EXIT_SETUP_NEEDED
    if is_active():
        result = systemctl("restart", UNIT_NAME)
        verb = "restarted"
    else:
        result = systemctl("enable", "--now", UNIT_NAME)
        verb = "enabled and started"
    if result.returncode != 0 or not is_active():
        detail = (result.stderr or result.stdout).strip()
        out(f"{what} stored but NOT live: service {verb.split()[0]} FAILED"
            + (f": {detail}" if detail else "") + f"; {journal_hint()}")
        return EXIT_NOT_LIVE
    out(f"service {verb}: {what} is live")
    return EXIT_OK


# ---------------------------------------------------------------- commands


def ensure_tree(cfg_required=False):
    """Create or normalize /etc/claude-rotate with service-readable modes."""
    uid, gid = owner_uid(), service_ids()[1]
    for directory in (ETC, TOKENS):
        refuse_symlink(directory, "directory")
        if not directory.exists():
            directory.mkdir(mode=0o750)
        os.chown(directory, uid, gid)
        os.chmod(directory, 0o750)
    if CONFIG.exists():
        refuse_symlink(CONFIG, "config")
        os.chown(CONFIG, uid, gid)
        os.chmod(CONFIG, 0o640)
    for entry in TOKENS.iterdir():
        st = os.lstat(entry)
        if stat.S_ISLNK(st.st_mode):
            out(f"warning: {entry} is a symbolic link; left unchanged")
        elif stat.S_ISREG(st.st_mode) and not api_key_config.is_token_name(entry.name):
            os.chown(entry, uid, gid)
            os.chmod(entry, 0o640)


def cmd_init(args) -> int:
    with AdminLock():
        check_fixed_tree()
        ensure_tree()
        if CONFIG.exists():
            cfg = load_config()
            out(f"adopted existing {CONFIG}")
        else:
            if not EXAMPLE.is_file():
                raise Refused(f"{EXAMPLE} is missing; cannot create a default configuration")
            cfg = json.loads(EXAMPLE.read_text())
            cfg["accounts"] = []
            cfg["devices"] = {}
            cfg.setdefault("bind", "127.0.0.1")
            cfg.setdefault("public_url", "")
            write_config(cfg)
            out(f"created {CONFIG} with no accounts or devices")
        ready, problems, warnings = readiness(cfg)
        for warning in warnings:
            out(f"warning: {warning}")
        if ready:
            out("configuration complete")
            return EXIT_OK
        out("setup needed:")
        for problem in problems:
            out(f"  - {problem}")
        return EXIT_SETUP_NEEDED


def cmd_check(args) -> int:
    cfg = load_config()
    ready, problems, warnings = readiness(cfg)
    for warning in warnings:
        out(f"warning: {warning}")
    if ready:
        out("configuration complete")
        return EXIT_OK
    out("setup needed:")
    for problem in problems:
        out(f"  - {problem}")
    return EXIT_SETUP_NEEDED


def cmd_activate(args) -> int:
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        return activate(cfg, what="configuration")


def read_token(args, *, api_key=False) -> str:
    if args.token_file:
        source = Path(args.token_file)
        if not source.is_file():
            raise Refused(f"token file {source} is not a regular file")
        try:
            data = source.read_text()
        except UnicodeError:
            raise Refused("token file is not valid text") from None
    elif sys.stdin.isatty():
        if not api_key:
            out("Run `claude setup-token` in a browser session logged into that account.")
        data = getpass.getpass("Paste the API key (input hidden): " if api_key else
                               "Paste the sk-ant-oat01-... token here (input hidden): ")
    else:
        data = sys.stdin.read()
    token = data.strip()
    if not token:
        raise Refused("no token given (stdin was empty)")
    if api_key and (len(token) > 8192 or any(not 33 <= ord(ch) <= 126 for ch in token)):
        raise Refused("API key must be printable ASCII without spaces, at most 8192 bytes")
    if not api_key and (not token.startswith(TOKEN_PREFIX) or len(token) <= len(TOKEN_PREFIX)):
        raise Refused(f"token should start with {TOKEN_PREFIX}; nothing stored")
    if any(ch.isspace() or not ch.isprintable() for ch in token):
        raise Refused("token contains whitespace or non-printable characters; nothing stored")
    return token


def cmd_add_token(args) -> int:
    validate_name(args.name, "account name")
    token = read_token(args)
    uid, gid = owner_uid(), service_ids()[1]
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        if not TOKENS.is_dir():
            raise Refused(f"{TOKENS} is missing; run install.sh (or claude-rotate-admin init)")
        existing = next((a for a in cfg["accounts"] if a["name"] == args.name), None)
        if existing is not None:
            path = token_path(existing)
            if not inside_tokens_dir(path):
                raise Refused(f"account '{args.name}' uses token_file {existing['token_file']!r}, "
                              f"which is not a regular file inside {TOKENS}; fix the config first")
            write_private_file(path, token, 0o640, uid, gid)
            out(f"token for account '{args.name}' replaced ({path})")
            what = f"renewed token for '{args.name}'"
        else:
            path = TOKENS / f"{args.name}.token"
            if path.exists() or path.is_symlink():
                raise Refused(f"{path} already exists but no account uses it; remove it first")
            write_private_file(path, token, 0o640, uid, gid)
            cfg["accounts"].append({"name": args.name, "token_file": f"tokens/{args.name}.token"})
            write_config(cfg)
            out(f"account '{args.name}' added ({path})")
            what = f"account '{args.name}'"
        return activate(cfg, restart=not args.no_restart, what=what)


# ---------------------------------------------------------------- devices and API keys
# They live in the state directory (access.json, api-keys/), owned by the service user.
# With the service running and a panel PIN code set, a change goes through the gateway,
# which applies it at once; otherwise it is written here and the service restarted.


def ensure_state_dir():
    if not STATE_DIR.exists():
        uid, gid = service_ids()
        STATE_DIR.mkdir(mode=0o700, parents=True)  # parents only under a test prefix
        os.chown(STATE_DIR, uid, gid)
    refuse_symlink(STATE_DIR, "state directory")


def store_access(doc: dict, secrets_by_name=None, removed=()):
    """As the service user: write new API key secrets and delete removed ones, then
    access.json. A failure before access.json leaves a key listed but missing (rerun the
    removal) or a file no set lists (rerun the addition); neither exposes a secret."""
    ensure_state_dir()
    text = api_key_config.access_text(doc)

    def write():
        API_KEYS.mkdir(mode=0o700, exist_ok=True)
        for name, secret in (secrets_by_name or {}).items():
            install_credential_file(api_key_config.token_name(name), secret, API_KEYS, keep_previous=False)
        for name in removed:
            (API_KEYS / api_key_config.token_name(name)).unlink(missing_ok=True)
        install_credential_file(ACCESS.name, text, STATE_DIR, keep_previous=False)

    as_service(write)


def config_entries(raw: dict) -> dict:
    """config.json's own devices and api_key_sets, as written there."""
    return {field: raw[field] for field in api_key_config.ACCESS_FIELDS if field in raw}


def token_key_files() -> list:
    return sorted(path for path in TOKENS.iterdir()
                  if api_key_config.is_token_name(path.name) and not path.is_symlink() and path.is_file())


def digest(path: Path) -> str:
    """Of the key as the copy stores it: surrounding whitespace stripped. Any bytes, text or not."""
    return hashlib.sha256(read_regular(path, binary=True).strip()).hexdigest()


def new_backup(kind: str) -> Path:
    """A root-only directory holding config.json as it is now; unique even within one second."""
    backup = ETC / f"{kind}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    backup.mkdir(mode=0o700)
    write_private_file(backup / "config.json", CONFIG.read_text(), 0o600, owner_uid(), os.getegid())
    return backup


def read_record():
    if not MIGRATION.exists():
        return None
    try:
        record = json.loads(read_regular(MIGRATION))
        return record if isinstance(record, dict) and isinstance(record.get("backup"), str) else None
    except ValueError:
        return None


def write_record(backup: Path, raw: dict, finishing=False):
    """finishing: --finish has begun stripping config.json; a rerun completes it without comparing."""
    record = {"backup": backup.name, "entries": config_entries(raw),
              "keys": {path.name: digest(path) for path in token_key_files()}} | ({"finishing": True} if finishing else {})
    write_private_file(MIGRATION, json.dumps(record), 0o600, owner_uid(), os.getegid())


def access_differences(raw: dict, doc: dict) -> list:
    """What config.json (and tokens/) hold differently from access.json (and api-keys/), by name."""
    lines = []
    for field, what in (("devices", "device"), ("api_key_sets", "API key set")):
        mine, theirs = object_fields(raw.get(field)), doc[field]
        for name in sorted(set(mine) | set(theirs)):
            if name not in theirs:
                lines.append(f"{what} '{name}' only in config.json")
            elif name not in mine:
                lines.append(f"{what} '{name}' only in access.json")
            elif mine[name] != theirs[name]:
                lines.append(f"{what} '{name}' differs")
    for name, secret in copyable_keys(raw).items():  # what the copy would take; the rest only goes to the backup
        copy = API_KEYS / api_key_config.token_name(name)
        if not copy.is_file():
            lines.append(f"API key file {copy.name} only in tokens/")
        elif digest(copy) != hashlib.sha256(secret.encode()).hexdigest():
            lines.append(f"API key file {copy.name} differs")
    return lines


def finish_pending(raw: dict, record) -> bool:
    """An interrupted --finish, and nothing changed since: config.json's entries are gone or as
    recorded, and the key files left in tokens/ are the recorded ones. A rollback that restored
    config.json and changed it is compared like any other difference."""
    if not (record and record.get("finishing")):
        return False
    keys = record.get("keys") or {}
    return (config_entries(raw) in ({}, record.get("entries"))
            and all(keys.get(path.name) == digest(path) for path in token_key_files()))


def unchanged_since_copy(raw: dict, record) -> bool:
    return (record is not None and record.get("entries") == config_entries(raw)
            and record.get("keys") == {path.name: digest(path) for path in token_key_files()})


def copyable_keys(raw: dict, warn=False) -> dict:
    """The API key secrets in tokens/ the copy takes: listed in a set, usable, text."""
    cfg = load_config(overlay=False)
    doc = api_key_config.access_doc(raw)
    sets = api_key_config.key_sets(cfg | {field: doc[field] for field in api_key_config.ACCESS_FIELDS})
    shared = api_key_config.shared_key_files(cfg, sets, CONFIG.parent, STATE_DIR, TOKENS)
    secrets_by_name, files = {}, token_key_files()
    listed = {api_key_config.token_name(name) for spec in sets.values() for name in spec["keys"]}
    for path in files:
        if path.name not in listed and warn:
            out(f"warning: {path.name} is in no API key set; not copied (--finish moves it to the backup)")
    for spec in sets.values():
        for name in spec["keys"]:
            path = TOKENS / api_key_config.token_name(name)
            if path in files:
                try:
                    secret = None if name in shared or stat.S_IMODE(path.lstat().st_mode) != 0o600 \
                        else read_regular(path).strip()
                except Refused:
                    secret = None
                if secret is None and warn:
                    out(f"warning: API key '{name}' is not usable (shared, not mode 0600 or not text); not copied")
                elif secret is not None:
                    secrets_by_name[name] = secret
    return secrets_by_name


def copy_access(raw: dict) -> dict:
    """Write access.json and api-keys/ from config.json and tokens/, which stay as they are."""
    doc = api_key_config.access_doc(raw)
    secrets_by_name = copyable_keys(raw, warn=True)
    store_access(doc, secrets_by_name)
    if read_access() != doc or any(read_regular(API_KEYS / api_key_config.token_name(name)) != secret
                                   for name, secret in secrets_by_name.items()):
        raise Refused(f"{ACCESS} does not read back as written; config.json unchanged")
    return doc


CHOICE = ("choose with migrate-access --keep-access or --keep-config. --keep-access keeps access.json: the "
          "devices and keys a release with access.json runs on, and --finish moves config.json's copies to the "
          "backup. --keep-config replaces access.json and api-keys/ with config.json and tokens/: what an older "
          "release ran on")


def migrate_access(keep=None) -> bool:
    """Copy devices, grants, pins and API key sets from config.json, and the API key files from
    tokens/, to access.json and api-keys/. config.json and tokens/ stay as they are, so the
    previous release still starts; migrate-access --finish removes them once the new one runs.
    With both holding entries that differ, refuse unless keep says which wins."""
    raw = json.loads(CONFIG.read_text())
    present = config_entries(raw)
    if ACCESS.exists():
        if not present and not token_key_files():
            return False
        record, doc = read_record(), read_access()
        if finish_pending(raw, record):
            out("an interrupted migrate-access --finish is pending: rerun it once this release runs")
            return False
        differences = [] if unchanged_since_copy(raw, record) else access_differences(raw, doc)
        if not differences:
            return False
        if keep is None:
            raise Refused("config.json and access.json both hold devices or API keys, and they differ:\n  "
                          + "\n  ".join(differences) + "\n" + CHOICE + "; nothing changed")
        if keep == "config" and not object_fields(raw.get("devices")):
            raise Refused("config.json lists no devices: --keep-config would revoke every key; nothing changed")
        backup = new_backup("pre-access")
        if keep == "config":
            write_private_file(backup / "access.json", api_key_config.access_text(doc), 0o600, owner_uid(),
                               os.getegid())
            copy_access(raw)
            listed = {api_key_config.token_name(name) for spec in object_fields(raw.get("api_key_sets")).values()
                      if isinstance(spec, dict) for name in spec.get("keys") or ()}
            stale = [p for p in API_KEYS.iterdir() if api_key_config.is_token_name(p.name) and p.name not in listed]
            if stale:  # keys config.json no longer lists: out of api-keys/, kept in the backup
                (backup / "api-keys").mkdir(mode=0o700)
                for path in stale:
                    os.rename(path, backup / "api-keys" / path.name)
                fsync_dir(API_KEYS)
            out(f"access.json and api-keys/ replaced from config.json and tokens/; the previous access.json "
                f"and any key no longer listed are in {backup}")
            if systemctl_available() and is_active():  # the running gateway still holds the old tables
                write_record(backup, raw)
                activate(load_config(), what="access.json from config.json")
                return True
        else:
            out(f"access.json kept; config.json's differing copies stay until --finish moves them to {backup}")
        write_record(backup, raw)
        return True
    if not present and not token_key_files():
        return False
    backup = new_backup("pre-access")
    write_record(backup, raw)
    copy_access(raw)
    out(f"copied devices and API key sets to {ACCESS}, API keys to {API_KEYS}; config.json and tokens/ "
        f"are unchanged until migrate-access --finish (backup in {backup})")
    return True


def finish_migration() -> bool:
    """After the new release has started: take the copies out of config.json and move the API
    key files from tokens/ into the copy step's backup directory."""
    if not ACCESS.exists():
        raise Refused("no access.json: run claude-rotate-admin migrate-access first")
    raw = json.loads(CONFIG.read_text())
    keys = token_key_files()
    record = read_record()
    if not config_entries(raw) and not keys:
        MIGRATION.unlink(missing_ok=True)
        return False
    finishing = finish_pending(raw, record)
    if not finishing and not unchanged_since_copy(raw, record) and (
            differences := access_differences(raw, read_access())):
        raise Refused("config.json changed since the copy to access.json:\n  " + "\n  ".join(differences)
                      + "\n" + CHOICE + "; nothing changed")
    backup = ETC / record["backup"] if record and (ETC / record["backup"]).is_dir() else new_backup("pre-access")
    if not finishing:
        write_record(backup, raw, finishing=True)  # a rerun after a kill below completes without comparing
    write_config(raw, entries={})
    if keys:
        (backup / "tokens").mkdir(mode=0o700, exist_ok=True)
        for path in keys:
            os.rename(path, backup / "tokens" / path.name)
        fsync_dir(TOKENS)
    MIGRATION.unlink(missing_ok=True)
    out(f"config.json no longer lists devices or API key sets; its previous copy and the API key files from "
        f"tokens/ are in {backup}")
    return True


def revert_migration() -> bool:
    """Back to a release older than access.json: config.json gets access.json's devices, grants,
    pins and API key sets (changes since the upgrade included) and tokens/ the API keys; then
    access.json moves aside, so a later upgrade copies afresh."""
    if not ACCESS.exists():
        return False
    if systemctl_available() and is_active():
        raise Refused(f"stop the service first: sudo systemctl stop {UNIT_NAME}; nothing changed")
    doc, raw = read_access(), json.loads(CONFIG.read_text())
    backup = new_backup("pre-revert")
    uid, gid = service_ids()
    for path in sorted(API_KEYS.iterdir()) if API_KEYS.is_dir() else ():
        if api_key_config.is_token_name(path.name) and not path.is_symlink() and path.is_file():
            write_private_file(TOKENS / path.name, read_regular(path), 0o600, uid, gid)
    # An older release needs the upstream of an openrouter set and refuses one on anthropic or openai.
    write_config(raw, entries={"devices": doc["devices"],
                               "api_key_sets": api_key_config.older_release_sets(doc["api_key_sets"])})
    stamp = f"reverted-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    aside = ACCESS.with_name(f"{ACCESS.name}.{stamp}")
    if API_KEYS.is_dir():
        os.rename(API_KEYS, API_KEYS.with_name(f"{API_KEYS.name}.{stamp}"))  # a later copy starts clean
    os.rename(ACCESS, aside)
    fsync_dir(STATE_DIR)
    MIGRATION.unlink(missing_ok=True)
    out(f"config.json and tokens/ hold the devices and API keys again (previous config.json in {backup}); "
        f"access.json moved to {aside}")
    return True


def cmd_migrate_access(args) -> int:
    with AdminLock():
        check_fixed_tree()
        if args.revert:
            done = revert_migration()
        elif args.finish:
            done = finish_migration()
        else:
            done = migrate_access("config" if args.keep_config else "access" if args.keep_access else None)
        if not done:
            out("nothing to migrate" if not args.revert else "nothing to revert: no access.json")
    return EXIT_OK


def live_admin(cfg: dict) -> bool:
    return "panel_pin_hash" in cfg and panel_key(cfg) is not None and systemctl_available() and is_active()


def change_access(args, body: dict, what: str, read_secret=None) -> tuple[dict, int | None]:
    """Run one api_key_config action; returns its result and, when stored here rather than
    by the gateway, the activation's exit code."""
    with AdminLock():
        check_fixed_tree()
        if not ACCESS.exists():
            api_key_config.apply(load_config(), dict(body))  # a refusal writes nothing, not even the copy
            migrate_access()  # a copy: config.json keeps its entries until migrate-access --finish
        cfg, secret = load_config(), None
        if args.offline:
            out("--offline: the files are written here and the service restarted to load them")
        elif live_admin(cfg):
            pin = read_line("Panel PIN code: ", secret=True)
            secret = read_secret() if read_secret else None
            payload, why = live_change(cfg, body, pin, secret)
            if why is None:
                return payload | {"live": True}, None
            # Root is not bound by the panel's PIN throttle or its own rules: do it here instead.
            out(f"warning: {why}; the files are written here and the service restarted instead")
        result = api_key_config.apply(cfg, body)
        if not result["changed"]:
            return result, None
        if secret is None and read_secret:
            secret = read_secret()
        store_access(api_key_config.access_doc(cfg), {result["api_key"]: secret} if secret else None,
                     [result["api_key"]] if body["action"] == "remove_api_key" else ())
        return result | {"cfg": cfg}, -1


def live_change(cfg: dict, body: dict, pin: str, secret) -> tuple[dict | None, str | None]:
    """The gateway's answer, or why the change should be made here instead."""
    # The panel will not revoke the device it runs as, nor its anthropic grant: act as another one then.
    target = body.get("device") if body["action"] == "remove_device" or (
        body["action"] == "ungrant" and ANTHROPIC in (body.get("providers") or ())) else None
    key = panel_key(cfg, avoid=target)
    if key is None:
        return None, f"no other device with the anthropic grant to reach the gateway as, '{target}' being the last"
    try:
        cookie = unlock_cookie(cfg, pin, key)
    except Throttled as exc:
        return None, f"the gateway refuses panel PIN codes for now (PIN lockout: {exc})"
    status, payload, _ = gateway_post(cfg, "/rotate/access", body | {"confirm": True}
                                      | ({"secret": secret} if secret is not None else {}), cookie, key)
    if status == 409 and payload.get("reason") in ("own_device", "last_admin"):
        return None, f"the panel refuses this ({payload.get('error')})"
    if status != 200 or not isinstance(payload.get("message"), str):
        raise Refused(f"{payload.get('error') or f'the gateway answered HTTP {status}'}")
    return payload, None


def finish_access(args, result: dict, code, what: str) -> int:
    if result.get("live"):
        out(f"gateway updated: {what} is live" if result.get("changed") is not False
            else result["message"] + " (no change)")
        return EXIT_OK
    if code is None:
        return EXIT_OK
    return activate(result["cfg"], restart=not args.no_restart, what=what)


def cmd_add_api_key(args) -> int:
    validate_name(args.set_name, "API key set name")
    validate_name(args.name, "API key name")
    body = {"action": "add_api_key", "set": args.set_name, "api_key": args.name}
    body |= {k: v for k, v in (("provider", args.provider), ("upstream", args.upstream)) if v is not None}
    what = f"API key '{args.name}' in '{args.set_name}'"
    result, code = change_access(args, body, what, lambda: read_token(args, api_key=True))
    if result.get("set_created"):
        out(f"new API key set '{args.set_name}': {result.get('provider')} at {result.get('upstream')}")
    return finish_access(args, result, code, what)


def cmd_remove_api_key(args) -> int:
    validate_name(args.set_name, "API key set name")
    validate_name(args.name, "API key name")
    what = f"removal of API key '{args.name}'"
    body = {"action": "remove_api_key", "set": args.set_name, "api_key": args.name}
    return finish_access(args, *change_access(args, body, what), what)


def change_api_key_pin(args, *, remove=False) -> int:
    validate_name(args.name, "device name")
    body = ({"action": "unpin_key_set", "device": args.name, "provider": args.provider} if remove
            else {"action": "pin_key_set", "device": args.name, "set": args.set_name})
    what = f"API key pins for '{args.name}'"
    return finish_access(args, *change_access(args, body, what), what)


def print_device_block(cfg: dict, name: str, key: str, names=(ANTHROPIC,)):
    for line in api_key_config.device_lines(cfg, name, key, names):
        out(line)


def cmd_add_user(args) -> int:
    validate_name(args.name, "device name")
    body = {"action": "add_device", "device": args.name}
    if args.providers is not None:
        body |= {"providers": parse_providers(args.providers), "what": "--providers"}
    what = f"key for '{args.name}'"
    result, code = change_access(args, body, what)
    for name in result.get("removed_placeholders", ()):
        out(f"removed placeholder device '{name}' from the example config")
    if result.get("live"):
        for line in result["lines"]:
            out(line)
    else:
        print_device_block(result["cfg"], args.name, result["key"], result["providers"])
    return finish_access(args, result, code, what)


def change_grants(args, grant: bool) -> int:
    """grant/revoke: add or remove providers on an existing device, keeping its key."""
    validate_name(args.name, "device name")
    body = {"action": "grant" if grant else "ungrant", "device": args.name,
            "providers": parse_providers(args.providers), "what": "PROVIDERS"}
    what = f"grants for '{args.name}'"
    result, code = change_access(args, body, what)
    out(result["message"])
    return finish_access(args, result, code, what)


def cmd_grant(args) -> int:
    return change_grants(args, grant=True)


def cmd_revoke(args) -> int:
    return change_grants(args, grant=False)


def change_device_pin(args, pin: dict | None) -> int:
    validate_name(args.name, "device name")
    body = ({"action": "pin_account", "device": args.name} | pin if pin is not None
            else {"action": "unpin_account", "device": args.name})
    what = f"account pin for '{args.name}'"
    result, code = change_access(args, body, what)
    if not result["changed"]:
        out(result["message"])
    return finish_access(args, result, code, what)


def cmd_pin_device(args) -> int:
    return change_device_pin(args, {"account": args.account, "mode": args.mode})


def cmd_unpin_device(args) -> int:
    return change_device_pin(args, None)


def cmd_remove_user(args) -> int:
    validate_name(args.name, "device name")
    what = f"revocation of '{args.name}'"
    result, code = change_access(args, {"action": "remove_device", "device": args.name}, what)
    out(f"device '{args.name}' removed from the configuration")
    return finish_access(args, result, code, what)


def read_credential(args) -> str:
    if args.file:
        refuse_symlink(Path(args.file), "credential file")
        try:
            with open(args.file, "rb") as handle:
                data = handle.read(CRED_MAX_BYTES + 1)
        except OSError as exc:
            raise Refused(f"cannot read {args.file} ({exc.strerror or type(exc).__name__}); nothing changed")
    elif sys.stdin.isatty():
        raise Refused("pass --file FILE or pipe the credential file in; nothing changed")
    else:
        data = sys.stdin.buffer.read(CRED_MAX_BYTES + 1)
    if len(data) > CRED_MAX_BYTES:
        raise Refused("the credential file is too large to be one; nothing changed")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the credential file is not UTF-8 JSON; nothing changed")


def install_credential_file(name: str, data: str, directory: Path = CREDENTIALS, keep_previous=True):
    """Runs as the service user (see as_service): directory/<name> replaced
    atomically, by default the previous file kept as <name>.prev. Every step works relative
    to one descriptor of the directory, so the directory synced is the one written."""
    directory.mkdir(mode=0o700, exist_ok=True)
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                live = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                live = None
            if keep_previous and live is not None and stat.S_ISREG(live.st_mode):
                try:
                    os.unlink(name + ".prev", dir_fd=dfd)
                except FileNotFoundError:
                    pass
                os.chmod(name, 0o600, dir_fd=dfd)  # the backup shares its mode
                os.link(name, name + ".prev", src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except FileNotFoundError:
                pass
            raise
        try:
            os.fsync(dfd)
        except OSError as exc:
            raise NotDurable(f"the directory could not be synced ({exc.strerror or type(exc).__name__})")
    finally:
        os.close(dfd)


def as_service(action):
    """Run action() in a child with the service's uid and gid. The state directory
    belongs to the service user, who could swap its entries between root's checks and
    root's writes; as that user, a swapped entry only redirects its own writes."""
    uid, gid = service_ids()
    rfd, wfd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(rfd)
        code = 0
        try:
            if os.geteuid() == 0:
                os.setgroups([])
                os.setgid(gid)
                os.setuid(uid)
            action()
        except BaseException as exc:
            os.write(wfd, f"{type(exc).__name__}: {exc}".encode()[:2000])
            code = 2 if isinstance(exc, NotDurable) else 1
        finally:
            os._exit(code)
    os.close(wfd)
    with os.fdopen(rfd, "rb") as pipe:
        message = pipe.read().decode(errors="replace")
    _, status = os.waitpid(pid, 0)
    if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 2:
        raise NotDurable(message.partition(": ")[2])
    if status != 0:
        raise Refused(message or "the child process failed")


CODEX_ISSUER = "https://auth.openai.com"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"  # Codex CLI's public OAuth client


def jwt_exp(token: str):
    """The exp claim of a JWT, read without checking the signature, or None."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, RecursionError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return int(exp) if type(exp) in (int, float) and math.isfinite(exp) and 0 < exp < 1e12 else None


def codex_record(auth) -> dict:
    """The record the gateway keeps from the auth.json of a `codex login`: the two tokens,
    the client and account ids and the expiry, nothing else (not the id token, not an
    API key the file may hold)."""
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens[k].strip()
                                               for k in ("access_token", "refresh_token", "account_id")):
        raise Refused("this is not the auth.json of a ChatGPT `codex login`: it lacks tokens.access_token, "
                      "refresh_token or account_id; nothing changed")
    provenance = tokens.get("oauth_provenance") if isinstance(tokens.get("oauth_provenance"), dict) else {}
    if provenance.get("issuer") not in (None, CODEX_ISSUER):
        raise Refused(f"the login was issued by {provenance.get('issuer')!r}, not {CODEX_ISSUER}; nothing changed")
    exp = jwt_exp(tokens["access_token"])
    if exp is None:
        raise Refused("the login's access token has no readable expiry; nothing changed")
    client_id = provenance.get("client_id")
    now = int(time.time())
    return {"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"],
            "client_id": client_id if isinstance(client_id, str) and client_id.strip() else CODEX_CLIENT_ID,
            "account_id": tokens["account_id"], "expires_at": exp, "source": "codex login",
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now)), "refresh_saved_at": now}


def cmd_install_credential(args) -> int:
    """Install a Sign in with ChatGPT credential made by siwc_login.py, or with --images
    the auth.json of a `codex login` for the provider's image requests. It goes to the
    state directory, written as the service user, because the service rewrites it at
    every refresh. The service is brought to a stopped state first so it cannot
    overwrite the new file with a refresh of the old one, and is started again whether
    or not the installation worked."""
    validate_name(args.provider, "provider name")
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        spec = (cfg.get("providers") or {}).get(args.provider)
        if not isinstance(spec, dict) or spec.get("kind") != "openai-siwc":
            raise Refused(f"'{args.provider}' is not an openai-siwc provider in {CONFIG}; nothing changed")
        data = read_credential(args)
        try:
            rec = json.loads(data)
        except ValueError:
            raise Refused("the credential is not JSON; nothing changed")
        if args.images:
            data = json.dumps(codex_record(rec), indent=2) + "\n"
        elif isinstance(rec, dict) and isinstance(rec.get("tokens"), dict):
            raise Refused("this is the auth.json of a `codex login`; for image generation install it "
                          "with --images; nothing changed")
        elif not isinstance(rec, dict) or type(rec.get("expires_at")) not in (int, float) \
                or not math.isfinite(rec["expires_at"]) or not all(
                isinstance(rec.get(k), str) and rec[k].strip() for k in ("access_token", "refresh_token", "client_id")):
            raise Refused("the credential lacks access_token, refresh_token, client_id or expires_at; nothing changed")
        filename = f"{args.provider}{'.codex' if args.images else ''}.json"
        what = f"images login for '{args.provider}'" if args.images else f"credential for '{args.provider}'"
        refuse_symlink(STATE_DIR, "state directory")
        if not STATE_DIR.exists():
            uid, gid = service_ids()
            STATE_DIR.mkdir(mode=0o700)
            os.chown(STATE_DIR, uid, gid)
        stopped_by_us = False

        def restore():
            if not stopped_by_us:
                return "the service was not running"
            started = systemctl("start", UNIT_NAME, timeout=120)
            if started.returncode == 0 and active_state() == "active":
                return "service started again"
            return f"service start FAILED; {journal_hint()}"

        if systemctl_available() and unit_installed():
            before = active_state()
            if before not in QUIESCENT:
                # activating and auto-restart can start a process that refreshes too
                stopped = systemctl("stop", UNIT_NAME, timeout=120)
                after = active_state()
                # Stopped is what counts, even if systemctl stop reported an error; a unit
                # that is still up was not stopped by us and is left as it is.
                if after not in QUIESCENT:
                    detail = (stopped.stderr or stopped.stdout).strip()
                    raise Refused(f"could not bring {UNIT_NAME} to a stopped state (was {before}, now {after}"
                                  + (f": {detail}" if detail else "") + "); credential not installed")
                stopped_by_us = True
        live = CREDENTIALS / filename
        try:  # for the message only: install_credential_file decides as the service user
            replacing = stat.S_ISREG(os.lstat(live).st_mode)
        except OSError:
            replacing = False
        try:
            as_service(lambda: install_credential_file(filename, data if data.endswith("\n") else data + "\n"))
        except NotDurable as exc:
            code = activate(cfg, what=what)
            err(f"warning: the new credential is in place as {live} and is the one the service reads, "
                f"but {exc}: a power loss before the disk catches up could bring back the previous "
                "file. Check the disk, then run install-credential again with the same file.")
            return code if code != EXIT_OK else EXIT_REFUSED
        except (Refused, OSError) as exc:  # OSError: pipe() or fork() in this process
            err(f"error: credential NOT installed ({exc}); {restore()}")
            return EXIT_REFUSED
        except BaseException:
            err(f"error: install-credential interrupted; {restore()}")
            raise
        out(f"{what} installed as {live} (owner {SERVICE_USER}, mode 600"
            + ("; the previous one kept as .prev" if replacing else "") + "). "
            "Delete the file you installed from.")
        if args.images and spec.get("images") is not True:
            out(f"note: image generation stays off until the provider entry has \"images\": true")
        return activate(cfg, what=what)


def cmd_remove_token(args) -> int:
    validate_name(args.name, "account name")
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        acct = next((a for a in cfg["accounts"] if a["name"] == args.name), None)
        if acct is None:
            raise Refused(f"account '{args.name}' does not exist; nothing changed")
        pins = [name for name, entry in cfg["devices"].items()
                if isinstance(pin := device_pin(entry), dict) and pin.get("account") == args.name]
        if pins:
            raise Refused(f"account '{args.name}' is pinned by {', '.join(pins)}; reassign or unpin them first")
        cfg["accounts"] = [a for a in cfg["accounts"] if a["name"] != args.name]
        write_config(cfg)
        path = token_path(acct)
        if inside_tokens_dir(path) and path.is_file():
            path.unlink()
            out(f"account '{args.name}' removed; deleted {path}")
        else:
            out(f"account '{args.name}' removed; token file {acct.get('token_file')!r} left in place "
                f"(not a regular file inside {TOKENS})")
        return activate(cfg, restart=not args.no_restart, what=f"removal of '{args.name}'")


def cmd_set_url(args) -> int:
    url = args.url.strip()
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or any(ch.isspace() for ch in url):
        raise Refused("URL must look like https://host[:port] (http or https); nothing changed")
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        cfg["public_url"] = url.rstrip("/")
        write_config(cfg)
    out(f"public_url set to {cfg['public_url']} (used in the add-user instructions; no restart needed)")
    return EXIT_OK


def choose_rotate_target(cfg: dict, state, requested):
    """Pick a target that can move at least one family route."""
    names = [a["name"] for a in cfg["accounts"]]
    if not names:
        raise Refused("no accounts configured; nothing changed")
    current = (state or {}).get("active_account")
    if current not in names:
        current = default_state(cfg)["active_account"]
    if requested:
        validate_name(requested, "account name")
        if requested not in names:
            raise Refused(f"account '{requested}' is not in the configuration; nothing changed")
        eligible = eligible_routes(cfg, state, requested)
        if not eligible:
            reasons = account_eligibility(cfg, state, requested)
            raise Refused(f"account '{requested}' cannot be made active: {'; '.join(reasons)}; nothing changed")
        if not moving_routes(state, current, requested, eligible):
            raise Refused(f"account '{requested}' is already active for every eligible family; nothing changed")
        return current, requested
    start = names.index(current) + 1 if current in names else 0
    report = []
    for name in names[start:] + names[:start]:
        eligible = eligible_routes(cfg, state, name)
        if moving_routes(state, current, name, eligible):
            return current, name
        reason = ("already active for every eligible family" if eligible
                  else "; ".join(account_eligibility(cfg, state, name)))
        report.append(f"{name}: {reason}")
    raise Refused("no other eligible account; nothing changed" + (": " + " | ".join(report) if report else ""))


def eligible_routes(cfg: dict, state, target: str) -> list:
    return [family for family in MODEL_FAMILIES if not account_eligibility(cfg, state, target, family)]


def moving_routes(state, current: str, target: str, eligible: list) -> list:
    routes = (state or {}).get("routes", {})
    return [family for family in eligible if routes.get(family, {}).get("active_account", current) != target]


def cmd_rotate(args) -> int:
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        # Refusals are decided before the service is touched.
        current, target = choose_rotate_target(cfg, read_state(), args.account)
        managed = systemctl_available() and unit_installed()
        stopped_by_us = False
        if managed:
            before = active_state()
            if before not in QUIESCENT:
                # Any state but inactive/failed (including activating/auto-restart) can
                # start a process that would overwrite the file we are about to write.
                stopped = systemctl("stop", UNIT_NAME, timeout=120)
                stopped_by_us = True
                after = active_state()
                if stopped.returncode != 0 or after not in QUIESCENT:
                    detail = (stopped.stderr or stopped.stdout).strip()
                    raise Refused(f"could not bring {UNIT_NAME} to a stopped state (was {before}, now {after}"
                                  + (f": {detail}" if detail else "") + "); rotation state unchanged")

        def restore():
            if not stopped_by_us:
                return "the service was not running"
            started = systemctl("start", UNIT_NAME, timeout=120)
            if started.returncode == 0 and active_state() == "active":
                return "service started again"
            return f"service start FAILED; {journal_hint()}"

        try:
            # The shutdown drain may have saved newer state: decide again from the file.
            state = read_state()
            eligible = eligible_routes(cfg, state, target)
            if not eligible:
                reasons = account_eligibility(cfg, state, target)
                raise Refused(f"account '{target}' is no longer eligible after the service drained: "
                              f"{'; '.join(reasons)}; rotation state unchanged")
            current = (state or {}).get("active_account") or current
            changes = moving_routes(state, current, target, eligible)
            if not changes:
                raise Refused(f"account '{target}' is already active for every eligible family after the service "
                              "drained; rotation state unchanged")
            if state is None:
                state = default_state(cfg)
            if not isinstance(state.get("accounts"), dict):
                state["accounts"] = {}
            if not isinstance(state.get("events"), list):
                state["events"] = []
            previous = state.get("active_account")
            now = time.time()
            routes = state.setdefault("routes", {})
            scope = "active account" if "default" in changes else "Fable active account"
            display_previous = previous if "default" in changes else routes.get("fable", {}).get("active_account", previous)
            legacy_manual = previous if state.get("pinned") == previous else None
            last_switch = state.get("last_switch_ts")
            if type(last_switch) not in (int, float) or not 0 <= last_switch < 1e15:
                last_switch = 0
            for family in MODEL_FAMILIES:
                route = routes.setdefault(family, {"active_account": previous or current,
                                                   "last_switch_ts": last_switch,
                                                   "manual_account": legacy_manual})
                source = route["active_account"]
                if family not in changes:
                    continue
                route.update(active_account=target, last_switch_ts=now, manual_account=None)
                util = effective_utilization(state["accounts"].get(source) or {}, now)[0]
                state["events"].append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "type": "switch", "family": family,
                                        "from": source, "to": target, "reason": "manual", "util": util})
            default = routes["default"]
            state.update(active_account=default["active_account"], last_switch_ts=default["last_switch_ts"])
            if default.get("manual_account"):
                state["pinned"] = default["manual_account"]
            else:
                state.pop("pinned", None)
            state["events"] = state["events"][-200:]
            write_state(state)
        except Refused as exc:
            err(f"error: {exc} ({restore()})")
            return EXIT_REFUSED
        except OSError as exc:
            out(f"could not write {STATE} ({exc}); active account unchanged ({restore()})")
            return EXIT_NOT_LIVE
        except BaseException:
            err(f"error: unexpected failure before the state was written ({restore()})")
            raise
        if not stopped_by_us:
            out(f"{scope} set to '{target}' (was '{display_previous}'); the service is not running, "
                "so it applies at the next start")
            return EXIT_OK
        note = restore()
        if note != "service started again":
            out(f"state now names '{target}' (was '{display_previous}') but the {note}")
            return EXIT_NOT_LIVE
        out(f"{scope} is now '{target}' (was '{display_previous}'); service restarted. "
            f"The switch cooldown ({cfg.get('switch_cooldown_s', 300)} s) applies; quota exhaustion "
            "or a disabled account can still move traffic immediately.")
        return EXIT_OK


# ---------------------------------------------------------------- status


def panel_key(cfg: dict, avoid=None):
    # The panel endpoints need a key with the Claude grant; avoid: a device not to act as.
    keys = [device_key(v) for name, v in cfg["devices"].items() if (device_key(v) or "").strip()
            and PLACEHOLDER not in device_key(v) and isinstance(names := device_providers(v), list)
            and ANTHROPIC in names and name != avoid]
    return keys[0] if keys else None


def live_status(cfg: dict, path="/rotate/status"):
    keys = [key] if (key := panel_key(cfg)) else []
    if not keys:
        return None, "no device key available for an authenticated query"
    host, port = bind_address(cfg)
    url = f"http://{host}:{port}{path}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {keys[0]}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 loopback only
            payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                return None, "expected a status object"
            return payload, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"


# ---------------------------------------------------------------- usage resets

RESET_TYPES = ("5h", "weekly", "fable")
RESET_LABELS = {"5h": "5h", "weekly": "weekly", "fable": "Fable"}
PANEL_PIN_ITERATIONS = 600_000
PANEL_PIN = re.compile(r"[0-9]{6,64}")
UNLOCK_COOKIE = "claude_rotate_unlock"
USAGE_RESETS = STATE_DIR / "usage_resets.json"


def valid_panel_pin(pin) -> bool:
    return isinstance(pin, str) and PANEL_PIN.fullmatch(pin) is not None


def make_panel_pin_hash(pin: str) -> str:
    """What the gateway's parse_panel_pin_hash reads: pbkdf2_sha256$ITERATIONS$SALT$DIGEST."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, PANEL_PIN_ITERATIONS)
    return f"pbkdf2_sha256${PANEL_PIN_ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def read_line(prompt: str, secret=False) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(prompt) if secret else input(prompt)
    out(prompt.rstrip())  # piped input, as in tests
    return sys.stdin.readline().rstrip("\r\n")


def cmd_set_panel_pin(args) -> int:
    pin = read_line("New panel PIN code (at least 6 digits): ", secret=True)
    if not valid_panel_pin(pin):
        raise Refused("the panel PIN code must be at least 6 digits (0-9) and at most 64; nothing changed")
    if read_line("Enter it again: ", secret=True) != pin:
        raise Refused("the two entries differ; nothing changed")
    value = make_panel_pin_hash(pin)
    with AdminLock():
        check_fixed_tree()
        cfg = load_config()
        cfg["panel_pin_hash"] = value
        write_config(cfg)
        return activate(cfg, restart=not args.no_restart, what="panel PIN code")


def parse_expires(text: str) -> float:
    """ISO 8601 with an offset, or YYYY-MM-DD HH:MM in this host's local zone."""
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()  # naive: local time
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise Refused(f"EXPIRES {text!r} is neither ISO 8601 with an offset nor YYYY-MM-DD HH:MM") from None
    if parsed.tzinfo is None:
        raise Refused(f"EXPIRES {text!r} needs an offset such as +01:00 or Z, or the form YYYY-MM-DD HH:MM "
                      "for this server's local time")
    return parsed.timestamp()


def expires_text(ts: float) -> tuple[str, str]:
    return (datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z"))


def gateway_post(cfg: dict, path: str, body: dict, cookie=None, key=None):
    """POST same-origin JSON to the gateway over loopback; returns (status, payload, headers)."""
    key = key or panel_key(cfg)
    if not key:
        raise Refused("no device key with the anthropic grant to reach the gateway")
    host, port = bind_address(cfg)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    request = urllib.request.Request(f"http://{host}:{port}{path}", data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 loopback only
            status, raw, answer_headers = response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        status, raw, answer_headers = exc.code, exc.read(), exc.headers
    except (urllib.error.URLError, OSError) as exc:
        raise Refused(f"the gateway did not answer on {host}:{port} ({type(exc).__name__}); is the service running?")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        payload = None
    return status, payload if isinstance(payload, dict) else {}, answer_headers


def unlock_cookie(cfg: dict, pin: str | None = None, key=None) -> str:
    if pin is None:
        pin = read_line("Panel PIN code: ", secret=True)
    status, payload, headers = gateway_post(cfg, "/rotate/unlock", {"pin": pin}, key=key)
    if status == 429:
        raise Throttled(f"{payload.get('error') or 'locked out'}")
    if status != 200:
        raise Refused(f"{payload.get('error') or f'unlock refused (HTTP {status})'}; nothing changed")
    jar = http.cookies.SimpleCookie()
    for value in headers.get_all("Set-Cookie") or []:
        jar.load(value)
    if UNLOCK_COOKIE not in jar:
        raise Refused("the gateway sent no unlock cookie; nothing changed")
    return f"{UNLOCK_COOKIE}={jar[UNLOCK_COOKIE].value}"


def reset_write(cfg: dict, path: str, body: dict) -> tuple[dict, str | None]:
    """The gateway's answer, and why it was not saved when it holds the change in memory only."""
    cookie = unlock_cookie(cfg)
    status, payload, _ = gateway_post(cfg, path, body, cookie)
    if status == 500 and payload.get("reason") == "storage":
        return payload, str(payload.get("storage_error") or "usage_resets.json could not be written")
    if status != 200:
        raise Refused(f"{payload.get('error') or f'HTTP {status}'}; nothing changed")
    return payload, None


def not_saved(what: str, why: str) -> int:
    err(f"{what} in memory, not saved: {why}; lost if the gateway restarts")
    return EXIT_REFUSED


def reset_rows(cfg: dict):
    """The usage resets from the running gateway, else from its file; and where they came from."""
    live, problem = live_status(cfg)
    if live is not None and isinstance(live.get("usage_resets"), list):
        return [r for r in live["usage_resets"] if isinstance(r, dict)], "live"
    try:
        data = json.loads(USAGE_RESETS.read_text())
        rows = data.get("resets") if isinstance(data, dict) else None
    except FileNotFoundError:
        rows = []
    except (OSError, ValueError) as exc:
        raise Refused(f"the gateway did not answer ({problem}) and {USAGE_RESETS} is unreadable ({exc})")
    return [r for r in rows or [] if isinstance(r, dict)], f"{USAGE_RESETS} (the gateway did not answer: {problem})"


def reset_name(rec: dict) -> str:
    return f"{RESET_LABELS.get(rec.get('type'), rec.get('type'))} reset of {rec.get('target')}"


def reset_line(rec: dict, now: float) -> str:
    expires = rec.get("expires_at")
    when = fmt_time(expires) if isinstance(expires, (int, float)) else "?"
    if rec.get("status") == "pending" and isinstance(expires, (int, float)):
        state = f"in {fmt_duration(max(0, expires - now))}"
    else:
        state = str(rec.get("status"))
    note = f"  {rec['note']}" if isinstance(rec.get("note"), str) and rec["note"] else ""
    return f"{rec.get('id')}  {reset_name(rec)}  expires {when} ({state}){note}"


def cmd_resets(args) -> int:
    rows, source = reset_rows(load_config())
    if args.json:
        out(json.dumps({"source": source, "usage_resets": rows}, indent=2))
        return EXIT_OK
    out(f"usage resets (from {source}):" if rows else f"no usage resets recorded (from {source})")
    now = time.time()
    for rec in rows:
        out("  " + reset_line(rec, now))
    return EXIT_OK


def cmd_add_reset(args) -> int:
    expires = parse_expires(args.expires)
    as_utc, as_local = expires_text(expires)
    out(f"expires {as_utc} ({as_local} server local time)")
    if expires <= time.time():
        raise Refused("that time has passed; nothing changed")
    body = {"target": args.target, "type": args.type, "expires_at": expires}
    if args.note:
        body["note"] = args.note
    answer, unsaved = reset_write(load_config(), "/rotate/resets", body)
    rec = answer.get("reset") or {}
    if unsaved:
        return not_saved(f"recorded {reset_name(rec)} as {rec.get('id')}", unsaved)
    out(f"recorded {reset_name(rec)} as {rec.get('id')}")
    if answer.get("reset_reminders_enabled") is False:
        out("warning: no reminder will be sent: configure alerts.webhook, and add reset_expiring "
            "to alerts.webhook.events if it lists events")
    return EXIT_OK


def confirmed_reset(cfg: dict, reset_id: str, question) -> dict | None:
    rows, _ = reset_rows(cfg)
    rec = next((r for r in rows if r.get("id") == reset_id), None)
    if rec is None:
        raise Refused(f"no usage reset {reset_id}; see claude-rotate-admin resets")
    expiring = fmt_time(rec["expires_at"]) if isinstance(rec.get("expires_at"), (int, float)) else "?"
    answer = read_line(question(f"the {reset_name(rec)}, expiring {expiring}") + " [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        out("cancelled; nothing changed")
        return None
    return rec


def cmd_reset_applied(args) -> int:
    cfg = load_config()
    if not confirmed_reset(cfg, args.id, lambda what: f"Mark {what}, as applied? "
                           "Apply it in Claude or Codex settings first."):
        return EXIT_REFUSED
    payload, unsaved = reset_write(cfg, "/rotate/resets/applied", {"id": args.id, "confirm": True})
    if unsaved:
        return not_saved(f"recorded {args.id} as applied", unsaved)
    refresh = {"probe": "the account is being probed now",
               "usage_query": "the provider's usage is being read now",
               "no_usage_query": "the provider has no images login to read usage with; its figures "
                                 "update with its next answer"}.get(payload.get("refresh"), payload.get("refresh"))
    out(f"marked {reset_name(payload.get('reset') or {})} applied; {refresh}")
    return EXIT_OK


def cmd_remove_reset(args) -> int:
    cfg = load_config()
    if not confirmed_reset(cfg, args.id, lambda what: f"Delete {what}?"):
        return EXIT_REFUSED
    _, unsaved = reset_write(cfg, "/rotate/resets/delete", {"id": args.id, "confirm": True})
    if unsaved:
        return not_saved(f"recorded the deletion of {args.id}", unsaved)
    out(f"deleted usage reset {args.id}")
    return EXIT_OK


def release_info():
    info = {"current": None, "release": None}
    if CURRENT.is_symlink():
        target = os.readlink(CURRENT)
        info["current"] = target
        marker = Path(target if os.path.isabs(target) else CURRENT.parent / target) / ".claude-rotate-release"
        if marker.is_file():
            try:
                info["release"] = json.loads(marker.read_text())
            except ValueError:
                info["release"] = {"error": "unreadable marker"}
    return info


def live_claim_view(claim: str, reading: dict) -> dict:
    families = reading.get("families")
    if not isinstance(families, list):
        families = KNOWN_CLAIMS.get(claim, ())
    out = {k: state_number(reading.get(k)) for k in ("utilization", "effective_utilization", "reset",
                                                     "seen_at", "threshold", "blocked_until")}
    return out | {"label": CLAIM_LABELS.get(claim, claim),
                  "families": [f for f in MODEL_FAMILIES if f in families],
                  "freshness": claim_status(reading.get("freshness")),
                  "status": claim_status(reading.get("status")),
                  "block_reason": claim_status(reading.get("block_reason"))}


def live_account_view(cfg: dict, account: dict, now: float) -> dict:
    out = {k: account[k] for k in ("effective_util_5h", "effective_util_7d", "last_seen", "status",
                                   "disabled", "auth_failed", "auth_failures", "auth_failed_since")
           if k in account}
    if isinstance(account.get("eligible_by_family"), dict):
        out["eligible_by_family"] = {f: account["eligible_by_family"].get(f) is True for f in MODEL_FAMILIES}
    if isinstance(claims := account.get("claims"), dict):
        out["claims"] = {claim: live_claim_view(claim, reading) for claim, reading in claims.items()
                         if CLAIM_ID.fullmatch(claim) and isinstance(reading, dict)}
    else:
        # Older servers always emitted effective gauges. Only raw fields
        # distinguish a zero reading from an absent sample in that format.
        out["claims"] = status_claims(cfg, account, now)
    out["blocks_by_family"] = {f: {"until": b["until"], "reason": claim_status(b.get("reason"))}
                               for f, b in active_family_blocks(account, now).items()}
    return out


def pin_view(pin, source):
    return {"account_pin": pin if valid_pin_shape(pin) else None,
            "source": source if source in ("config", "runtime", "automatic") else "unknown"}


def last_start_error():
    try:
        with os.fdopen(os.open(STARTUP_ERROR, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            data = f.read(4097)
        if len(data) <= 4096:
            error = object_fields(json.loads(data))
            if (at := state_number(error.get("at"))) and (message := entry_text(error.get("message"), 512)):
                return {"at": at, "message": message}
    except (OSError, ValueError, RecursionError):
        pass
    return None


def collect_status():
    report = {"unit_installed": unit_installed(), "unit": unit_properties(), **release_info()}
    if error := last_start_error():
        report["last_start_error"] = error
    try:
        cfg = load_config()
    except Refused as exc:
        report.update(config_error=str(exc), ready=False)
        return report
    ready, problems, warnings = readiness(cfg)
    report.update(ready=ready, problems=problems, warnings=warnings,
                  public_url=cfg.get("public_url") or None, bind=list(bind_address(cfg)),
                  strategy=cfg.get("strategy", "consume-first"),
                  switch_threshold=cfg.get("switch_threshold", 0.8),
                  switch_threshold_7d=cfg.get("switch_threshold_7d", 0.98))
    try:
        state = read_state()
    except Refused as exc:
        state, report["state_error"] = None, str(exc)
    now = time.time()
    pricing, _ = quota_rate_modules()
    plans, timelines, _ = pricing.load_billing(cfg.get("plans"), (), providers=cfg.get("providers"))
    report["provider_billing"] = {
        name: {"plan": plan, "price": plans[plan]["price"]}
        for name, timeline in timelines["openai"].items() for plan in (pricing.plan_at(timeline, now)[2],)
    }
    state = state or {}
    legacy_active = state.get("active_account") or default_state(cfg)["active_account"]
    routes = state.get("routes") or {}
    report["active_account_source"] = "state file" if state else "default (first account)"
    report["last_switch_ts"] = routes.get("default", {}).get("last_switch_ts", state.get("last_switch_ts"))
    accounts = []
    for acct in cfg["accounts"]:
        status = token_status(acct)
        info = (state.get("accounts") or {}).get(acct["name"]) or {}
        info = info if isinstance(info, dict) else {}
        claims = status_claims(cfg, info, now)
        blocks = active_family_blocks(info, now)
        auth_failed = info.get("auth_failed") is True
        available = not auth_failed and not account_unavailable(acct, status)
        eligible = {f: available and not claim_eligibility(claims, blocks, f) for f in MODEL_FAMILIES}
        account = {
            "name": acct["name"], "disabled": bool(acct.get("disabled")), "priority": acct.get("priority", 100),
            "token_file": acct.get("token_file"), "token_file_present": status["present"],
            "token_file_bytes": status.get("bytes"), "token_file_mode": status.get("mode"),
            "claims": claims, "blocks_by_family": blocks, "eligible_by_family": eligible,
            "last_seen": info.get("last_seen"), "upstream_status": info.get("status"),
            "auth_failed": auth_failed, "auth_failures": info.get("auth_failures", 0),
            "auth_failed_since": info.get("auth_failed_since") if auth_failed else None,
            "eligible_for_rotate": eligible["default"],
        }
        for claim in ("5h", "7d"):
            if claim in claims:
                account[f"util_{claim}"] = claims[claim]["effective_utilization"] or 0.0
                account[f"reset_{claim}"] = claims[claim]["reset"]
        accounts.append(account)
    report["accounts"] = accounts
    active = {f: routes.get(f, {}).get("active_account", legacy_active) for f in MODEL_FAMILIES}
    available_names = [acct["name"] for acct in accounts if not acct["auth_failed"] and not acct["disabled"]]
    report["active_by_family"] = {f: name if name in available_names else None for f, name in active.items()}
    report["active_account"] = report["active_by_family"]["default"]
    report["devices"], report["device_pins"] = [], {}
    for name, entry in cfg["devices"].items():
        key = device_key(entry) or ""
        grants = device_providers(entry)
        grants = [g for g in grants if isinstance(g, str)] if isinstance(grants, list) else []
        report["devices"].append({"name": name, "key_suffix": key[-4:] if len(key) >= 8 else None,
                                  "placeholder": PLACEHOLDER in key, "providers": grants})
        if ANTHROPIC in grants:
            source = "config" if "account_pin" in object_fields(entry) else "automatic"
            report["device_pins"][name] = pin_view(device_pin(entry), source)
    report["recent_events"] = (state.get("events") or [])[-5:]
    report["live"] = None
    if report["unit"].get("ActiveState") == "active":
        live, problem = live_status(cfg)
        if live is not None:
            report["live"] = {"active_account": live.get("active_account"),
                              "active_by_family": {f: object_fields(live.get("active_by_family")).get(
                                  f, live.get("active_account")) for f in MODEL_FAMILIES},
                              "storage_errors": live.get("storage_errors"),
                              "runway": live.get("runway"),
                              "providers": {n: {k: p.get(k) for k in (
                                  "kind", "prefix", "state", "reason", "unsaved", "last_error", "client_id", "host_id",
                                  "access_token_min", "refresh_token_days", "images", "quotas", "billing")}
                                  for n, p in object_fields(live.get("providers")).items() if isinstance(p, dict)},
                              "accounts": {n: live_account_view(cfg, a, now)
                                           for n, a in object_fields(live.get("accounts")).items()
                                           if isinstance(a, dict)}}
            if isinstance(resets := live.get("usage_resets"), list):
                report["live"]["usage_resets"] = [r for r in resets if isinstance(r, dict)]
            if isinstance(pins := live.get("device_pins"), dict):
                report["live"]["device_pins"] = {n: pin_view(p.get("account_pin"), p.get("source"))
                                                  for n, p in pins.items() if isinstance(p, dict)}
        else:
            report["live_error"] = problem
    return report


def runway_lines(runway) -> list:
    """One line per provider and family from the live runway block."""
    lines = []
    for provider, families in object_fields(runway).items():
        for family, entry in object_fields(families).items():
            if not isinstance(entry, dict):
                continue
            name = f"{entry_text(provider, 32)}/{entry_text(family, 48)}"
            if claim := entry_text(entry.get("claim"), 32):
                name += f" ({claim})"
            minutes = entry.get("minutes_left")
            if type(minutes) is int and minutes >= 0:
                text = f"{minutes} min left at the 30-minute rate"
            else:
                text = entry_text(entry.get("note"), 120) or "no estimate"
            if reset := state_number(entry.get("next_reset")):
                # Relieved: the reset comes before the quota runs out.
                text += f", {'relieved by reset at' if entry.get('relieved') is True else 'next reset'} {fmt_time(reset)}"
            shares = [f"{entry_text(device, 64)} {round(share * 100)}%"
                      for device, share in object_fields(entry.get("devices")).items()
                      if type(share) in (int, float) and 0 <= share <= 1]
            if shares:
                text += "; devices " + ", ".join(shares)
            lines.append(f"  runway {name}: {text}")
    return lines


def fmt_time(ts):
    if not ts:
        return "never"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (ValueError, OverflowError, OSError):
        return str(ts)


def fmt_duration(seconds):
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def claim_line(claim, last_seen, now):
    utilization = claim["effective_utilization"]
    status = claim["status"]
    reason = claim["block_reason"]
    if not reason and (claim["freshness"] == "awaiting_reading" or (utilization is None and not status)):
        return None
    fields = [f"{utilization:.0%} used"] if utilization is not None else []
    reason = reason or status
    if reason and reason != "allowed":
        fields.append(reason)
    if claim["reset"] and claim["reset"] > now:
        fields.append(f"resets in {fmt_duration(claim['reset'] - now)}")
    if claim["blocked_until"] and claim["blocked_until"] != claim["reset"]:
        fields.append(f"recheck in {fmt_duration(max(0, claim['blocked_until'] - now))}")
    if claim["seen_at"] and (state_number(last_seen) or 0) - claim["seen_at"] > 600:
        fields.append(f"seen {fmt_duration(max(0, now - claim['seen_at']))} ago")
    return f"    {claim['label']}: " + ", ".join(fields) if fields else None


def cmd_status(args) -> int:
    report = collect_status()
    if args.json:
        out(json.dumps(report, indent=2, default=str))
        return EXIT_OK
    unit = report.get("unit", {})
    out(f"service: {'unit installed' if report['unit_installed'] else 'unit NOT installed'}; "
        f"state {unit.get('ActiveState', 'unknown')}/{unit.get('SubState', '?')}; "
        f"enabled: {unit.get('UnitFileState', 'unknown')}; restarts: {unit.get('NRestarts', '?')}")
    out(f"release: {report.get('current') or 'none'}"
        + (f" (installed {report['release'].get('installed_at')})" if report.get("release") else ""))
    if failure := report.get("last_start_error"):
        out(f"last start error at {fmt_time(failure['at'])}: {diagnostic_text(failure['message'])}")
    if "config_error" in report:
        out(f"config: ERROR {report['config_error']}")
        return EXIT_REFUSED
    out(f"config: {'complete' if report['ready'] else 'setup needed'}; strategy {report['strategy']}; "
        f"public_url {report.get('public_url') or '(unset)'}")
    for problem in report.get("problems", []):
        out(f"  - {problem}")
    for warning in report.get("warnings", []):
        out(f"  warning: {warning}")
    if report.get("state_error"):
        out(f"state: ERROR {report['state_error']}")
    live = report.get("live")
    active = (live or report)["active_by_family"]
    source = "live" if live else report["active_account_source"]
    out(f"active accounts (from {source}): " + ", ".join(f"{f} {active[f] or 'none'}" for f in MODEL_FAMILIES))
    out("accounts (token validity is only visible through real upstream traffic):")
    now = time.time()
    for acct in report["accounts"]:
        flags = []
        view = {**acct, **(live or {}).get("accounts", {}).get(acct["name"], {})}
        if view["disabled"]:
            flags.append("disabled")
        for family in MODEL_FAMILIES:
            if acct["name"] == active[family]:
                flags.append(f"{family} active")
            elif view["eligible_by_family"].get(family):
                flags.append(f"eligible for {family}")
        token = ("token file present" + (f", {acct['token_file_bytes']} bytes, mode {acct['token_file_mode']}"
                                         if acct.get("token_file_bytes") is not None else "")
                 if acct["token_file_present"] else "token file MISSING")
        out(f"  {acct['name']}: {token}; last seen {fmt_time(view['last_seen'])}; "
            f"upstream status {view.get('status', view['upstream_status']) or 'n/a'}"
            + (f" [{', '.join(flags)}]" if flags else ""))
        if view["auth_failed"] is True:
            out(f"    Token rejected since {fmt_time(view['auth_failed_since'])} "
                f"({view['auth_failures']} consecutive upstream 401s)")
        for reading in view["claims"].values():
            if line := claim_line(reading, view["last_seen"], now):
                out(line)
        for family, block in view["blocks_by_family"].items():
            out(f"    {family} blocked until {fmt_time(block['until'])} ({block['reason']})")
    out("devices:")
    pins_reported = live is not None and "device_pins" in live
    pins = live["device_pins"] if pins_reported else report["device_pins"]
    for device in report["devices"]:
        pin = pins.get(device["name"], {})
        route = pin.get("account_pin")
        if route:
            source = "configured, inactive on running version" if live and not pins_reported else pin["source"]
            routing = f"{route['account']}, {route['mode']} ({source})"
        elif pin.get("source") == "config":
            routing = "invalid config pin"
        else:
            routing = "auto until restart (runtime)" if pin.get("source") == "runtime" else "automatic"
        out(f"  {device['name']}: key ...{device['key_suffix'] or '????'}"
            + (" PLACEHOLDER" if device["placeholder"] else "")
            + (f"; providers {', '.join(map(str, device['providers']))}"
               if device["providers"] != [ANTHROPIC] else "")
            + (f"; Claude routing {routing}" if pin else ""))
    for name, bill in report["provider_billing"].items():
        out(diagnostic_text(f"  provider {name}: configured plan {bill['plan']}, ${bill['price']:g}/mo"))
    if live:
        errors = [f"{entry_text(op, 64)} {entry['count']} failures, last {fmt_time(state_number(entry.get('last_failure')))}"
                  for op, entry in object_fields(live.get("storage_errors")).items()
                  if isinstance(entry, dict) and type(entry.get("count")) is int]
        out("live /rotate/status: reachable; storage errors: " + ("; ".join(errors) if errors else "none"))
        for line in runway_lines(live.get("runway")):
            out(line)
        for name, p in (live.get("providers") or {}).items():
            if isinstance(p, dict):
                out(f"  provider {name} ({p.get('kind')}, {p.get('prefix')}): {p.get('state')}"
                    + (f": {p['reason']}" if p.get("reason") else "")
                    + (f"; NOT ON DISK: {p['unsaved']}" if p.get("unsaved") else "")
                    + (f"; client_id {p['client_id']}, host id {p.get('host_id')}" if p.get("client_id") else "")
                    + (f"; access token {p['access_token_min']} min" if p.get("access_token_min") is not None else ""))
                im = p.get("images")
                if isinstance(im, dict):
                    last = im.get("last_answer") if isinstance(im.get("last_answer"), dict) else {}
                    out(f"    images: {im.get('state')}" + (f": {im['reason']}" if im.get("reason") else "")
                        + (f"; NOT ON DISK: {im['unsaved']}" if im.get("unsaved") else "")
                        + (f"; refresh failing: {im['last_error']}" if im.get("last_error") else "")
                        + (f"; {im['usage_error']}" if im.get("usage_error") else "")
                        + (f"; access token {im['access_token_min']} min" if im.get("access_token_min") is not None else "")
                        + (f"; last answer {last.get('status')} at "
                           + time.strftime("%Y-%m-%d %H:%M", time.localtime(last["at"])) if last.get("at") else ""))
                for limit, q in (p.get("quotas") or {}).items():
                    if not isinstance(q, dict):
                        continue
                    for which in ("primary", "secondary"):
                        w = q.get(which)
                        if isinstance(w, dict):
                            out(f"    quota {limit} ({which}, {w.get('window_minutes')} min window): "
                                f"{w.get('used_percent')}% used"
                                + (", resets " + time.strftime("%Y-%m-%d %H:%M", time.localtime(w["resets_at"]))
                                   if isinstance(w.get("resets_at"), int) else "")
                                + (f"; plan {q['plan']}" if q.get("plan") else ""))
    elif report.get("live_error"):
        out(f"live /rotate/status: unavailable ({report['live_error']})")
    pending = [r for r in (live or {}).get("usage_resets") or [] if r.get("status") == "pending"]
    if pending:
        out("usage resets:")
        for rec in pending:
            out("  " + reset_line(rec, now))
    events = report.get("recent_events") or []
    if events:
        out("recent events:")
        for event in events:
            if event.get("type") == "auth_failed":
                out(f"  {event.get('ts')} {event.get('account')}: Token rejected ({event.get('reason')})")
                continue
            if event.get("type") == "panel_pin_locked":
                out(f"  {event.get('ts')} panel PIN code locked for 15 min ({event.get('reason')})")
                continue
            family = event.get("family")
            out(f"  {event.get('ts')} " + (f"{family} " if family else "")
                + f"{event.get('type')} {event.get('from')} -> {event.get('to')} ({event.get('reason')})")
    return EXIT_OK


def entry_text(value, size):
    return value[:size] if isinstance(value, str) else None


def header_view(headers):
    return {name[:100]: value[:200] for name, value in list(object_fields(headers).items())[:40]
            if isinstance(value, str)}


def attempt_time(entry, record):
    at = state_number(entry.get("at"))
    if at is not None:
        try:
            return at, datetime.fromtimestamp(at).astimezone().isoformat(timespec="milliseconds")
        except (ValueError, OverflowError, OSError):
            pass
    timestamp = entry_text(record.get("ts"), 40)
    if timestamp:
        try:
            return datetime.fromisoformat(timestamp).timestamp(), timestamp
        except (ValueError, OverflowError, OSError):
            pass
    return -1, timestamp


def statefile_module():
    # The installed admin runs with -I. Load only from its trusted release directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import statefile
    finally:
        sys.dont_write_bytecode = bytecode
        sys.path.pop(0)
    return statefile


def quota_rate_modules():
    return release_modules("pricing", "quota_rate")


def recent_rate_limits(count):
    attempts = []
    sequence = 0
    if not count:
        return attempts, False, 0
    scan = {}
    _, rates = quota_rate_modules()
    for line in rates.audit_log_lines(AUDIT_PATH, scan, max_bytes=rates.AUDIT_TAIL_BYTES):
        if b'"rate_limits"' not in line:
            continue
        try:
            record = object_fields(json.loads(line))
        except (ValueError, RecursionError):
            continue
        entries = record.get("rate_limits")
        if not isinstance(entries, list):
            continue
        for entry in reversed(entries[-10:]):
            if not isinstance(entry, dict):
                continue
            at, timestamp = attempt_time(entry, record)
            sequence -= 1
            if len(attempts) == count and at <= attempts[0][0]:
                continue
            error = object_fields(entry.get("error"))
            row = {
                "time": timestamp,
                "device": entry_text(record.get("device"), 64),
                "model": entry_text(record.get("model"), 256),
                "account": entry_text(entry.get("account"), 64),
                "verdict": entry_text(entry.get("verdict"), 40),
                "retry_after": entry_text(entry.get("retry_after"), 200),
                "headers": header_view(entry.get("headers")),
                "error": {k: entry_text(error[k], cap) for k, cap in (("type", 100), ("message", 300))
                          if isinstance(error.get(k), str)},
            }
            item = (at, sequence, row)
            if len(attempts) < count:
                heapq.heappush(attempts, item)
            else:
                heapq.heapreplace(attempts, item)
    return [row for _, _, row in sorted(attempts, reverse=True)], scan["limited"], scan["skipped_lines"]


def latest_ratelimits(cfg):
    detail = None
    if unit_properties().get("ActiveState") == "active":
        live, detail = live_status(cfg)
        if live is not None:
            # Older gateways may forward unknown paths to Anthropic.
            if live.get("ratelimits_available") is not True:
                return {}, "unavailable", "the running gateway does not report a rate-limit table"
            live, detail = live_status(cfg, "/rotate/ratelimits")
            if live is not None and isinstance(live.get("latest_ratelimits"), dict):
                return live["latest_ratelimits"], "live", None
            detail = detail or "the live rate-limit table is invalid"
    try:
        with os.fdopen(os.open(RATELIMIT_HEADERS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > RATELIMIT_HEADERS_MAX_BYTES:
                raise ValueError("invalid rate-limit snapshot file type or size")
            data = f.read(RATELIMIT_HEADERS_MAX_BYTES + 1)
        if len(data) > RATELIMIT_HEADERS_MAX_BYTES:
            raise ValueError("rate-limit snapshot too large")
        saved = json.loads(data)
        if not isinstance(saved, dict):
            raise ValueError("expected an account mapping")
    except FileNotFoundError:
        return {}, "unavailable", detail or "no rate-limit snapshot saved yet"
    except (OSError, ValueError, RecursionError) as exc:
        return {}, "unavailable", f"{RATELIMIT_HEADERS.name} is unreadable ({type(exc).__name__})"
    age = "offline snapshot, normally up to a minute old"
    return saved, RATELIMIT_HEADERS.name, f"{age}; {detail}" if detail else age


def diagnostic_text(value):
    return json.dumps(str(value), ensure_ascii=True)[1:-1]


def cmd_ratelimits(args) -> int:
    if not 0 <= args.last <= 100:
        raise Refused("--last must be between 0 and 100")
    cfg = load_config()
    latest, source, detail = latest_ratelimits(cfg)
    accounts = {}
    for account in cfg["accounts"]:
        name = account["name"]
        models = object_fields(latest.get(name))
        if models:
            accounts[name] = {model[:256]: {"time": state_number(row.get("time")),
                                            "status": state_number(row.get("status")),
                                            "path": entry_text(row.get("path"), 1024),
                                            "headers": header_view(row.get("headers"))}
                              for model, row in list(models.items())[-16:] if isinstance(row, dict)}
    attempts, limited, skipped = recent_rate_limits(args.last)
    if args.json:
        out(json.dumps({"source": source, "detail": detail, "latest_ratelimits": accounts,
                        "rate_limits": attempts, "audit_limited": limited, "audit_skipped_lines": skipped}, indent=2))
        return EXIT_OK
    out(f"Latest rate-limit headers ({source})" + (f" — {detail}" if detail else ""))
    for account, models in accounts.items():
        for model, row in models.items():
            out(diagnostic_text(f"{account} / {model or '(no model)'}  {fmt_time(row['time'])}  "
                                f"HTTP {row['status'] or '?'}  {row['path'] or '?'}"))
            for name, value in row["headers"].items():
                out("  " + diagnostic_text(f"{name}: {value}"))
    if not accounts and source != "unavailable":
        out("  No answers recorded")
    out("Recent upstream 429s" + (" (audit scan limit reached)" if limited else ""))
    if skipped:
        out(f"  Skipped {skipped} oversized audit line(s)")
    for entry in attempts:
        out(diagnostic_text(f"{entry['time'] or '?'}  {entry['device'] or '?'} / {entry['model'] or '(no model)'}"
                            f" / {entry['account'] or '?'}  {entry['verdict'] or '?'}"
                            f"  Retry-After {entry['retry_after'] or '-'}"))
        for name, value in entry["headers"].items():
            out("  " + diagnostic_text(f"{name}: {value}"))
        for name, value in entry["error"].items():
            out("  " + diagnostic_text(f"{name}: {value}"))
    if not attempts:
        out("  No 429s found in scanned lines" if args.last else "  Skipped (--last 0)")
    return EXIT_OK


def quota_token_text(tokens):
    return ", ".join(f"{label} {tokens[key]:,.0f}" for key, label in (
        ("input_tokens", "input"), ("output_tokens", "output"),
        ("cache_read_input_tokens", "cache read"), ("cache_creation_input_tokens", "cache write")))


def quota_time_text(projection):
    if projection:
        if projection["stale"]:
            return "projection stale"
        if projection["lasts_until_reset"]:
            return f"won't run out before the reset in {projection['reset_in_hours'] / 24:.2f} d"
        hours = projection["hours"]
        if hours is not None:
            return f"{hours / 24:.2f} d" if hours > 48 else f"{hours:.2f} h"
        if projection["pace_points_per_day"] == 0:
            return "no rise observed"
    return "not enough data"


def print_quota_summary(summary):
    rows = [("Account", "Limit", "Used %", "Value ($/$)", "Output tokens / 1%", "$ left", "Time left", "Samples")]
    for row in summary:
        value, used, tokens, left = (row[k] for k in ("value_multiple", "used_percent", "output_tokens_per_percent",
                                                     "usd_left"))
        price = f"{value['median']:.1f}x" if value else "-"
        if value and value["q1"] is not None and value["q3"] is not None:
            price += f" ({value['q1']:.1f}–{value['q3']:.1f}x)"
        rows.append((diagnostic_text(row["account"]), diagnostic_text(row["limit"]),
                     f"{used:g}%" if used is not None else "—", price,
                     f"{tokens:,.0f}" if tokens is not None else "—", f"${left:.4g}" if left is not None else "—",
                     quota_time_text(row["time_left"]), str(row["samples"])))
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        out("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
    out("Value assumes full use of the window at API list prices. Fable 7d assumes Fable-only use of the Fable allowance.")
    out("Add billing to an account or OpenAI provider in config.json to show its value.")


def print_quota_rates(report):
    out(f"Quota rates over {report['days']} days (minimum rise {report['min_step']:g} points)")
    out("")
    print_quota_summary(report["summary"])
    out("")
    origin = report["computed_from"]
    if origin["cache"]:
        out(f"Computed from the gateway's cache (built {fmt_time(origin['built_at'])}, saved "
            f"{fmt_time(origin['saved_at'])}) and the audit lines written since")
    else:
        out("Computed from a scan of the audit and history files: no gateway cache computed with these "
            "prices, accounts and step covers these days")
    out(f"Audit coverage begins {fmt_time(report['audit']['from'])}")
    if report["audit"]["skipped_lines"]:
        out(f"Skipped {report['audit']['skipped_lines']} unreadable or oversized audit lines")
    if report["audit"]["late"]:
        out(f"Left out {report['audit']['late']} readings or requests written over 2 hours after their time")
    for warning in report["warnings"]:
        out(warning)
    for row in report["series"]:
        window = f", {row['minutes']} min" if row["minutes"] else ""
        out("")
        out(diagnostic_text(f"{row['kind']} {row['name']} / {row['limit']}{window}"))
        if row["latest"]:
            latest = row["latest"]
            out(f"  Latest: {latest['used_percent']:g}% used at {fmt_time(latest['at'])}")
        if count := row["completion_time_readings"]:
            out(f"  {count} older audit readings use request completion time")
        if count := row["legacy_history_samples"]:
            out(f"  {count} older weekly samples lack upstream timestamps")
        if row["traffic_note"]:
            out(f"  {row['traffic_note']}")
        elif not row["traffic_attributed"]:
            out("  Audit traffic cannot be attributed to this limit")
        share = row["outside_share"]
        out(f"  {row['intervals']} intervals, {row['cost_intervals']} priced, {row['token_intervals']} with token counts")
        if len(row.get("plans") or {}) > 1:
            out("  Plans: " + ", ".join(f"{diagnostic_text(name)} ({count} intervals)" for name, count in row["plans"].items())
                + f"; cost and tokens per point in {diagnostic_text(row['plan'])} points")
        if share is not None:
            out(f"  Rise without gateway traffic: {row['outside_intervals']}/{row['sampled_intervals']} ({share:.0%})")
        else:
            out("  Rise without gateway traffic: unavailable (needs sampled intervals and attributable traffic)")
        dollars, tokens = row["usd_per_percent"], row["tokens_per_percent"]
        if dollars:
            iqr = ("IQR needs more data" if dollars["q1"] is None
                   else f"IQR ${dollars['q1']:.4g}–${dollars['q3']:.4g}")
            out(f"  Cost per 1%: ${dollars['median']:.4g} median ({iqr})")
        else:
            out("  Cost per 1%: not enough data")
        out("  Tokens per 1%: " + (quota_token_text(tokens) if tokens else "not enough data"))
        if remaining := row["remaining"]:
            cost = f"${remaining['usd']:.4g}" if remaining["usd"] is not None else "cost unknown"
            out(f"  Remaining: {remaining['percent']:g}%, {cost}")
            if remaining["tokens"]:
                out(f"  Tokens left: {quota_token_text(remaining['tokens'])}")
            out(f"  Time left at the last 24 h quota pace: {quota_time_text(remaining)}")
        elif row["latest"]:
            out("  Remaining: awaiting a reading after reset")
        if fit := row.get("fable_fit"):
            relative = fit.get("relative_quota_per_dollar")
            estimate = "not enough data"
            if relative is not None:
                estimate = f"Fable {relative:.1f}x the quota per $ of other models"
                fable, other = fit["fable_value_multiple"], fit["other_value_multiple"]
                if fable is not None and other is not None:
                    estimate += f" (Fable {fable:.1f}x, other {other:.1f}x API $ per subscription $)"
            out(f"  7d fit: {estimate} (n={fit['n']})")


def cmd_quota_rate(args) -> int:
    if not 1 <= args.days <= 365 or not 0 < args.min_step <= 100:
        raise Refused("--days must be 1–365 and --min-step must be above 0 and at most 100")
    pricing, rates = quota_rate_modules()
    cfg = load_config()
    now = time.time()
    accounts = {account["name"] for account in cfg["accounts"]}
    providers = {name for name, spec in object_fields(cfg.get("providers")).items()
                 if object_fields(spec).get("kind") == "openai-siwc"}
    plans, timelines, _ = pricing.load_billing(cfg.get("plans"), cfg["accounts"], providers=cfg.get("providers"))
    sources = rates.Sources(AUDIT_PATH, STATE_DIR / "usage_history.json", STATE_DIR / "provider_quota_history.json",
                            STATE_DIR / "history")
    report = rates.read_report(sources, accounts, providers, pricing.load_prices(cfg.get("prices_per_mtok", {})), now,
                               billing=(plans, timelines), days=args.days, min_step=args.min_step,
                               cache_path=STATE_DIR / rates.CACHE_NAME)
    if args.json:
        out(json.dumps(report, indent=2))
    else:
        print_quota_rates(report)
    return EXIT_OK


# ---------------------------------------------------------------- entry point


class Parser(argparse.ArgumentParser):
    """Usage errors exit 1 like every other refusal; exit 2 is reserved for stored-but-not-live."""

    def error(self, message):
        self.print_usage(sys.stderr)
        err(f"error: {message}")
        sys.exit(EXIT_REFUSED)


def build_parser():
    parser = Parser(prog="claude-rotate-admin",
                    description="Administer the installed claude-rotate service (root only).")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, func, help_text, aliases=()):
        p = sub.add_parser(name, help=help_text, aliases=list(aliases))
        p.set_defaults(func=func)
        return p

    add("status", cmd_status, "show service, configuration and rotation state").add_argument(
        "--json", action="store_true", help="machine-readable output")
    p = add("ratelimits", cmd_ratelimits, "show Claude rate-limit headers and recent upstream 429s")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--last", type=int, default=5, metavar="N", help="maximum 429 entries (default 5, range 0–100)")
    p = add("quota-rate", cmd_quota_rate, "estimate tokens and API-equivalent cost per quota percentage point")
    p.add_argument("--days", type=int, default=14, metavar="N", help="days of readings to analyze (default 14)")
    p.add_argument("--min-step", type=float, default=5, metavar="POINTS", help="minimum quota rise (default 5 points)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = add("add-token", cmd_add_token, "store an account token (hidden prompt, stdin or --token-file); "
            "an existing account gets its token replaced", aliases=("add-account",))
    p.add_argument("name", metavar="NAME")
    p.add_argument("--token-file", help="read the token from this file instead of the prompt/stdin")
    p.add_argument("--no-restart", action="store_true", help="store only; do not touch the service")
    p = add("add-user", cmd_add_user, "mint a device key and print the client settings", aliases=("add-device",))
    p.add_argument("name", metavar="NAME")
    p.add_argument("--providers", help="comma-separated providers the key may reach "
                   "(default: anthropic, the Claude accounts)")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    for name, func, help_text in (("grant", cmd_grant, "let an existing device key reach more providers"),
                                  ("revoke", cmd_revoke, "stop an existing device key reaching providers")):
        p = add(name, func, help_text + "; the key is unchanged")
        p.add_argument("name", metavar="NAME")
        p.add_argument("providers", metavar="PROVIDERS", help="comma-separated provider names")
        p.add_argument("--no-restart", action="store_true")
        p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("pin-device", cmd_pin_device, "pin a device to a Claude account")
    p.add_argument("name", metavar="NAME")
    p.add_argument("account", metavar="ACCOUNT")
    p.add_argument("--mode", choices=("strict", "fallback"), required=True)
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("unpin-device", cmd_unpin_device, "remove a device's configured account pin")
    p.add_argument("name", metavar="NAME")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("add-api-key", cmd_add_api_key, "add or replace a key in an ordered API key set")
    p.add_argument("set_name", metavar="SET")
    p.add_argument("name", metavar="KEY")
    p.add_argument("--provider", help="provider path name for a new set")
    p.add_argument("--upstream", help="for a new set on an OpenAI-compatible provider, its HTTP(S) URL: "
                   "the URL before /v1, as clients use https://HOST/NAME/v1; anthropic and openai have a "
                   "fixed one, openrouter a default")
    p.add_argument("--token-file", help="read the key from this file instead of stdin")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("remove-api-key", cmd_remove_api_key, "remove a key from an API key set")
    p.add_argument("set_name", metavar="SET")
    p.add_argument("name", metavar="KEY")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("pin-api-key-set", change_api_key_pin, "strictly pin a device to an API key set on its provider path")
    p.add_argument("name", metavar="DEVICE")
    p.add_argument("set_name", metavar="SET")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("unpin-api-key-set", lambda args: change_api_key_pin(args, remove=True),
            "remove a device's API key pin for one provider")
    p.add_argument("name", metavar="DEVICE")
    p.add_argument("provider", metavar="PROVIDER")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("install-credential", cmd_install_credential,
            "install a Sign in with ChatGPT credential made by siwc_login.py (from --file or stdin); "
            "restarts the service")
    p.add_argument("provider", metavar="PROVIDER")
    p.add_argument("--file", help="read the credential from this file instead of stdin")
    p.add_argument("--images", action="store_true",
                   help="the file is the auth.json of a `codex login`, for the provider's image requests")
    p = add("remove-user", cmd_remove_user, "revoke a device key", aliases=("remove-device",))
    p.add_argument("name", metavar="NAME")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--offline", action="store_true", help="write the files here and restart, without the gateway or the panel PIN code")
    p = add("remove-token", cmd_remove_token, "remove an account and delete its token file", aliases=("remove-account",))
    p.add_argument("name", metavar="NAME")
    p.add_argument("--no-restart", action="store_true")
    add("set-panel-pin", cmd_set_panel_pin, "set the panel PIN code that unlocks panel changes "
        "(hidden prompt, twice); restarts the service").add_argument("--no-restart", action="store_true")
    p = add("resets", cmd_resets, "list recorded usage resets")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = add("add-reset", cmd_add_reset, "record a banked usage reset (asks for the panel PIN code)")
    p.add_argument("target", metavar="TARGET", help="a Claude account or an openai-siwc provider")
    p.add_argument("type", metavar="TYPE", choices=RESET_TYPES, help="5h, weekly or fable")
    p.add_argument("expires", metavar="EXPIRES",
                   help="ISO 8601 with an offset, or \"YYYY-MM-DD HH:MM\" in this server's local time")
    p.add_argument("--note", help="optional note, at most 200 characters")
    add("reset-applied", cmd_reset_applied, "mark a usage reset applied and re-read the account "
        "(asks to confirm, then for the panel PIN code)").add_argument("id", metavar="ID")
    add("remove-reset", cmd_remove_reset, "delete a usage reset record "
        "(asks to confirm, then for the panel PIN code)").add_argument("id", metavar="ID")
    add("set-url", cmd_set_url, "set public_url used in the add-user instructions").add_argument("url", metavar="URL")
    add("rotate", cmd_rotate, "make another account active (next eligible, or ACCOUNT); restarts the service").add_argument(
        "account", nargs="?", metavar="ACCOUNT")
    add("activate", cmd_activate, "enable/restart the service if the configuration is complete, else stop and disable it")
    add("check", cmd_check, "exit 0 if the configuration is complete, 3 if setup is needed, 1 if invalid")
    add("init", cmd_init, "create or adopt /etc/claude-rotate (run by install.sh)")
    p = add("migrate-access", cmd_migrate_access, "copy devices, grants, pins and API keys from config.json to "
            "the state directory (run by install.sh); --finish and --revert complete or undo it")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--finish", action="store_true", help="once the new release runs: remove the copies from "
                      "config.json and move tokens/api-key.* to the backup")
    mode.add_argument("--revert", action="store_true", help="for an older release: put access.json's entries "
                      "and API keys back into config.json and tokens/, and move access.json aside")
    mode.add_argument("--keep-config", action="store_true", help="when both differ, config.json wins")
    mode.add_argument("--keep-access", action="store_true", help="when both differ, access.json wins")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_REFUSED
    try:
        require_root()
        return args.func(args)
    except (Refused, api_key_config.ConfigError) as exc:
        err(f"error: {exc}")
        return EXIT_REFUSED
    except KeyboardInterrupt:
        err("interrupted")
        return EXIT_REFUSED
    except PermissionError as exc:
        err(f"error: permission denied: {exc}")
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
