"""Stage, check and switch releases on the Plex automation host."""

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile

from bundle import (
    BADGES, UNITS, badge_files, copy_bundle, copy_regular, copy_source, directory,
    file_info, release_version, validate_assets, validate_manifest, write_manifest,
)

MARKER = "managed-by-plex-csfd-cz"
JOURNAL = ".deploy-transaction.json"
LEGACY = "legacy-deployment.json"
ENTRY_POINTS = {
    "run-automation": "current/deploy/run-automation",
    "refresh-index.py": "current/deploy/refresh-index.py",
    "translator_install.sh": "current/translator_install.sh",
}
CALENDARS = (
    "*-*-* *:05/10:00 Europe/Prague",
    "*-*-* 21:00:00 Europe/Prague",
    "Sun *-*-* 22:00:00 Europe/Prague",
)


def exists(path):
    return path.exists() or path.is_symlink()


def owned(path, check):
    check(path)
    info = path.lstat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"Expected an owner-controlled path: {path}")
    return path


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, mode=0o644):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".plex-csfd-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, path)
            fsync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def atomic_json(path, data):
    atomic_write(path, (json.dumps(data, sort_keys=True) + "\n").encode(), 0o600)


def read_json(path):
    return json.loads(owned(path, file_info).read_text(encoding="utf-8"))


def verify_systemd(deploy):
    paths = [str(deploy / unit) for unit in UNITS if (deploy / unit).is_file()]
    if not paths:
        return
    subprocess.run(["systemd-analyze", "verify", "--man=no", "--generators=no",
                    "--recursive-errors=no", *paths], check=True)
    for calendar in CALENDARS:
        subprocess.run(["systemd-analyze", "calendar", calendar], stdout=subprocess.DEVNULL, check=True)


def reload_systemd():
    subprocess.run(["systemctl", "daemon-reload"], check=True)


