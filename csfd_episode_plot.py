"""Read an episode synopsis only after confirming the show's and episode's identity."""

from __future__ import annotations

from datetime import date
from difflib import SequenceMatcher
import hashlib
import re
from urllib.parse import urlsplit

from csfd_parse import _date_year, _imdb_ids, _json_object
from csfd_tv import CODE, EPISODE_TYPE, canonical_profile, episode_number, plex_ids, profile_path, title_names, visible_aliases
from review_csfd import normalized


_GENERIC_WORDS = r"(?:epizoda|episode|dil|cast|kapitola|chapter|chapitre|part|partie)"
_GENERIC_TITLE = re.compile(rf"(?:{_GENERIC_WORDS}(?: [0-9]+)?|[0-9]+ {_GENERIC_WORDS}|s ?[0-9]+ ?e ?[0-9]+)")
_PREMIERE_DATE = re.compile(r"(?<!\d)([0-9]{1,2})\.\s*([0-9]{1,2})\.\s*([0-9]{4})(?!\d)")


def _iso_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _premieres(profile, metadata):
    result = {_iso_day(metadata.get(key)) for key in ("dateCreated", "datePublished")}
    for box in profile.descendants(css_class="box-premieres"):
        for day, month, year in _PREMIERE_DATE.findall(box.text()):
            try:
                result.add(date(int(year), int(month), int(day)).isoformat())
            except ValueError:
                continue
    return result - {None}


def _episode_identity(profile, recent, local, expected, verified_show):
    if str(recent.get("type_translation", "")).casefold() != EPISODE_TYPE:
        raise ValueError("ČSFD stránku neoznačuje jako samostatnou epizodu.")
    headers = list(profile.descendants(css_class="film-header"))
    headings = list(headers[0].descendants("h1")) if len(headers) == 1 else []
    heading = headings[0].text() if len(headings) == 1 else ""
    code = CODE.search(heading)
    if code is None:
        raise ValueError("Přímo na profilu chybí číslo epizody ČSFD.")
    season = episode_number(local.get("parentIndex", local.get("season")))
    episode = episode_number(local.get("index", local.get("episode")))
    public_season, public_episode = (int(value) if value is not None else None for value in code.groups())
    expected_season = season if expected.get("explicit_season") else None
    if (season, episode) != (expected["season"], expected["episode"]) or min(season, episode) < 1:
        raise ValueError("Číslo řady nebo epizody Plexu nesouhlasí s veřejným indexem.")
    if (public_season, public_episode) != (expected_season, episode) or public_season is None and season != 1:
        raise ValueError("Profil ČSFD nepotvrdil přesnou řadu a číslo epizody.")

    metadata = []
    for script in profile.descendants("script"):
        if script.attrs.get("type") == "application/ld+json":
            item = _json_object(script.raw_text(), "metadata epizody")
            if item.get("@type") in {"TVSeries", "TVEpisode"}:
                metadata.append(item)
    if len(metadata) != 1:
        raise ValueError("ČSFD nevrátila jednoznačná metadata epizody.")
    item, = metadata
    recent_name = normalized(recent.get("value"))
    title = heading[:code.start()].strip()
    aliases = {normalized(name) for name in (title, *visible_aliases(headers[0])) if name}
    if not title or normalized(item.get("name")) != recent_name or not recent_name.endswith(normalized(title)):
        raise ValueError("Názvy epizody na profilu ČSFD si odporují.")
    if normalized(expected["title"]) not in aliases:
        raise ValueError("Přímý profil ČSFD nesouhlasí s názvem epizody v indexu.")
    years = {_date_year(recent.get("year")), _date_year(item.get("dateCreated"))} - {None}
    local_date = _iso_day(local.get("originallyAvailableAt") or local.get("airDate"))
    local_year = _date_year(local_date) or _date_year(local.get("year"))
    if len(years) != 1 or local_year is not None and local_year not in years:
        raise ValueError("Rok uvedení epizody ČSFD nesouhlasí s Plexem.")

    show_names = title_names(verified_show) | {normalized(local.get("grandparentTitle")), normalized(verified_show.get("csfd_title"))}
    names = {name for name in title_names(local) - show_names if not _GENERIC_TITLE.fullmatch(name)}
    imdb = plex_ids(local)["imdb"]
    public_imdb = set(_imdb_ids(profile, item))
    if imdb and public_imdb and imdb != public_imdb:
        raise ValueError("ČSFD a Plex uvádějí jiné IMDb ID epizody.")
    if not (names & aliases or local_date in _premieres(profile, item) or imdb and imdb == public_imdb):
        raise ValueError("Obecný nebo jiný název epizody nepotvrdilo datum ani přímé IMDb ID.")
    return title, season, episode


