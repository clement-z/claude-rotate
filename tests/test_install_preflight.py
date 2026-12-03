"""install.sh preflight and activation under a temporary prefix with fake systemd.

  python3 tests/test_install_preflight.py

Activation tests reuse a staged release with the test interpreter, so no build or network is needed.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from test_access_admin import old_release_starts
from test_admin import Fixture

ROOT = Path(__file__).resolve().parent.parent
UNIT_LINE = "ExecStart=/opt/claude-rotate/current/.venv/bin/python /opt/claude-rotate/current/deploy/systemd_runner.py\n"
MARKER = "# claude-rotate-managed: installed by claude-rotate install.sh\n"


def snapshot(prefix: Path):
    seen = {}
    for path in sorted(prefix.rglob("*")):
        st = os.lstat(path)
        seen[str(path.relative_to(prefix))] = (st.st_mode, os.readlink(path) if path.is_symlink() else None)
    return seen


def run(prefix: Path, fakebin: Path):
    env = dict(os.environ, CLAUDE_ROTATE_PREFIX=str(prefix), PATH=f"{fakebin}{os.pathsep}{os.environ['PATH']}")
    return subprocess.run(["bash", str(ROOT / "install.sh"), "--no-apt"], env=env, text=True,
                          capture_output=True, timeout=60)


def case(name, setup, expect_refusal, needle):
    with tempfile.TemporaryDirectory(prefix="claude-rotate-install-preflight-") as tmp:
        t = Path(tmp)
        prefix = t / "prefix"
        fakebin = t / "bin"
        for d in (prefix / "opt/claude-rotate/releases", prefix / "etc/systemd/system", prefix / "usr/local/sbin", fakebin):
            d.mkdir(parents=True)
        # An identity lookup that fails stops the script right after preflight on this host,
        # which is enough to show that preflight itself passed.
        for tool in ("systemctl", "systemd-analyze", "adduser", "apt-get"):
            (fakebin / tool).write_text("#!/bin/sh\nexit 0\n")
            (fakebin / tool).chmod(0o700)
        setup(prefix, t)
        before = snapshot(prefix)
        r = run(prefix, fakebin)
        after = snapshot(prefix)
        assert r.returncode == 1, (name, r)
        assert needle in r.stderr, (name, r.stderr)
        if expect_refusal:
            assert before == after, (name, "preflight refusal changed the tree")
        print(f"ok   {name}")


def link_current(target):
    def setup(prefix, t):
        (prefix / "opt/claude-rotate/current").symlink_to(target)
    return setup


def upgrade_case(name, *, problem):
    f = Fixture()
    try:
        opt = f.prefix / "opt/claude-rotate"
        current = opt / "current"
        previous = opt / "releases/old"
        release = opt / "releases/cccccccccccc"
        for path in (previous, release / ".venv/bin", release / "deploy", f.tokens):
            path.mkdir(parents=True)
        current.symlink_to(previous)
        (release / ".claude-rotate-release").touch()
        python = release / ".venv/bin/python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o700)
        for source in ("rotator.py", "providers.py", "api_key_config.py", "oai_compat.py", "pricing.py",
                       "quota_rate.py", "statefile.py", "history_archive.py", "deploy/claude_rotate_admin.py", "deploy/systemd_runner.py"):
            shutil.copy(ROOT / source, release / source)
        unit = f.prefix / "etc/systemd/system/claude-rotate.service"
        old_unit = UNIT_LINE + "# previous unit\n"
        unit.write_text(old_unit)
        missing_token = problem.startswith("missing-token")
        if not missing_token:
            (f.etc / "fake-account").write_text("fake")
        f.config.write_text(json.dumps({
            "accounts": [{"name": "example", "token_file": "fake-account", "weight": 0 if problem in ("config", "missing-token-config") else 1}],
            "devices": {"fixture": "fake-device"},
            "api_key_sets": {"paid": {"provider": "anthropic", "keys": ["k1"]}},
        }))
        (f.tokens / "api-key.k1.token").write_text("fake-k1")
        (f.tokens / "api-key.k1.token").chmod(0o600)

        def previous_release_starts():
            """config.json and tokens/ as the release before access.json needs them."""
            cfg = json.loads(f.config.read_text())
            kept = (cfg.get("devices") == {"fixture": "fake-device"} and "paid" in cfg.get("api_key_sets", {})
                    and (f.tokens / "api-key.k1.token").read_text() == "fake-k1")
            # A config error or a missing token stops the previous release too; that is not the copy's doing.
            return kept and (problem in ("config", "missing-token-config") or missing_token
                             or old_release_starts(f.config))
        if problem == "conflict":
            # access.json from an earlier upgrade, then a hand restore of config.json with other devices.
            f.state_dir.mkdir(parents=True, exist_ok=True)
            f.access.write_text(json.dumps({"version": 1, "devices": {"stale": "fake-stale"}, "api_key_sets": {}}))
        if problem == "drop-in":
            drop_ins = unit.with_suffix(".service.d")
            drop_ins.mkdir()
            (drop_ins / "override.conf").write_text("[Service]\nEnvironment=CLAUDE_ROTATE_MAX_REQUEST_BYTES=broken\n")
        stubs = {
            "getent": "exit 0",
            "adduser": "exit 9",
            "sha256sum": '[ "$#" -ne 0 ] || cat >/dev/null\nprintf "%s\\n" cccccccccccc',
            "chown": "exit 0",
        }
        def assert_rollback_hint(result):
            assert (opt / "rollback.service").read_text() == old_unit
            assert f"ln -sfnT -- {previous} {current}" in result.stderr, result.stderr
            assert f"{opt}/rollback.service {unit}" in result.stderr, result.stderr
            assert "systemd drop-ins" in result.stderr
            assert "state.json.newer-" in result.stderr

        if problem == "startup":
            previous = opt / "releases/recent"
            previous.mkdir()
            stubs["flock"] = f'ln -sfnT -- "{previous}" "{current}"\nexec /usr/bin/flock "$@"'
        for tool, code in stubs.items():
            path = f.bin / tool
            path.write_text(f"#!/bin/sh\n{code}\n")
            path.chmod(0o700)
        (f.bin / "install").write_text(f"""#!{sys.executable}
