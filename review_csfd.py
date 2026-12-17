"""Recheck skipped Plex films against their mapped public ČSFD profiles."""

from collections import Counter, defaultdict
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import unicodedata
from urllib.parse import urlparse

from csfd_parse import parse_detail


WORK = Path(__file__).resolve().parent
VERIFIED = "ověřeno"
SKIPPED = "přeskočeno"
REQUEST_INTERVAL = 1.7


def normalized(value):
    text = unicodedata.normalize("NFKD", (value or "").casefold().replace("&", " and "))
    text = "".join(character for character in text if not unicodedata.combining(character))
    return " ".join(re.findall(r"\w+", text))


def normal_fetch(csfd):
    if not re.fullmatch(r"[1-9][0-9]*", csfd):
        raise ValueError("Neplatný veřejný identifikátor ČSFD")
    url = f"https://www.csfd.cz/film/{csfd}/prehled/"
    response = subprocess.run(
        [
            "curl", "-q", "-sSL", "--max-time", "12", "--connect-timeout", "5",
            "--max-redirs", "4", "--max-filesize", "4000000", "--proto", "=https",
            "--proto-redir", "=https", "-w", "\n%{http_code} %{url_effective}", url,
        ],
        capture_output=True,
        timeout=15,
    )
    document, separator, metadata = response.stdout.rpartition(b"\n")
    status, _, effective = metadata.decode("utf-8", "replace").partition(" ")
    header = document[:16000].lower()
    challenge = any(
        marker in header for marker in (
            b"making sure you", b"<title>oh noes!", b"<title>access denied",
            b"<title>just a moment", b"anubis_challenge", b"cf-chl-",
        )
    )
    if status in {"401", "403", "429", "503"} or challenge:
        raise PermissionError(f"ČSFD vrátila ochranu nebo omezila dostupnost (HTTP {status or '?'})")
    if response.returncode or not separator or status != "200":
        raise ValueError(f"ČSFD HTTP {status or '?'}, curl {response.returncode}")
    target = urlparse(effective)
    if target.scheme != "https" or target.netloc.lower() not in {"csfd.cz", "www.csfd.cz"}:
        raise ValueError("Nečekaná doména cílové stránky ČSFD")
    if not re.fullmatch(rf"/film/{csfd}(?:-[^/]+)?(?:/prehled)?/?", target.path):
        raise ValueError("Nečekaný identifikátor cílové stránky ČSFD")
    return document, effective


def known_imdb(record):
    ids = set()
    for guid in record.get("guid") or []:
        match = re.fullmatch(r"imdb://(tt[0-9]{7,})", guid)
        if match:
            ids.add(match.group(1))
    return ids


def names(values):
    return {name for name in map(normalized, values) if name}


def identity_rejection(record, detail, credits, mapped_imdb):
    if str(record["csfd"]) != str(detail["id"]):
        return "Neshoduje se přesný identifikátor stránky ČSFD"
    plex_imdb = known_imdb(record)
    detail_imdb = set(detail["imdb_ids"])
    if len(plex_imdb) > 1 or (plex_imdb and detail_imdb and plex_imdb != detail_imdb):
        return "Neshodují se přímo uvedené identifikátory IMDb"
    if len(mapped_imdb) > 1 and (not plex_imdb or plex_imdb != detail_imdb):
        return "Stejné ID ČSFD je ve vstupu spojeno s více různými IMDb ID"

    try:
        year_difference = abs(int(record["year"]) - int(detail["year"]))
    except (TypeError, ValueError):
        return "Rok filmu se nepodařilo ověřit"
    if year_difference > 1:
        return "Rok filmu na ČSFD se liší o více než jeden rok"

    plex_directors = names(credits.get("directors", []))
    csfd_directors = names(detail["directors"])
    shared_directors = plex_directors & csfd_directors
    title_match = bool(names([record.get("title"), record.get("original")]) & names(detail["titles"]))
    if title_match and year_difference == 0:
        if plex_directors and csfd_directors and not shared_directors:
            return "Údaje o režii filmu se rozcházejí"
        return None

    shared_cast = (names(credits.get("cast", [])) & names(detail.get("cast", []))) - (plex_directors | csfd_directors)
    minimum_cast = 1 if title_match else 2
    if not shared_directors or len(shared_cast) < minimum_cast:
        return "Rozdíl v názvu nebo roce nepotvrdila dostatečná shoda režie a obsazení"
    return None


def read_pending(work):
    candidates = json.loads((work / "candidates.json").read_text(encoding="utf-8"))
    mapped_by_key = {str(record["key"]): record for record in candidates}
    mapped_imdb = defaultdict(set)
    for record in candidates:
        mapped_imdb[str(record["csfd"])].update(known_imdb(record))

    first_pass_by_key = {}
    with (work / "ratings.jsonl").open(encoding="utf-8") as results:
        for line in results:
            if not line.endswith("\n"):
                break
            if not line.strip():
                continue
            first_pass = json.loads(line)
            first_pass_by_key[str(first_pass["key"])] = first_pass

    grouped = defaultdict(list)
    for key, first_pass in first_pass_by_key.items():
        record = mapped_by_key.get(key)
        if first_pass.get("outcome") != SKIPPED or record is None:
            continue
        if str(first_pass.get("csfd")) != str(record["csfd"]) or known_imdb(first_pass) != known_imdb(record):
            continue
        grouped[str(record["csfd"])].append(record)
    return grouped, mapped_imdb


@contextmanager
def private_results(path):
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "a+", encoding="utf-8") as results:
        if not stat.S_ISREG(os.fstat(results.fileno()).st_mode):
            raise ValueError("Výstup druhé kontroly není soubor")
        fcntl.flock(results, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(results.fileno(), 0o600)
        results.seek(0)
        yield results


def reviewed_row(record, detail, url, credits, mapped_imdb):
    reason = identity_rejection(record, detail, credits, mapped_imdb)
    title = detail["titles"][0]
    if reason:
        return {**record, "outcome": SKIPPED, "reason": reason, "csfd_title": title, "csfd_year": detail["year"]}
    return {
        **record, "outcome": VERIFIED, "score": detail["score"], "votes": detail["votes"],
        "url": url, "csfd_title": title,
    }


def main(work=WORK):
    grouped, mapped_imdb = read_pending(work)
    credits = json.loads((work / "credits.json").read_text(encoding="utf-8"))
    counts = Counter()
    requested = 0
    blocked = False
    with private_results(work / "ratings-reviewed.jsonl") as results:
        previous = {str(json.loads(line)["key"]) for line in results if line.strip()}
        for film_id, records in grouped.items():
            pending = [record for record in records if str(record["key"]) not in previous]
            if not pending:
                continue
            if requested:
                time.sleep(REQUEST_INTERVAL)
            requested += 1
            try:
                html, url = normal_fetch(film_id)
                detail = parse_detail(html, film_id)
            except PermissionError as error:
                print(f"{error}. Načítání končí.", flush=True)
                blocked = True
                break
            except (ValueError, subprocess.TimeoutExpired) as error:
                rows = [{**record, "outcome": SKIPPED, "reason": str(error)} for record in pending]
            else:
                rows = [
                    reviewed_row(record, detail, url, credits.get(str(record["key"]), {}), mapped_imdb[film_id])
                    for record in pending
                ]
            for row in rows:
                results.write(json.dumps(row, ensure_ascii=False) + "\n")
                counts[row["outcome"]] += 1
            results.flush()

    print(f"Druhá kontrola ČSFD skončila. Stránek {requested}, výsledky {dict(counts)}.", flush=True)
    return 3 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