class Host:
    def __init__(self, app, state, systemd):
        self.app = app
        self.state = state
        self.systemd = systemd
        self.releases = app / "releases"
        self.current = app / "current"
        self.journal = app / JOURNAL

    def inspect_paths(self):
        for path in (self.app, self.state, self.releases):
            if exists(path):
                owned(path, directory)
        owned(self.systemd, directory)
        if self.app.is_dir() and any(self.app.iterdir()):
            owned(self.app / MARKER, file_info)

    def inspect(self):
        self.inspect_paths()
        if not self.current.is_symlink():
            if self.current.exists():
                raise ValueError(f"Expected a release symlink: {self.current}")
            return "legacy" if (self.app / "plex_run_all.py").is_file() else None
        raw_target = os.readlink(self.current)
        target = Path(raw_target)
        if raw_target != f"releases/{target.name}":
            raise ValueError(f"Unexpected active release path: {target}")
        version = release_version(target.name)
        owned(self.releases / version, directory)
        return version

    def initialize(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        owned(self.state, directory)

    @contextmanager
    def lock(self):
        self.initialize()
        fd = os.open(self.state / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError("The runtime lock must be an owner-controlled regular file.")
            result = subprocess.run(["flock", "-w", "30", str(fd)], pass_fds=(fd,), check=False)
            if result.returncode:
                raise ValueError("Could not acquire the runtime lock within 30 seconds.")
            yield
        finally:
            os.close(fd)

    def prepare_paths(self):
        self.app.mkdir(mode=0o755, exist_ok=True)
        marker = self.app / MARKER
        if not exists(marker):
            atomic_write(marker, b"")
        owned(marker, file_info)
        self.releases.mkdir(mode=0o755, exist_ok=True)
        owned(self.releases, directory)
        fsync_dir(self.app)
        fsync_dir(self.app.parent)

    def unit_files(self):
        units = {}
        for name in UNITS:
            path = self.systemd / name
            if exists(path):
                units[name] = owned(path, file_info).read_bytes()
        return units

    def expected_units(self, version):
        if version == "legacy":
            saved = self.app / LEGACY
            if exists(saved):
                return self.decode_units(read_json(saved)["units"])
            deploy = self.app / "installed-units"
            owned(deploy, directory)
        elif version:
            deploy = self.releases / version / "deploy"
        else:
            return {}
        return {name: owned(deploy / name, file_info).read_bytes() for name in UNITS}

    def checked_units(self, version):
        old = self.unit_files()
        expected = self.expected_units(version)
        if any(expected.get(name) != content for name, content in old.items()):
            raise ValueError("An unmanaged or locally edited systemd unit exists. Review it before deploying.")
        return old

    def entry_points(self, active):
        entries = {}
        for name, target in ENTRY_POINTS.items():
            path = self.app / name
            if path.is_symlink() and active not in (None, "legacy") and os.readlink(path) == target:
                entries[name] = {"link": target}
            elif exists(path) and active == "legacy":
                owned(path, file_info)
                entries[name] = {"mode": stat.S_IMODE(path.stat().st_mode),
                                 "data": base64.b64encode(path.read_bytes()).decode("ascii")}
            elif exists(path):
                raise ValueError(f"Unexpected application entry point: {path}")
        return entries

    def config(self):
        config = self.state / "config.json"
        if exists(config):
            if not config.is_file():
                raise ValueError("The existing config.json must resolve to a file.")
            return config
        return None

    def stage(self, source, version, bundled, stage, active):
        if bundled:
            version = copy_bundle(source, stage)
        else:
            copy_source(source, stage, version)
        if not badge_files(stage) and active:
            installed = self.app if active == "legacy" else self.releases / active
            if badge_files(installed):
                for name in sorted(BADGES):
                    copy_regular(installed / name, stage / name)
                write_manifest(stage, version)
                print("The validated badge set from the current installation is included.")
        validate_assets(stage, self.config())
        verify_systemd(stage / "deploy")
        return version

    def publish(self, stage, version, dry_run):
        target = self.releases / version
        if exists(target):
            owned(target, directory)
            if validate_manifest(target) != validate_manifest(stage):
                raise ValueError(f"Version {version} already exists with different contents.")
            return
        if dry_run:
            return
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=self.releases) as work:
            pending = Path(work) / "release"
            pending.mkdir(mode=0o755)
            copy_bundle(stage, pending)
            for path in sorted(pending.rglob("*"), reverse=True):
                if path.is_file():
                    with path.open("rb") as stream:
                        os.fsync(stream.fileno())
                else:
                    fsync_dir(path)
            fsync_dir(pending)
            os.replace(pending, target)
            fsync_dir(self.releases)

    @staticmethod
    def encode_units(units):
        return {name: base64.b64encode(data).decode("ascii") for name, data in units.items()}

    @staticmethod
    def decode_units(data):
        if not isinstance(data, dict) or set(data) - set(UNITS):
            raise ValueError("Invalid systemd unit snapshot.")
        return {name: base64.b64decode(value, validate=True) for name, value in data.items()}

    def switch(self, version, units, entries):
        # The original flat installation remains available when the current link is absent.
        if version is None or version == "legacy":
            self.current.unlink(missing_ok=True)
        else:
            with tempfile.TemporaryDirectory(prefix=".switch-", dir=self.app) as work:
                link = Path(work) / "current"
                link.symlink_to(f"releases/{release_version(version)}")
                os.replace(link, self.current)
        for name in ENTRY_POINTS:
            path = self.app / name
            entry = entries.get(name)
            if entry is None:
                path.unlink(missing_ok=True)
            elif "link" in entry:
                if not path.is_symlink() or os.readlink(path) != ENTRY_POINTS[name]:
                    with tempfile.TemporaryDirectory(prefix=".switch-", dir=self.app) as work:
                        link = Path(work) / name
                        link.symlink_to(ENTRY_POINTS[name])
                        os.replace(link, path)
            else:
                atomic_write(path, base64.b64decode(entry["data"], validate=True), entry["mode"])
        fsync_dir(self.app)
        for name in UNITS:
            path = self.systemd / name
            if name in units:
                atomic_write(path, units[name])
            else:
                path.unlink(missing_ok=True)
        fsync_dir(self.systemd)
        reload_systemd()

    def recover(self):
        if not exists(self.journal):
            return False
        saved = read_json(self.journal)
        previous = saved["previous"]
        if previous not in (None, "legacy"):
            owned(self.releases / release_version(previous), directory)
        self.switch(previous, self.decode_units(saved["units"]), saved["entries"])
        self.journal.unlink()
        fsync_dir(self.app)
        return True

    def activate(self, previous, version, old_units, new_units):
        old = {"previous": previous, "units": self.encode_units(old_units),
               "entries": self.entry_points(previous)}
        if previous == "legacy":
            atomic_json(self.app / LEGACY, old)
        if version == "legacy":
            entries = read_json(self.app / LEGACY)["entries"]
        else:
            entries = {name: {"link": target} for name, target in ENTRY_POINTS.items()}
        atomic_json(self.journal, old)
        try:
            self.switch(version, new_units, entries)
        except BaseException:
            try:
                self.recover()
                print("Previous release and systemd units restored.", file=sys.stderr)
            except Exception as error:
                print(f"Recovery incomplete: {error}. Run --recover after resolving the error.", file=sys.stderr)
            raise
        self.journal.unlink()
        fsync_dir(self.app)

    def deploy(self, source, version, bundled, dry_run):
        active = self.inspect()
        if exists(self.journal):
            raise ValueError("An interrupted deployment needs --recover before checking or deploying.")
        self.checked_units(active)
        self.entry_points(active)
        with tempfile.TemporaryDirectory(prefix="plex-csfd-preflight-") as work:
            stage = Path(work)
            version = self.stage(source, version, bundled, stage, active)
            if dry_run:
                self.publish(stage, version, dry_run=True)
                print(f"Validated release {version}; active: {active or 'none'}.")
                return

            with self.lock():
                if exists(self.journal) or self.inspect() != active:
                    raise ValueError("The live deployment changed during validation. Check its status and retry.")
                old_units = self.checked_units(active)
                self.entry_points(active)
                validate_assets(stage, self.config())
                self.prepare_paths()
                self.publish(stage, version, dry_run=False)
                new_units = self.expected_units(version)
                if active != version or old_units != new_units or len(self.entry_points(active)) != len(ENTRY_POINTS):
                    self.activate(active, version, old_units, new_units)
        print(f"Active release: {version}.")

    def rollback(self, version):
        if exists(self.journal):
            raise ValueError("An interrupted deployment needs --recover before rollback.")
        active = self.inspect()
        old_units = self.checked_units(active)
        if version == "legacy":
            file_info(self.app / "plex_run_all.py")
            if active == "legacy":
                print("Active release: legacy.")
                return
            file_info(self.app / LEGACY)
            new_units = self.expected_units("legacy")
            with tempfile.TemporaryDirectory(prefix="plex-csfd-legacy-") as work:
                for name, data in new_units.items():
                    (Path(work) / name).write_bytes(data)
                verify_systemd(Path(work))
        else:
            release = owned(self.releases / release_version(version), directory)
            if validate_manifest(release)["version"] != version:
                raise ValueError("Release directory and manifest versions differ.")
            validate_assets(release, self.config())
            verify_systemd(release / "deploy")
            new_units = self.expected_units(version)
        if active != version or old_units != new_units:
            self.activate(active, version, old_units, new_units)
        print(f"Active release: {version}.")

    def status(self):
        active = self.inspect()
        print(f"Active release: {active or 'none'}.")
        if exists(self.journal):
            print("An interrupted deployment needs --recover.")
        if self.releases.is_dir():
            for path in sorted(self.releases.iterdir()):
                if not path.name.startswith(".") and path.is_dir() and not path.is_symlink():
                    print(f"  {path.name}")
        if (self.app / "plex_run_all.py").is_file():
            print("  legacy")


def interrupted(signum, frame):
    raise InterruptedError(f"Received signal {signum}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("check", "apply", "status", "recover"):
        modes.add_argument(f"--{mode}", action="store_true")
    modes.add_argument("--rollback", metavar="VERSION")
    parser.add_argument("--bundle", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("inputs", nargs="*")
    args = parser.parse_args()
    version = None
    if args.check or args.apply:
        if args.bundle and len(args.inputs) == 1:
            source = Path(args.inputs[0])
        elif not args.bundle and 1 <= len(args.inputs) <= 2:
            version = args.inputs[0]
            source = Path(args.inputs[1]) if len(args.inputs) == 2 else Path(__file__).resolve().parents[1]
        else:
            parser.error("--check or --apply requires VERSION [SOURCE].")
    elif args.inputs or args.bundle:
        parser.error("Unexpected arguments.")
    if os.geteuid() != 0:
        parser.exit(1, "Run this installer as root (sudo).\n")
    if sys.version_info < (3, 12):
        parser.exit(1, "Python 3.12 or newer is required.\n")

    host = Host(Path("/usr/local/lib/plex-csfd-cz"), Path("/var/lib/plex-csfd-cz"), Path("/etc/systemd/system"))
    os.umask(0o022)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        host.inspect_paths()
        if args.status:
            host.status()
        elif args.check:
            host.deploy(source.resolve(strict=True), version, args.bundle, dry_run=True)
        elif args.apply:
            host.deploy(source.resolve(strict=True), version, args.bundle, dry_run=False)
        elif args.recover:
            if exists(host.journal):
                with host.lock():
                    print("Previous release restored." if host.recover() else "No interrupted deployment.")
            else:
                print("No interrupted deployment.")
        else:
            with host.lock():
                host.rollback(args.rollback)
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Deployment failed: {error}\n")


if __name__ == "__main__":
    main()
