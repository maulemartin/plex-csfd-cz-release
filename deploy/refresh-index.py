"""Refresh the whole public Wikidata film cross-reference without sending Plex data."""
from __future__ import annotations

import csv
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

# The public index has three columns and does not include titles or any local input.
URL = "https://query-next.wikidata.org/sparql"
QUERY = """SELECT ?csfd ?imdb ?tmdb WHERE {
  ?item wdt:P2529 ?csfd .
  OPTIONAL { ?item wdt:P345 ?imdb }
  OPTIONAL { ?item wdt:P4947 ?tmdb }
  FILTER(BOUND(?imdb) || BOUND(?tmdb))
}"""
FIELDS = ["csfd", "imdb", "tmdb"]
VALID_CSFD = re.compile(r"[1-9][0-9]*")
VALID_IMDB = re.compile(r"tt[0-9]{7,}")
VALID_TMDB = re.compile(r"[1-9][0-9]*")
MINIMUM_ROWS = 100_000
REFRESH_SECONDS = 30 * 24 * 60 * 60


def check_csv(path: Path) -> int:
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != FIELDS:
            raise ValueError("the public index has unexpected columns")
        total = usable = 0
        for row in reader:
            total += 1
            if (None in row or not all(isinstance(row.get(key), str) for key in FIELDS)):
                raise ValueError("an index row is truncated or malformed")
            if VALID_CSFD.fullmatch(row["csfd"]) and (
                VALID_IMDB.fullmatch(row["imdb"]) or VALID_TMDB.fullmatch(row["tmdb"])
            ):
                usable += 1
        if usable < MINIMUM_ROWS or usable * 100 < total * 99:
            raise ValueError("the public index is too small or contains too many malformed references")
        return total


def refresh(destination: Path, now: float | None = None) -> None:
    now = time.time() if now is None else now
    if destination.exists() and now - destination.stat().st_mtime < REFRESH_SECONDS:
        print("Public Wikidata index is recent.")
        return
    with tempfile.NamedTemporaryFile(prefix=".public-wikidata-", dir=destination.parent, delete=False) as handle:
        candidate = Path(handle.name)
    try:
        completed = subprocess.run(
            [
                "/usr/bin/curl", "--disable", "--silent", "--show-error", "--fail",
                "--proto", "=https", "--connect-timeout", "8", "--max-time", "150",
                "--max-filesize", "67108864", "--get", "--data-urlencode", f"query={QUERY}",
                "--header", "Accept: text/csv", "--user-agent", "Plex-CSFD-CZ/1.0 (public index refresh)",
                "--output", str(candidate), "--write-out", "%{http_code}", URL,
            ],
            capture_output=True, text=True, timeout=160, check=False,
        )
        if completed.returncode != 0 or completed.stdout.strip() != "200":
            raise ValueError(f"public Wikidata download failed (HTTP {completed.stdout.strip() or 'unknown'})")
        new_rows = check_csv(candidate)
        if destination.exists():
            old_rows = check_csv(destination)
            if new_rows * 10 < old_rows * 7:
                raise ValueError("the public index suddenly has substantially fewer rows")
        with candidate.open("rb") as file:
            os.fsync(file.fileno())
        os.replace(candidate, destination)
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        print(f"Refreshed public Wikidata index ({new_rows} rows).")
    finally:
        candidate.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        refresh(Path(os.environ.get("PLEX_CSFD_STATE", "/var/lib/plex-csfd-cz")) / "public-wikidata.csv")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Public index was not replaced: {error}") from None
