"""Match Plex movies offline, then verify only their mapped public ČSFD profiles."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
import re
from subprocess import TimeoutExpired
import time

from csfd_parse import parse_detail
from review_csfd import REQUEST_INTERVAL, SKIPPED, VERIFIED, identity_rejection, normal_fetch


_CATALOG = Path(__file__).with_name("public-wikidata.csv")
_ID = re.compile(r"[1-9][0-9]*")
_IMDB = re.compile(r"tt[0-9]{7,}")
_GUID = re.compile(r"(imdb|tmdb)://(tt[0-9]{7,}|[1-9][0-9]*)")


@dataclass(frozen=True)
class PublicIndex:
    imdb: dict[str, str | None]
    tmdb: dict[str, str | None]
    linked_ids: dict[str, tuple[str | None, str | None]]


@dataclass(frozen=True)
class MovieMatch:
    csfd: str
    imdb: str | None
    tmdb: str | None


def _consensus(previous, current):
    """Keep a unique nonempty ID. None marks conflicting linked IDs."""
    if not current:
        return previous
    if previous in {"", current}:
        return current
    return None


def load_public_index(csv_path=_CATALOG):
    """Index a local copy of the public Wikidata IMDb/film TMDB/ČSFD mappings."""
    imdb_index = {}
    tmdb_index = {}
    linked_ids = {}
    with Path(csv_path).open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        if not {"csfd", "imdb", "tmdb"} <= set(rows.fieldnames or []):
            raise ValueError("Ve veřejném katalogu chybí sloupce IMDb, TMDB nebo ČSFD")
        for row in rows:
            csfd = (row["csfd"] or "").strip()
            imdb = (row["imdb"] or "").strip()
            tmdb = (row["tmdb"] or "").strip()
            if not _ID.fullmatch(csfd):
                continue
            imdb = imdb if _IMDB.fullmatch(imdb) else ""
            tmdb = tmdb if _ID.fullmatch(tmdb) else ""
            if imdb:
                imdb_index[imdb] = _consensus(imdb_index.get(imdb, ""), csfd)
            if tmdb:
                tmdb_index[tmdb] = _consensus(tmdb_index.get(tmdb, ""), csfd)
            prior_imdb, prior_tmdb = linked_ids.get(csfd, ("", ""))
            linked_ids[csfd] = (_consensus(prior_imdb, imdb), _consensus(prior_tmdb, tmdb))
    if not (imdb_index or tmdb_index):
        raise ValueError("Veřejný katalog neobsahuje žádná použitelná propojení")
    return PublicIndex(imdb_index, tmdb_index, linked_ids)


def _plex_ids(record):
    provider_ids = {"imdb": set(), "tmdb": set()}
    for guid in record.get("guid") or []:
        match = _GUID.fullmatch(guid) if isinstance(guid, str) else None
        if not match:
            continue
        provider, identifier = match.groups()
        pattern = _IMDB if provider == "imdb" else _ID
        if pattern.fullmatch(identifier):
            provider_ids[provider].add(identifier)
    return provider_ids


def match_movie(record, index):
    """Return a unique, mutually consistent local match or raise ValueError."""
    ids = _plex_ids(record)
    if any(len(values) > 1 for values in ids.values()):
        raise ValueError("Plex eviduje více identifikátorů od stejného poskytovatele")
    imdb = next(iter(ids["imdb"]), "")
    tmdb = next(iter(ids["tmdb"]), "")
    if not (imdb or tmdb):
        raise ValueError("Plex neeviduje filmový identifikátor IMDb ani TMDB")
    lookup = {values[key] for key, values in ((imdb, index.imdb), (tmdb, index.tmdb)) if key in values}
    if None in lookup or len(lookup) > 1:
        raise ValueError("IMDb a TMDB neposkytují jednoznačné propojení na ČSFD")
    if not lookup:
        raise ValueError("V místním veřejném katalogu chybí propojení na ČSFD")
    csfd, = lookup
    linked_imdb, linked_tmdb = index.linked_ids[csfd]
    if linked_imdb is None or linked_tmdb is None:
        raise ValueError("Profil ČSFD má v místním katalogu více různých externích identifikátorů")
    if (imdb and linked_imdb and imdb != linked_imdb) or (tmdb and linked_tmdb and tmdb != linked_tmdb):
        raise ValueError("Externí identifikátor profilu ČSFD odporuje údajům z Plexu")
    return MovieMatch(csfd, linked_imdb or imdb or None, linked_tmdb or tmdb or None)


def verify_movie(record, credits, index, *, fetch=normal_fetch, include_synopsis=False):
    """Verify one film. PermissionError means the caller must stop fetching."""
    try:
        match = match_movie(record, index)
    except ValueError as error:
        return {**record, "outcome": SKIPPED, "reason": str(error)}

    mapped = {**record, "csfd": match.csfd}
    try:
        html, url = fetch(match.csfd)
        detail = parse_detail(html, match.csfd, include_synopsis=include_synopsis)
    except (ValueError, TimeoutExpired) as error:
        return {**mapped, "outcome": SKIPPED, "reason": str(error)}

    mapped_imdb = {match.imdb} if match.imdb else set()
    direct_imdb = set(detail["imdb_ids"])
    if mapped_imdb and direct_imdb and direct_imdb != mapped_imdb:
        reason = "IMDb odkaz uvedený na ČSFD odporuje místnímu propojení filmu"
    else:
        reason = identity_rejection(mapped, detail, credits or {}, mapped_imdb)
    if reason:
        return {**mapped, "outcome": SKIPPED, "reason": reason, "csfd_title": detail["titles"][0], "csfd_year": detail["year"]}
    return {
        **mapped, "outcome": VERIFIED, "score": detail["score"], "votes": detail["votes"],
        "url": url, "csfd_title": detail["titles"][0],
        **({"synopsis": detail["synopsis"]} if include_synopsis else {}),
    }


def verify_movies(records, credits_by_key, index, *, fetch=normal_fetch):
    """Yield results serially, waiting between public requests even after a failure."""
    next_request = 0.0

    def paced_fetch(csfd):
        nonlocal next_request
        delay = next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        try:
            return fetch(csfd)
        finally:
            next_request = time.monotonic() + REQUEST_INTERVAL

    for record in records:
        yield verify_movie(record, credits_by_key.get(str(record["key"])), index, fetch=paced_fetch)