import os, sys
args = iter(sys.argv[1:])
safe = []
for arg in args:
    if arg in ('-o', '-g'):
        next(args)
    else:
        safe.append(arg)
os.execv('/usr/bin/install', ['install', *safe])
""")
        (f.bin / "install").chmod(0o700)
        (f.bin / "busctl").write_text(f"""#!{sys.executable}
import json, pathlib, sys
if sys.argv[2] == 'call':
    print(json.dumps({{'data': ['/unit']}}))
else:
    assert sys.argv[2] == 'get-property'
    unit = pathlib.Path({str(unit)!r})
    paths = [unit, *sorted(unit.with_suffix('.service.d').glob('*.conf'))]
    env = {{}}
    for path in paths:
        for line in path.read_text().splitlines():
            if line.startswith('Environment='):
                k, v = line.removeprefix('Environment=').split('=', 1)
                env[k] = v
    env['CLAUDE_ROTATE_CONFIG'] = {str(f.config)!r}
    env['CLAUDE_ROTATE_STATE'] = {str(f.state)!r}  # the check reads access.json next to it
    options = [k + '=' + v for k, v in env.items()] if sys.argv[-1] == 'Environment' else []
    print(json.dumps({{'data': options}}))
""")
        (f.bin / "systemd-run").write_text(f"""#!{sys.executable}
import os, pathlib, shlex, sys
assert '--uid=claude-rotate' in sys.argv
env = {{}}
args = iter(sys.argv[1:])
for arg in args:
    if arg.startswith('--property=EnvironmentFile='):
        path = pathlib.Path(arg.split('=', 2)[2])
        assert path.stat().st_mode & 0o777 == 0o600
        env.update(item.split('=', 1) for item in shlex.split(path.read_text()))
    elif not arg.startswith('--'):
        break
