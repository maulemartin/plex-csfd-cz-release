"""Maintain the two existing Plex ČSFD rankings and check their 80+ smart filters."""

from collections import defaultdict
import re
import unicodedata
from urllib.parse import urlencode

from plex_attribution import PROJECT_CREDIT


DEFAULT_RANKING_TITLE = "ČSFD – žebříček filmů"
SMART_TITLE = "ČSFD 80 % a víc"
_PREFIX = re.compile(r"\AČSFD: (100|[1-9]?[0-9]) %(?:\Z|(?= · |\r?\n))")
_PAGE_SIZE = 80


def _id(value):
    value = str(value)
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError(f"Neplatné ID Plexu {value!r}.")
    return value


def _title(value):
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _score(movie):
    match = _PREFIX.match(movie.get("summary", "")) if movie is not None else None
    return int(match.group(1)) if match else None


def _path(path, **params):
    return f"{path}?{urlencode(params)}" if params else path


def _pages(api, path, tag, query=None, identity="ratingKey"):
    query = query or {}
    data = []
    seen = set()
    expected_total = None
    while True:
        paging = {"X-Plex-Container-Start": len(data), "X-Plex-Container-Size": _PAGE_SIZE}
        response = api(_path(path, **query, **paging))
        items = response.findall(f"./{tag}")
        fresh = {_id(item.get(identity)) for item in items}
        if len(fresh) != len(items) or fresh & seen:
            raise ValueError(f"Plex vrátil duplicitní položku v {path}.")
        seen.update(fresh)
        data.extend(items)
        total = response.get("totalSize")
        if total is not None:
            if not total.isascii() or not total.isdecimal():
                raise ValueError(f"Plex vrátil neplatnou velikost seznamu v {path}.")
            total = int(total)
            if expected_total is not None and total != expected_total:
                raise ValueError(f"Seznam Plexu se při stránkování změnil v {path}.")
            expected_total = total
        if expected_total is not None:
            if len(data) > expected_total or not items and len(data) < expected_total:
                raise ValueError(f"Plex vrátil neúplný seznam v {path}.")
            if len(data) == expected_total:
                return data
        elif len(items) < _PAGE_SIZE:
            return data


def _find_collection(api, section, title, known_id, *, replace_missing=False):
    listing = _pages(api, f"/library/sections/{section}/collections", "Directory")
    matches = [item for item in listing if _title(item.get("title", "")) == _title(title)]
    if len(matches) > 1 or matches and matches[0].get("title") != title:
        raise ValueError(f"Kolekci {title} nelze jednoznačně identifikovat v knihovně {section}.")
    known_present = known_id and any(item.get("ratingKey") == known_id for item in listing)
    if not matches:
        if known_present:
            raise ValueError(f"Spravovaná kolekce {known_id} se v Plexu jmenuje jinak.")
        return None
    key = _id(matches[0].get("ratingKey"))
    if known_id and key != known_id and (known_present or not replace_missing):
        raise ValueError(f"Kolekce {title} má jiné ID než dříve ověřená kolekce.")
    return key


def _details(api, key, section, title, smart):
    root = api(_path(f"/library/metadata/{key}", includePreferences=1, skipRefresh=1))
    nodes = root.findall("./Directory")
    if len(nodes) != 1:
        raise ValueError(f"Plex nevrátil přesná data kolekce {key}.")
    node, = nodes
    accepted_smart = {"1", "true"} if smart else {"0", "false"}
    actual_section = node.get("librarySectionID") or root.get("librarySectionID")
    if (
        node.get("type") != "collection" or node.get("ratingKey") != key or node.get("title") != title
        or node.get("smart", "0") not in accepted_smart or node.get("subtype") not in {"movie", None}
        or actual_section not in {section, None}
    ):
        raise ValueError(f"Kolekce {key} má neočekávaný název, typ nebo knihovnu.")
    return node


def _members(api, key):
    return [_id(item.get("ratingKey")) for item in _pages(api, f"/library/collections/{key}/items", "Video")]