def read_episode_plot(html, local, expected, verified_show):
    """Return local source material for drafting, without depending on a rating."""
    if (
        local.get("type") != "episode" or verified_show.get("type") != "show"
        or verified_show.get("outcome") != "ověřeno"
        or not local.get("grandparentRatingKey")
        or str(local["grandparentRatingKey"]) != str(verified_show.get("key"))
        or local.get("section") != verified_show.get("section")
    ):
        raise ValueError("Epizoda Plexu nemá potvrzenou vazbu na daný seriál.")
    show_id, child_id = str(verified_show["csfd"]), str(expected["csfd"])
    address = expected["url"]
    if str(expected["parent_csfd"]) != show_id or urlsplit(address).query or profile_path(address) != (show_id, child_id, "prehled"):
        raise ValueError("Adresa epizody ČSFD nepatří potvrzenému seriálu.")
    _, profile, recent, url = canonical_profile(html, show_id, child_id)
    if urlsplit(url).query:
        raise ValueError("Přímý profil epizody ČSFD nemá čistou kanonickou adresu.")
    title, season, episode = _episode_identity(profile, recent, local, expected, verified_show)

    blocks = [block for area in profile.descendants(css_class="body--plots") for block in area.descendants(css_class="plot-full")]
    if not blocks:
        return None
    if len(blocks) != 1:
        raise ValueError("ČSFD uvádí více hlavních popisů epizody.")
    block, = blocks
    lines = [para.text(skip=("span-more-small",)) for para in block.descendants("p")]
    text = "\n\n".join(line for line in lines if line)
    if len(text) < 35:
        return None
    source = [em.text().strip("() ") for em in block.descendants("em", "span-more-small") if em.text()]
    return {
        "public_url": url, "csfd": child_id, "parent_csfd": show_id, "title": title, "season": season,
        "episode": episode, "source_credit": source, "source_text": text,
        "source_hash": hashlib.sha256(text.encode()).hexdigest(),
    }


def plan_missing_synopsis(current, draft, source, *, owned_heading=None):
    """Attach independently drafted text to a blank synopsis or exact owned heading."""
    words = normalized(draft).split()
    original = normalized(source["source_text"]).split()
    if len(words) < 6 or len(draft) > 420 or not draft.strip():
        raise ValueError("Návrh musí obsahovat stručný vlastnoručně formulovaný popis.")
    compare = SequenceMatcher(None, words, original, autojunk=False)
    if compare.find_longest_match(0, len(words), 0, len(original)).size >= 7 or compare.ratio() >= 0.7:
        raise ValueError("Návrh příliš těsně kopíruje text zdroje.")
    if not current.strip():
        return draft.strip()
    if owned_heading and current == owned_heading:
        return f"{owned_heading}\n\n{draft.strip()}"
    raise ValueError("Položka Plexu už obsahuje původní popis nebo neověřený řádek.")


def draft_missing_synopsis(current, source, write_czech, *, owned_heading=None):
    """Use a caller-supplied local editorial callback and validate its proposed brief draft."""
    if current.strip() and (not owned_heading or current != owned_heading):
        raise ValueError("Položka Plexu už obsahuje původní popis nebo neověřený řádek.")
    public_reference = {key: source[key] for key in ("title", "season", "episode", "source_text")}
    draft = write_czech(public_reference)
    if not isinstance(draft, str):
        raise ValueError("Editor nedodal text českého popisu.")
    return plan_missing_synopsis(current, draft, source, owned_heading=owned_heading)
