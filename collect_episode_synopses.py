"""Collect private synopsis references from exact, verified public ČSFD episode paths."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from subprocess import TimeoutExpired
import sys
from xml.etree import ElementTree as ET

from collect_csfd_tv import read_inventory, verified_chart_show
from csfd_episode_plot import read_episode_plot
from csfd_tv import PublicFetcher, episode_index_url, episode_number, parse_episode_index, profile_path


_WORD = re.compile(r"[^\W\d_]+")
_CZ_CHARS = re.compile(r"[ěščřžýáíéúůťďň]", re.I)
_ENGLISH = set(
    "the an and that with after who when during her his they their from upon which finds wants becomes through "
    "against while must into have has are then before she him as by along was were how its them out only where "
    "for more can about there film young one begins herself himself".split()
)


@dataclass
class Work:
    shows: dict
    candidates: list
    verified_shows: dict
    verified_episodes: dict
    charts: dict


def _jsonl(path):
    with Path(path).open(encoding="utf-8") as source:
        for line in source:
            if not line.endswith("\n"):
                break
            if line.strip():
                yield json.loads(line)


def _english(summary):
    words = _WORD.findall(summary.casefold())
    matches = [word for word in words if word in _ENGLISH]
    return (
        35 <= len(summary) <= 3600 and len(words) >= 12 and len(set(matches)) >= 4
        and len(matches) / len(words) >= 0.18 and len(_CZ_CHARS.findall(summary)) < 0.035 * len(summary)
    )


def _same_inventory_item(saved, item):
    titles = (saved.get("title"), str(saved.get("year")), str(saved.get("section")), saved.get("type"))
    actual = (item.get("title"), str(item.get("year")), str(item.get("section")), item.get("type"))
    return titles == actual and set(saved.get("guid") or ()) == set(item.get("guid") or ())


def _index_rows(paths, items, *, outcome):
    result = {}
    for path in paths:
        for row in _jsonl(path):
            key = str(row.get("key"))
            item = items.get(key)
            if row.get("outcome") != outcome or item is None or not _same_inventory_item(row, item):
                continue
            if row["type"] == "episode" and any(
                str(row.get(field)) != str(item.get(field)) for field in ("grandparentRatingKey", "parentIndex", "index")
            ):
                continue
            show_id, child_id, page = profile_path(row["url"])
            expected = (str(row.get("parent_csfd")), str(row["csfd"])) if row["type"] == "episode" else (str(row["csfd"]), None)
            if page != "prehled" or (show_id, child_id) != expected:
                raise ValueError(f"Neshoduje se veřejná adresa uloženého profilu {key}.")
            old = result.get(key)
            if old and (old["csfd"], old.get("parent_csfd")) != (row["csfd"], row.get("parent_csfd")):
                raise ValueError(f"Uložené zdroje ČSFD si odporují pro Plex položku {key}.")
            result[key] = row
    return result


def load_work(inventory, score_paths, chart_paths=(), language_path=None):
    shows, episodes = read_inventory(inventory)
    episode_rows = {row["key"]: row for values in episodes.values() for row in values}
    items = {**shows, **episode_rows}
    verified = _index_rows(score_paths, items, outcome="ověřeno")
    charts = _index_rows(chart_paths, shows, outcome="k ověření")
    languages = {str(row["key"]): row.get("clearlyEnglish") is True for row in _jsonl(language_path)} if language_path else {}
    candidates = []
    for saved in _jsonl(inventory):
        key = str(saved.get("key"))
        if key not in episode_rows:
            continue
        summary = ET.fromstring(saved["xml"]).get("summary", "")
        if not summary.strip():
            mode = "missing"
        elif languages.get(key, _english(summary)):
            mode = "english"
        else:
            continue
        candidates.append({**episode_rows[key], "mode": mode, "before_summary": summary})
    candidates.sort(key=lambda row: (row["mode"] != "missing", int(row["grandparentRatingKey"]), int(row["key"])))
    return Work(shows, candidates, {key: value for key, value in verified.items() if key in shows},
                {key: value for key, value in verified.items() if key in episode_rows}, charts)


def _precheck(work, row):
    parent = row["grandparentRatingKey"]
    if parent not in work.verified_shows and parent not in work.charts:
        return "Rodičovský seriál nemá ověřený profil ani veřejného kandidáta."
    show_year = str(work.shows[parent].get("year", ""))
    episode_year = (row.get("originallyAvailableAt") or str(row.get("year", "")))[:4]
    if show_year.isdecimal() and episode_year.isdecimal() and int(episode_year) < int(show_year) - 1:
        return "Plex u dílu uvádí premiéru o více než rok před začátkem ověřovaného seriálu."
    return None


class FetchBudget(Exception):
    pass


def collect_sources(work, *, fetch, max_fetch):
    """Yield source rows; caller provides a paced fetcher for approved public paths only."""
    requested = 0
    sources = {}
    errors = {}

    def bounded(public_url):
        nonlocal requested
        if requested >= max_fetch:
            raise FetchBudget
        requested += 1
        return fetch(public_url)

    for local in work.candidates:
        key, parent = local["key"], local["grandparentRatingKey"]
        result = {
            "key": key, "section": local["section"], "title": local["title"], "mode": local["mode"],
            "show_key": parent, "before_summary": local["before_summary"],
            "before_sha256": hashlib.sha256(local["before_summary"].encode()).hexdigest(),
        }
        if error := _precheck(work, local):
            yield {**result, "outcome": "deferred", "reason": error}
            continue
        if parent in errors:
            yield {**result, "outcome": "deferred", "reason": errors[parent]}
            continue
        try:
            if parent not in sources:
                try:
                    show = work.verified_shows.get(parent)
                    if show is None:
                        show = verified_chart_show(work.shows[parent], work.charts[parent], bounded)
                    listing = parse_episode_index(bounded(episode_index_url(show)), show["csfd"])
                except (ValueError, TimeoutExpired) as error:
                    errors[parent] = f"Nepodařilo se potvrdit seznam dílů daného seriálu: {error}"
                    yield {**result, "outcome": "deferred", "reason": errors[parent]}
                    continue
                sources[parent] = (show, listing)
            show, listing = sources[parent]
            pair = episode_number(local.get("parentIndex")), episode_number(local.get("index"))
            entry = listing.get(pair)
            if entry is None:
                raise ValueError("ČSFD nemá jednoznačný díl pro zvolenou řadu a číslo.")
            previous = work.verified_episodes.get(key)
            if previous is not None and (str(previous["csfd"]), str(previous["parent_csfd"])) != (entry["csfd"], entry["parent_csfd"]):
                raise ValueError("Seznam epizod odporuje dříve potvrzenému veřejnému profilu dílu.")
            verified = read_episode_plot(bounded(entry["url"]), local, entry, show)
        except FetchBudget:
            yield {**result, "outcome": "deferred", "reason": "Dosažen limit veřejných požadavků."}
            continue
        except (ValueError, TimeoutExpired) as error:
            yield {**result, "outcome": "deferred", "reason": str(error)}
            continue
        if verified is None:
            status = "identity-confirmed" if local["mode"] == "english" else "deferred"
            yield {**result, "outcome": status, "public_url": entry["url"], "csfd": entry["csfd"],
                   "reason": "Ověřený profil ČSFD neobsahuje použitelný děj epizody."}
        else:
            yield {**result, "outcome": "source-ready", **verified}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--scores", action="append", type=Path, default=[], help="local verified TV JSONL, repeatable")
    parser.add_argument("--chart-candidates", action="append", type=Path, default=[], help="local chart candidate JSONL, repeatable")
    parser.add_argument("--language-jsonl", type=Path, help="optional local key/clearlyEnglish classification")
    parser.add_argument("--mode", choices=("missing", "english", "both"), default="both")
    parser.add_argument("--fetch", action="store_true", help="make the approved public profile requests")
    parser.add_argument("--max-fetch", type=int, default=64)
    parser.add_argument("--output", type=Path, help="new private JSONL file required for --fetch")
    args = parser.parse_args(argv)
    if not 1 <= args.max_fetch <= 160:
        parser.error("--max-fetch must be between 1 and 160")
    if args.fetch and not args.output:
        parser.error("--fetch requires a new --output JSONL path")
    if not args.fetch and args.output:
        parser.error("--output is only used with --fetch")

    work = load_work(args.inventory, args.scores, args.chart_candidates, args.language_jsonl)
    if args.mode != "both":
        work.candidates = [row for row in work.candidates if row["mode"] == args.mode]
    scope = Counter((row["mode"], "eligible" if _precheck(work, row) is None else "deferred") for row in work.candidates)
    counts = {mode: {status: scope[(mode, status)] for status in ("eligible", "deferred")} for mode in ("missing", "english")}
    if not args.fetch:
        print(json.dumps({"candidates": counts, "max_fetch": args.max_fetch}, ensure_ascii=False))
        return 0

    results = Counter()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(args.output, flags, 0o600), "w", encoding="utf-8") as output:
        try:
            for record in collect_sources(work, fetch=PublicFetcher(), max_fetch=args.max_fetch):
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                output.flush()
                results[record["outcome"]] += 1
        except PermissionError as error:
            print(f"{error} Další dotazy zastaveny.", file=sys.stderr, flush=True)
            return 3
    print(json.dumps(results, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