pathlib.Path({str(f.fake / 'check-current')!r}).write_text(os.readlink({str(current)!r}))
os.execve(arg, [arg, *args], env)
""")
        (f.bin / "busctl").chmod(0o700)
        (f.bin / "systemd-run").chmod(0o700)
        f.set_active(problem not in ("missing-token", "missing-token-config"))
        (f.fake / "fail-start").touch()
        if problem == "reload":
            (f.fake / "fail-reload").touch()
        if problem == "no-manager":
            (f.bin / "busctl").write_text("#!/bin/sh\necho 'Failed to connect to bus' >&2\nexit 1\n")
        if problem == "interrupted":
            mv = f.bin / "mv"
            mv.write_text('#!/bin/sh\ncase "$*" in */.claude-rotate-admin.*) exit 1;; esac\nexec /usr/bin/mv "$@"\n')
            mv.chmod(0o700)
            first = subprocess.run(
                ["bash", str(ROOT / "install.sh"), "--no-apt"], env=f.env,
                capture_output=True, text=True, timeout=30)
            assert first.returncode == 1 and current.resolve() == previous, first
            assert_rollback_hint(first)
            mv.unlink()
        r = subprocess.run(["bash", str(ROOT / "install.sh"), "--no-apt"], env=f.env, text=True,
                           capture_output=True, timeout=30)
        if problem not in ("missing-token-running", "reload", "no-manager", "conflict"):
            assert (f.fake / "check-current").read_text().strip() == str(previous)
        errors = {"conflict": "migrate-access --keep-access", "config": "weight must be a number > 0", "drop-in": "max_request_bytes must be an integer",
                  "missing-token-running": "leaving the running release in place",
                  "missing-token-config": "weight must be a number > 0",
                  "reload": "systemctl daemon-reload failed",
                  "no-manager": "could not read the service environment from systemd"}
        if problem == "missing-token":
            # A stopped install that still needs setup upgrades like a first install.
            assert r.returncode == 0 and "setup needed" in r.stdout, r
            assert current.resolve() == release and unit.read_text() != old_unit
            assert not any(line.startswith(("start", "restart")) for line in f.calls()), f.calls()
            assert (opt / "rollback").exists()
        elif problem in errors:
            assert r.returncode == 1 and errors[problem].lower() in r.stderr.lower(), r
            if problem == "conflict":
                # The wrapper is still the old release, which has no migrate-access: print the new one's.
                choice = next(line for line in r.stderr.splitlines() if "--keep-access" in line and "sudo" in line)
                assert str(release / "deploy/claude_rotate_admin.py") in choice, r.stderr
                assert "stale" in json.loads(f.access.read_text())["devices"]
            assert current.resolve() == previous and unit.read_text() == old_unit
            # A refused upgrade leaves the devices where the running release reads them.
            assert previous_release_starts()
            assert not any(line.startswith(("start", "restart")) for line in f.calls()), f.calls()
        else:
            assert r.returncode == 1 and "did not start" in r.stderr, r
            assert current.resolve() == release
            assert_rollback_hint(r)
            # Copied, not moved: the release before still starts, and the hint can put back
            # what changed in access.json since.
            assert json.loads(f.access.read_text())["devices"] == {"fixture": "fake-device"}
            assert previous_release_starts()
            hint = r.stderr.splitlines()
            revert = next(line for line in hint if "migrate-access --revert" in line)
            assert hint.index(revert) < next(i for i, line in enumerate(hint) if "ln -sfnT" in line), r.stderr
            assert str(release / "deploy/claude_rotate_admin.py") in revert
            doc = json.loads(f.access.read_text())
            doc["devices"]["added-after"] = "fake-device-2"
            f.access.write_text(json.dumps(doc))
            reverted = subprocess.run(["bash", "-c", revert.strip().removeprefix("sudo ")], env=f.env, text=True,
                                      capture_output=True, timeout=30)
            assert reverted.returncode == 0 and not f.access.exists(), reverted
            assert json.loads(f.config.read_text())["devices"] == {"fixture": "fake-device", "added-after": "fake-device-2"}
            assert old_release_starts(f.config) and (f.tokens / "api-key.k1.token").read_text() == "fake-k1"
            assert "restart claude-rotate.service" in f.calls()
            if problem == "startup":
                # A rerun after the failed start, with a different unit installed meanwhile,
                # still points at the release and unit that ran before the upgrade.
                (f.bin / "flock").unlink()
                unit.write_text(UNIT_LINE + "# a unit from a later attempt\n")
                again = subprocess.run(["bash", str(ROOT / "install.sh"), "--no-apt"], env=f.env, text=True,
                                       capture_output=True, timeout=30)
                assert again.returncode == 1 and "did not start" in again.stderr, again
                assert_rollback_hint(again)
                (f.fake / "fail-start").unlink()
                done = subprocess.run(["bash", str(ROOT / "install.sh"), "--no-apt"], env=f.env, text=True,
                                      capture_output=True, timeout=30)
                assert done.returncode == 0, done
                assert not (opt / "rollback").exists() and not (opt / "rollback.service").exists()
                # Activated: --finish takes the copies out of config.json and tokens/ into the backup.
                assert "devices" not in json.loads(f.config.read_text()) and not list(f.tokens.glob("api-key.*"))
                assert any((b / "tokens/api-key.k1.token").exists() for b in f.etc.glob("pre-access-*")), done
                assert "added-after" in json.loads(f.access.read_text())["devices"]
        print(f"ok   {name}")
    finally:
        f.cleanup()


def main():
    outside = Path(tempfile.mkdtemp(prefix="claude-rotate-unrelated-"))
    try:
        (outside / "sentinel").write_text("do not touch")
        case("current-to-unrelated-absolute", link_current(str(outside)), True, "points outside")
        case("current-nested", link_current("releases/abc/deploy"), True, "direct child")
        case("current-parent-escape", link_current("releases/../elsewhere"), True, "points outside")
        case("current-dotdot-relative", link_current("../elsewhere"), True, "points outside")
        case("current-releases-itself", link_current("releases"), True, "points outside")

        def symlinked_target(prefix, t):
            (prefix / "opt/claude-rotate/releases/real").mkdir()
            (prefix / "opt/claude-rotate/releases/alias").symlink_to(prefix / "opt/claude-rotate/releases/real")
            (prefix / "opt/claude-rotate/current").symlink_to("releases/alias")
        case("current-to-symlinked-release", symlinked_target, True, "symbolic link")

        def real_dir_current(prefix, t):
            (prefix / "opt/claude-rotate/current").mkdir()
        case("current-real-directory", real_dir_current, True, "not a symbolic link")

        def dangling_unit(prefix, t):
            (prefix / "etc/systemd/system/claude-rotate.service").symlink_to(t / "missing.service")
        case("dangling-unit-symlink", dangling_unit, True, "not the claude-rotate unit")

        def foreign_unit(prefix, t):
            (prefix / "etc/systemd/system/claude-rotate.service").write_text("ExecStart=/unrelated/app\n")
        case("foreign-unit", foreign_unit, True, "not the claude-rotate unit")

        def dangling_wrapper(prefix, t):
            (prefix / "usr/local/sbin/claude-rotate-admin").symlink_to(t / "missing-admin")
        case("dangling-wrapper-symlink", dangling_wrapper, True, "not installed by this script")

        def symlinked_opt(prefix, t):
            import shutil
            shutil.rmtree(prefix / "opt")
            (t / "elsewhere").mkdir()
            (prefix / "opt").symlink_to(t / "elsewhere")
        case("symlinked-opt", symlinked_opt, True, "symbolic link")

        def well_formed(prefix, t):
            (prefix / "etc/systemd/system/claude-rotate.service").write_text(UNIT_LINE)
            (prefix / "usr/local/sbin/claude-rotate-admin").write_text("#!/bin/sh\n" + MARKER)
            (prefix / "opt/claude-rotate/current").symlink_to(str(prefix / "opt/claude-rotate/releases/aaaabbbbcccc"))
        # Preflight passes; the run stops later because this host has no claude-rotate identity.
        case("well-formed-layout-passes-preflight", well_formed, False, "group claude-rotate is missing")
        assert (outside / "sentinel").read_text() == "do not touch"
    finally:
        shutil.rmtree(outside, ignore_errors=True)
    upgrade_case("invalid gateway config aborts the upgrade before switching current", problem="config")
    upgrade_case("differing devices in config.json and access.json stop the upgrade with the choice spelled out",
                 problem="conflict")
    upgrade_case("failed start prints a rollback to the saved release and unit", problem="startup")
    upgrade_case("an invalid effective drop-in aborts the upgrade", problem="drop-in")
    upgrade_case("a retry after an interrupted wrapper install retains the rollback unit", problem="interrupted")
    upgrade_case("a failed daemon-reload is reported as such", problem="reload")
    upgrade_case("an unreachable service manager is not reported as a config error", problem="no-manager")
    upgrade_case("a stopped installation that needs setup is checked and upgraded", problem="missing-token")
    upgrade_case("a running installation that needs setup keeps its release", problem="missing-token-running")
    upgrade_case("a config error still blocks an upgrade that needs setup", problem="missing-token-config")
    print("install preflight checks passed")


if __name__ == "__main__":
    main()
