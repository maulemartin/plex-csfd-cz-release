"""Exercise deployment against disposable paths and synthetic PNGs."""

from contextlib import redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zlib

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "deploy"))
from bundle import (
    BADGES, FILES, MANIFEST, UNITS, build_archive, copy_bundle, validate_manifest,
)
from release import ENTRY_POINTS, MARKER, Host, atomic_json


def sample_png():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", 32, 8, 8, 6, 0, 0, 0)
    rows = (b"\x00" + b"\x10\x20\x30\xff" * 32) * 8
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def package_files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="plex-deploy-test-")
        self.addCleanup(work.cleanup)
        self.temp = Path(work.name)
        self.source = self.temp / "source"
        for name in FILES:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, path)
        self.host = Host(self.temp / "app", self.temp / "state", self.temp / "systemd")
        self.host.systemd.mkdir()
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.reload = self.enterContext(patch("release.reload_systemd"))

    def install(self, version, check=False):
        self.host.deploy(self.source, version, bundled=False, dry_run=check)

    def rollback(self, version):
        with self.host.lock():
            self.host.rollback(version)

    def create_badges(self):
        try:
            import PIL
        except ImportError:
            self.skipTest("Install Pillow (Debian: python3-pil) to exercise complete badge validation.")
        sprites = self.source / "score-badges"
        sprites.mkdir()
        image = sample_png()
        for name in BADGES:
            (self.source / name).write_bytes(image)

    def create_legacy(self):
        self.host.app.mkdir()
        self.host.state.mkdir(mode=0o700)
        (self.host.app / MARKER).touch()
        (self.host.app / "plex_run_all.py").write_text("# original application\n")
        old_runner = self.host.app / "run-automation"
        old_runner.write_text("#!/bin/sh\n# original launcher\n")
        old_runner.chmod(0o755)
        snapshots = self.host.app / "installed-units"
        snapshots.mkdir()
        for name in UNITS:
            content = (SOURCE / "deploy" / name).read_bytes()
            (snapshots / name).write_bytes(content)
            (self.host.systemd / name).write_bytes(content)
        (self.host.state / "config.json").write_text('{"libraries": []}\n')
        (self.host.state / "seed-csfd.json").write_text('{"synthetic": true}\n')
        (self.host.state / "public-wikidata.csv").write_text("synthetic,data\n")
        for name in ("translation", "venv"):
            path = self.host.app / name
            path.mkdir()
            (path / "local-data").write_text("preserved")

    def test_check_and_missing_badge_leave_host_untouched(self):
        self.install("1.0", check=True)
        self.assertFalse(self.host.app.exists())
        self.assertFalse(self.host.state.exists())
        self.reload.assert_not_called()
        self.install("1.0")
        before = package_files(self.temp / "app")
        sprites = self.source / "score-badges"
        sprites.mkdir()
        for name in BADGES - {"score-badges/1000.png"}:
            (self.source / name).write_bytes(sample_png())
        with self.assertRaisesRegex(ValueError, "missing score-badges/1000.png"):
            self.install("2.0")
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertEqual(package_files(self.temp / "app"), before)
        self.reload.assert_called_once()

    def test_badges_validate_png_data_and_are_carried_forward(self):
        self.create_badges()
        self.install("1.0")
        sprites = self.source / "score-badges"
        corrupt = sprites / "999.png"
        data = bytearray(corrupt.read_bytes())
        data[50] ^= 0x40
        corrupt.write_bytes(data)
        with self.assertRaises(subprocess.CalledProcessError):
            self.install("broken")
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertFalse((self.host.releases / "broken").exists())
        shutil.rmtree(sprites)
        self.install("2.0")
        manifest = validate_manifest(self.host.current.resolve())
        self.assertEqual(set(manifest["files"]) & BADGES, BADGES)

    def test_symlink_badge_is_rejected(self):
        self.create_badges()
        badge = self.source / "score-badges/5.png"
        badge.unlink()
        badge.symlink_to("6.png")
        with self.assertRaisesRegex(ValueError, "Expected a regular file"):
            self.install("1.0")
        self.assertFalse(self.host.app.exists())

    def test_legacy_config_units_entry_points_and_translation_survive_rollback(self):
        self.create_legacy()
        before_state = package_files(self.host.state)
        before_units = package_files(self.host.systemd)
        before_runner = (self.host.app / "run-automation").read_bytes()
        with patch("release.verify_systemd"):
            self.install("1.0")
            for name, target in ENTRY_POINTS.items():
                self.assertEqual(os.readlink(self.host.app / name), target)
            (self.source / "README.md").write_text("Synthetic version 2.0")
            self.install("2.0")
            self.rollback("1.0")
            self.assertEqual(self.host.inspect(), "1.0")
            self.rollback("legacy")
        self.assertEqual(self.host.inspect(), "legacy")
        self.assertEqual((self.host.app / "run-automation").read_bytes(), before_runner)
        self.assertEqual((self.host.app / "run-automation").stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.host.app / "refresh-index.py").exists())
        self.assertEqual(package_files(self.host.systemd), before_units)
        self.assertEqual({name: data for name, data in package_files(self.host.state).items()
                          if name != "run.lock"}, before_state)
        for name in ("translation", "venv"):
            self.assertEqual((self.host.app / name / "local-data").read_text(), "preserved")

    def test_reload_failure_rolls_back_units_and_current(self):
        self.install("1.0")
        unit = self.source / "deploy" / UNITS[1]
        unit.write_text(unit.read_text().replace("AccuracySec=30s", "AccuracySec=45s"))
        before_units = package_files(self.host.systemd)
        self.reload.side_effect = [OSError("Synthetic reload failure"), None]
        with self.assertRaisesRegex(OSError, "Synthetic reload failure"):
            self.install("2.0")
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertEqual(package_files(self.host.systemd), before_units)
        self.assertFalse(self.host.journal.exists())
        self.reload.side_effect = None
        self.install("2.0")
        self.assertEqual(self.host.inspect(), "2.0")

    def test_failed_first_deployment_restores_empty_activation(self):
        self.reload.side_effect = [OSError("Synthetic reload failure"), None]
        with self.assertRaises(OSError):
            self.install("1.0")
        self.assertIsNone(self.host.inspect())
        self.assertFalse(self.host.current.is_symlink())
        self.assertFalse(self.host.journal.exists())
        self.assertFalse(any(self.host.systemd.iterdir()))
        self.assertTrue(all(not (self.host.app / name).is_symlink() for name in ENTRY_POINTS))

    def test_interrupted_switch_recovers_from_persistent_journal(self):
        self.install("1.0")
        before_units = package_files(self.host.systemd)
        atomic_json(self.host.journal, {"previous": "1.0",
                                        "units": self.host.encode_units(self.host.unit_files()),
                                        "entries": self.host.entry_points("1.0")})
        self.host.current.unlink()
        (self.host.systemd / UNITS[-1]).write_text("interrupted write")
        with self.assertRaisesRegex(ValueError, "--recover"):
            self.install("2.0")
        with self.host.lock():
            self.assertTrue(self.host.recover())
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertEqual(package_files(self.host.systemd), before_units)
        self.assertFalse(self.host.journal.exists())

    def test_failed_recovery_keeps_journal_for_retry(self):
        self.install("1.0")
        self.reload.side_effect = OSError("Synthetic reload failure")
        with self.assertRaises(OSError):
            self.install("2.0")
        self.assertTrue(self.host.journal.exists())
        self.reload.side_effect = None
        with self.host.lock():
            self.assertTrue(self.host.recover())
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertFalse(self.host.journal.exists())

    def test_lock_contention_prevents_publication(self):
        self.install("1.0")
        with self.host.lock():
            result = subprocess.run(["flock", "-n", str(self.host.state / "run.lock"), "true"],
                                    check=False)
            self.assertEqual(result.returncode, 1)
            real_run = subprocess.run

            def no_wait(command, *args, **kwargs):
                if command[:3] == ["flock", "-w", "30"]:
                    return real_run(["flock", "-n", command[3]], *args, **kwargs)
                return real_run(command, *args, **kwargs)

            with patch("release.subprocess.run", side_effect=no_wait):
                with self.assertRaisesRegex(ValueError, "runtime lock"):
                    self.install("2.0")
        self.assertEqual(self.host.inspect(), "1.0")
        self.assertFalse((self.host.releases / "2.0").exists())

    def test_repeated_version_is_idempotent_and_version_content_cannot_change(self):
        self.install("1.0")
        self.install("1.0")
        self.reload.assert_called_once()
        (self.source / "README.md").write_text("Changed")
        with self.assertRaisesRegex(ValueError, "different contents"):
            self.install("1.0")
        self.assertEqual(self.host.inspect(), "1.0")

    def test_invalid_configuration_or_locally_edited_unit_stops_update(self):
        self.install("1.0")
        config = self.host.state / "config.json"
        config.write_text('{"synthetic": true}')
        with self.assertRaises(subprocess.CalledProcessError):
            self.install("2.0")
        self.assertEqual(config.read_text(), '{"synthetic": true}')
        config.write_text('{"libraries": []}')
        unit = self.host.systemd / UNITS[0]
        unit.write_text("locally edited")
        with self.assertRaisesRegex(ValueError, "locally edited"):
            self.install("2.0")
        self.assertEqual(unit.read_text(), "locally edited")
        self.assertEqual(self.host.inspect(), "1.0")

    def test_sender_packaging_excludes_private_files_and_receiver_checks_manifest(self):
        for name in ("config.json", "seed-csfd.json", "untracked.py", "deploy/diagnostic.py"):
            (self.source / name).write_text("synthetic private data")
        archive_path = self.temp / "bundle.tar.gz"
        build_archive(self.source, "test.1", archive_path)
        unpacked = self.temp / "unpacked"
        unpacked.mkdir()
        with tarfile.open(archive_path) as archive:
            entries = archive.getmembers()
            self.assertEqual({entry.name for entry in entries}, FILES | {MANIFEST})
            self.assertTrue(all(entry.isfile() for entry in entries))
            archive.extractall(unpacked, filter="data")
        self.host.deploy(unpacked, None, bundled=True, dry_run=True)
        (unpacked / "plex_auto.py").write_text("# changed during transport")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            copy_bundle(unpacked, self.temp / "copy")

    def test_invalid_systemd_unit_is_rejected_before_publication(self):
        path = self.source / "deploy" / UNITS[0]
        path.write_text(path.read_text().replace("Type=oneshot", "Type=unsupported"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.install("1.0")
        self.assertFalse(self.host.app.exists())
        self.reload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