def _server_uri(api, path):
    machine = api("/").get("machineIdentifier", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+", machine):
        raise ValueError("Plex nevrátil identifikátor serveru.")
    return f"server://{machine}/com.plexapp.plugins.library{path}"


def _create(api, section, title, uri, smart):
    api(_path("/library/collections", type=1, sectionId=section, title=title, uri=uri, smart=int(smart)), method="POST")
    key = _find_collection(api, section, title, None)
    if key is None:
        raise ValueError(f"Plex nepotvrdil vytvoření kolekce {title}.")
    _credit_new_collection(api, section, key, _details(api, key, section, title, smart))
    return key


def _credit_new_collection(api, section, key, collection):
    if collection.get("summary", "").strip():
        return
    fields = {"type": 18, "id": key, "summary.value": PROJECT_CREDIT, "summary.locked": 1}
    api(_path(f"/library/sections/{section}/all", **fields), method="PUT")


def _sorted_order(keys, movies):
    scores = {key: _score(movies.get(key)) for key in keys}
    ranked = {key for key, value in scores.items() if value is not None}
    ordered = iter(sorted(ranked, key=lambda key: (-scores[key], _title(movies[key].get("title", "")), int(key))))
    return [next(ordered) if key in ranked else key for key in keys], ranked


def _move(api, key, item, after=None):
    query = {"after": after} if after is not None else {}
    api(_path(f"/library/collections/{key}/items/{item}/move", **query), method="PUT")


def _reorder(api, key, current, expected, movable):
    items = list(current)
    moves = 0
    for index, target in enumerate(expected):
        if items[index] == target:
            continue
        if target in movable:
            _move(api, key, target, expected[index - 1] if index else None)
            items.remove(target)
            items.insert(index, target)
            moves += 1
            continue
        # Move scored blockers aside without moving an unscored manual member.
        while items[index] != target:
            item = items[index]
            if item not in movable:
                raise ValueError("Pořadí ručně přidaných filmů se neočekávaně změnilo.")
            _move(api, key, item, items[-1])
            items.append(items.pop(index))
            moves += 1
    return moves


def _smart_filter(api, section, expectations, known_id, apply):
    labels = _pages(api, f"/library/sections/{section}/label", "Directory", identity="key")
    matching = [label for label in labels if _title(label.get("title", "")) == _title(SMART_TITLE)]
    if len(matching) > 1 or matching and matching[0].get("title") != SMART_TITLE:
        raise ValueError(f"Štítek {SMART_TITLE} není v knihovně {section} jednoznačný.")
    query = {"type": 1, "label": _id(matching[0].get("key"))} if matching else None
    pathname = f"/library/sections/{section}/all"
    labelled = {_id(item.get("ratingKey")) for item in _pages(api, pathname, "Video", query)} if query else set()
    for key, score in expectations.items():
        if (key in labelled) != (score >= 80):
            raise ValueError(f"Plex nepotvrdil štítek 80 % podle skóre filmu {section}/{key}.")
    key = _find_collection(api, section, SMART_TITLE, known_id, replace_missing=True)
    if key is None and apply and labelled:
        key = _create(api, section, SMART_TITLE, _server_uri(api, _path(pathname, **query)), smart=True)
    if key is not None:
        _details(api, key, section, SMART_TITLE, smart=True)
        if set(_members(api, key)) != labelled:
            raise ValueError(f"Chytrá kolekce {key} neodpovídá výsledkům štítku {SMART_TITLE}.")
    return {"smart_id": key, "smart_count": len(labelled), "smart_verified": key is not None}


def sync_collections(api, verified_rows, *, ranking_titles=None, sorted_ids=None, smart_ids=None, apply=False):
    """Use a caller-supplied ``api(path, method='GET')`` to update managed collections."""
    ranking_titles = ranking_titles or {}
    sorted_ids = sorted_ids or {}
    smart_ids = smart_ids or {}
    by_section = defaultdict(dict)
    for row in verified_rows:
        section, key = _id(row["section"]), _id(row["key"])
        score = row["score"]
        if type(score) is not int or not 0 <= score <= 100:
            raise ValueError(f"Neočekávaná knihovna či skóre filmu {section}/{key}.")
        prior = by_section[section].setdefault(key, row)
        if (prior["title"], prior["score"]) != (row["title"], score):
            raise ValueError(f"Vstupní údaje pro film {section}/{key} si odporují.")

    result = []
    for section, rows in sorted(by_section.items()):
        library = _pages(api, f"/library/sections/{section}/all", "Video", {"type": 1})
        movies = {_id(item.get("ratingKey")): item for item in library}
        for key, row in rows.items():
            movie = movies.get(key)
            if movie is None or movie.get("type") != "movie" or movie.get("title") != row["title"] or _score(movie) != row["score"]:
                raise ValueError(f"Plex nepotvrdil identitu nebo kanonické skóre filmu {section}/{key}.")

        title = ranking_titles.get(section, DEFAULT_RANKING_TITLE)
        known = sorted_ids.get(section)
        key = _find_collection(api, section, title, _id(known) if known else None)
        if key is None and known and apply:
            raise ValueError(f"Dříve potvrzený žebříček {known} v knihovně {section} chybí.")
        smart = _smart_filter(api, section, {key: row["score"] for key, row in rows.items()}, smart_ids.get(section), apply)
        state = _details(api, key, section, title, smart=False) if key is not None else None
        existing = _members(api, key) if key is not None else []
        missing = [movie for movie in rows if movie not in existing]
        planned = existing + missing if key is not None else [movie for movie, node in movies.items() if _score(node) is not None]
        ordered, movable = _sorted_order(planned, movies)
        moves = 0
        if apply:
            if key is None:
                uri = _server_uri(api, "/library/metadata/" + ",".join(ordered))
                key = _create(api, section, title, uri, smart=False)
                state = _details(api, key, section, title, smart=False)
            elif missing:
                uri = _server_uri(api, "/library/metadata/" + ",".join(missing))
                api(_path(f"/library/collections/{key}/items", uri=uri), method="PUT")
            if state.get("collectionSort") != "2":
                api(_path(f"/library/metadata/{key}/prefs", collectionSort=2), method="PUT")
            actual = _members(api, key)
            if set(actual) != set(ordered):
                raise ValueError(f"Seznam členů spravované kolekce {key} se neočekávaně změnil.")
            moves = _reorder(api, key, actual, ordered, movable)
            if _members(api, key) != ordered or _details(api, key, section, title, smart=False).get("collectionSort") != "2":
                raise ValueError(f"Plex nepotvrdil přesné pořadí spravované kolekce {key}.")
        result.append({
            "section": section, "sorted_id": key, "added": missing if apply else [],
            "would_add": missing, "count": len(ordered), "moves": moves,
            "order_verified": apply or state is not None and state.get("collectionSort") == "2" and existing == ordered,
            **smart,
        })
    return result
