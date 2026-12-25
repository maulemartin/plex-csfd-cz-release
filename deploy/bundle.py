"""Build and validate a release using the same file set locally and over SSH."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

UNITS = (
    "plex-csfd-cz@.service",
    "plex-csfd-cz-watch.timer",
    "plex-csfd-cz-evening.timer",
    "plex-csfd-cz-weekly.timer",
)
FILES = frozenset("""
    LICENSE README.md config.example.json
    collect_csfd_tv.py collect_episode_synopses.py csfd_episode_plot.py csfd_parse.py
    csfd_plot_local.py csfd_score.py csfd_tv.py get_public_tv_charts.py
    plex_all_videos.py plex_attribution.py plex_auto.py plex_auto_collections.py
    plex_auto_notes.py plex_auto_probe.py plex_csfd_config.py plex_czech_tracks.py
    plex_poster_jobs.py plex_poster_native.py plex_poster_renderer.py plex_run_all.py
    plex_translate_existing.py plex_tv_collections.py plex_video_languages.py
    plex_wide_meta.py review_csfd.py tv_chart_candidates.py
    translator.py translator_install.sh translator_unpack.py
    translator-requirements.arm64.txt translator-requirements.in
    tools/generate_badges.swift tools/make_badges.py tools/public-tv-mapping.rq
    deploy/install.sh deploy/send-bundle.sh deploy/run-automation
    deploy/refresh-index.py deploy/bundle.py deploy/release.py
""".split()) | {f"deploy/{unit}" for unit in UNITS}
BADGES = frozenset(f"score-badges/{index}.png" for index in range(1001))
MANIFEST = "release-manifest.json"


def release_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise ValueError("VERSION must contain 1–64 letters, digits, dots, underscores or hyphens.")
    if value == "legacy":
        raise ValueError("The version name 'legacy' is reserved for the original installation.")
    return value


def file_info(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    return path


def directory(path):
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f"Expected a real directory: {path}")
    return path


def copy_regular(source, destination):
    file_info(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination, follow_symlinks=False)
    file_info(destination)
    executable = destination.name in {"run-automation", "translator_install.sh"}
    destination.chmod(0o755 if executable else 0o644)


def badge_files(root):
    path = root / "score-badges"
    if not path.exists() and not path.is_symlink():
        return frozenset()
    directory(path)
    names = {f"score-badges/{entry.name}" for entry in path.iterdir()}
    missing = BADGES - names
    unexpected = names - BADGES
    if missing or unexpected:
        details = f"missing {min(missing)}" if missing else f"unexpected {min(unexpected)}"
        raise ValueError(f"Invalid score badge set: {details}")
    return BADGES


def manifest_files(root, names):
    hashes = {}
    for name in sorted(names):
        with file_info(root / name).open("rb") as stream:
            hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashes


def write_manifest(root, version):
    manifest = {"schema": 1, "version": release_version(version),
                "files": manifest_files(root, FILES | badge_files(root))}
    (root / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def validate_manifest(root):
    directory(root)
    for name in ("deploy", "tools"):
        directory(root / name)
    manifest = json.loads(file_info(root / MANIFEST).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) != {"schema", "version", "files"} or manifest["schema"] != 1:
        raise ValueError("Invalid release manifest.")
    release_version(manifest["version"])
    names = FILES | badge_files(root)
    actual = set()
    for path in root.rglob("*"):
        if path.is_dir() and not path.is_symlink() and path.parent == root and path.name in {
            "deploy", "tools", "score-badges",
        }:
            continue
        file_info(path)
        actual.add(path.relative_to(root).as_posix())
    if actual != names | {MANIFEST}:
        raise ValueError("The release inventory differs from the supported file list.")
    if manifest["files"] != manifest_files(root, names):
        raise ValueError("The SHA-256 manifest differs from the bundle contents.")
    return manifest


def copy_source(source, target, version):
    for name in ("deploy", "tools"):
        directory(source / name)
    for name in sorted(FILES | badge_files(source)):
        copy_regular(source / name, target / name)
    write_manifest(target, version)


def copy_bundle(source, target):
    manifest = validate_manifest(source)
    for name in sorted(set(manifest["files"]) | {MANIFEST}):
        copy_regular(source / name, target / name)
    if validate_manifest(target) != manifest:
        raise ValueError("The source bundle changed while copying.")
    return manifest["version"]


def validate_assets(root, config=None):
    manifest = validate_manifest(root)
    for name in manifest["files"]:
        if name.endswith(".py"):
            compile((root / name).read_bytes(), name, "exec")
        elif name.endswith(".sh"):
            subprocess.run(["bash", "-n", str(root / name)], check=True)
    subprocess.run(["sh", "-n", str(root / "deploy/run-automation")], check=True)

    # These imports and the configuration parser do not contact Plex or the network.
    # Run them in a separate interpreter so installed modules never shadow deploy code.
    probe = """
from pathlib import Path
import sys
import plex_all_videos
import plex_run_all
from plex_csfd_config import load_settings
from plex_poster_renderer import MAX_SPRITE_BYTES, _png_size

sprites = Path('score-badges')
if sprites.is_dir():
    try:
        from PIL import Image
    except ImportError:
        raise SystemExit('Pillow is required to validate score badges (Debian: python3-pil).')
    for index in range(1001):
        badge = sprites / f'{index}.png'
        try:
            if not 1 <= badge.stat().st_size <= MAX_SPRITE_BYTES:
                raise ValueError('unexpected file size')
            width, height = _png_size(badge.read_bytes())
            if not (16 <= width <= 3000 and 8 <= height <= 1500 and 1.5 <= width / height <= 6):
                raise ValueError('unexpected badge dimensions')
            with Image.open(badge, formats=['PNG']) as image:
                if getattr(image, 'n_frames', 1) != 1:
                    raise ValueError('expected a single PNG frame')
                image.verify()
            with Image.open(badge, formats=['PNG']) as image:
                image.load()
        except (OSError, ValueError, SyntaxError) as error:
            raise SystemExit(f'Invalid score badge {badge.name}: {error}') from None

load_settings('config.example.json')
if len(sys.argv) > 1:
    try:
        load_settings(sys.argv[1])
    except (OSError, ValueError):
        raise SystemExit('The existing config.json could not be read or is invalid.') from None
"""
    subprocess.run([sys.executable, "-E", "-s", "-B", "-c", probe, *([str(config)] if config else [])],
                   cwd=root, check=True)


def build_archive(source, version, output):
    with tempfile.TemporaryDirectory(prefix="plex-csfd-bundle-") as work:
        stage = Path(work)
        copy_source(source, stage, version)
        validate_assets(stage)
        manifest = validate_manifest(stage)
        with tarfile.open(output, "x:gz") as archive:
            for name in sorted(set(manifest["files"]) | {MANIFEST}):
                archive.add(stage / name, arcname=name, recursive=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("version")
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.exit(1, "Python 3.12 or newer is required.\n")
    try:
        build_archive(args.source.resolve(strict=True), args.version, args.archive)
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Bundle validation failed: {error}\n")
