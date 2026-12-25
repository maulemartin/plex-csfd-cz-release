"""Read and validate a saved ČSFD film profile or film search results page."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser
from urllib.parse import urlsplit


_CSFD_HOSTS = {"csfd.cz", "www.csfd.cz", "csfd.sk", "www.csfd.sk"}
_FILM_PATH = re.compile(r"/film/([1-9][0-9]*)(?:-[^/]+)?(?:/prehled)?/?")
_IMDB_PATH = re.compile(r"/title/(tt[0-9]{7,})/?")
_YEAR = re.compile(r"(?:18|19|20|21)[0-9]{2}")
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())


@dataclass
class _Element:
    tag: str
    attrs: dict[str, str]
    parts: list[str | _Element] = field(default_factory=list)

    def has_class(self, name):
        return name in self.attrs.get("class", "").split()

    def descendants(self, tag=None, css_class=None):
        for part in self.parts:
            if isinstance(part, _Element):
                if (tag is None or part.tag == tag) and (css_class is None or part.has_class(css_class)):
                    yield part
                yield from part.descendants(tag, css_class)

    def raw_text(self, skip=()):
        return "".join(
            part if isinstance(part, str) else part.raw_text(skip)
            for part in self.parts
            if isinstance(part, str) or not any(part.has_class(name) for name in skip)
        )

    def text(self, skip=()):
        return _clean(self.raw_text(skip))


class _Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = _Element("", {})
        self._open = [self.root]
        self.feed(html.decode("utf-8-sig") if isinstance(html, bytes) else html)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Element(tag, {key: value or "" for key, value in attrs})
        self._open[-1].parts.append(node)
        if tag not in _VOID:
            self._open.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self._open) - 1, 0, -1):
            if self._open[index].tag == tag:
                del self._open[index:]
                break

    def handle_data(self, data):
        self._open[-1].parts.append(data)


def _clean(text):
    return " ".join(text.split()) if isinstance(text, str) else ""


def _unique(values):
    return list(dict.fromkeys(value for value in values if value))


def _url_id(value, hosts, path_pattern, relative=False):
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.netloc or url.scheme or not relative:
        if url.scheme not in {"http", "https", ""} or url.netloc.lower() not in hosts:
            return None
    match = path_pattern.fullmatch(url.path)
    return match.group(1) if match else None


def _json_object(raw, description):
    try:
        info = json.loads(raw, parse_float=Decimal)
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid {description}") from error
    if not isinstance(info, dict):
        raise ValueError(f"Invalid {description}")
    return info


def _date_year(value):
    match = re.fullmatch(r"((?:18|19|20|21)[0-9]{2})(?:-[0-9]{2}(?:-[0-9]{2})?)?", str(value))
    return int(match.group(1)) if match else None


def _count(value):
    if not isinstance(value, (str, int)):
        return None
    value = _clean(str(value).strip().strip("()")).replace(" ", "")
    return int(value) if re.fullmatch(r"[1-9][0-9]*", value) else None


def _community_rating(profile, movie, *, allow_unrated=False):
    scores = set()
    for node in profile.descendants(css_class="film-rating-average"):
        match = re.fullmatch(r"([0-9]{1,3})\s*%", node.text())
        if not match or int(match.group(1)) > 100:
            raise ValueError("Invalid displayed ČSFD percentage")
        scores.add(int(match.group(1)))
    if allow_unrated and not scores and movie.get("aggregateRating") is None:
        return None, None
    if len(scores) != 1:
        raise ValueError("Missing or inconsistent displayed ČSFD percentage")
    score = scores.pop()

    votes = set()
    for ratings in profile.descendants(css_class="ratings-list"):
        for heading in ratings.descendants("h2"):
            votes.update(_count(node.text()) for node in heading.descendants(css_class="counter"))
    for mobile in profile.descendants(css_class="mobile-film-count"):
        for link in mobile.descendants("a"):
            if link.text().casefold().startswith("hodnocení "):
                votes.update(_count(node.text()) for node in link.descendants("strong"))

    aggregate = movie.get("aggregateRating")
    if aggregate is not None:
        if not isinstance(aggregate, dict):
            raise ValueError("Invalid ČSFD aggregate rating")
        try:
            value = Decimal(str(aggregate["ratingValue"]))
            minimum = Decimal(str(aggregate.get("worstRating", 0)))
            maximum = Decimal(str(aggregate.get("bestRating", 100)))
            matches = (
                minimum == 0 and maximum == 100
                and 0 <= value <= 100
                and value.to_integral_value(rounding=ROUND_HALF_UP) == score
            )
        except (KeyError, InvalidOperation) as error:
            raise ValueError("Invalid ČSFD aggregate rating") from error
        if not matches:
            raise ValueError("Displayed ČSFD percentage disagrees with structured rating")
        if "ratingCount" in aggregate:
            count = _count(aggregate["ratingCount"])
            if count is None:
                raise ValueError("Invalid ČSFD aggregate vote count")
            votes.add(count)

    votes.discard(None)
    if len(votes) != 1:
        raise ValueError("Missing or inconsistent ČSFD vote count")
    return score, votes.pop()


def _movie_metadata(profile):
    movies = []
    for script in profile.descendants("script"):
        if script.attrs.get("type") == "application/ld+json":
            item = _json_object(script.raw_text(), "film structured data")
            if item.get("@type") == "Movie":
                movies.append(item)
    if len(movies) != 1:
        raise ValueError("Missing or ambiguous ČSFD Movie structured data")
    return movies[0]


def _person_names(section, heading, movie, schema_key):
    visible = []
    for label in section.descendants("h4"):
        if label.text() == heading:
            for row in section.descendants("div"):
                if any(part is label for part in row.parts):
                    visible.extend(link.text() for link in row.descendants("a"))
    people = movie.get(schema_key, [])
    if isinstance(people, dict):
        people = [people]
    structured = [_clean(person.get("name")) for person in people if isinstance(person, dict)] if isinstance(people, list) else []
    return _unique(visible or structured)


def _imdb_ids(profile, movie):
    links = movie.get("sameAs", [])
    if isinstance(links, str):
        links = [links]
    urls = [value for value in links if isinstance(value, str)] if isinstance(links, list) else []
    for section in profile.descendants(css_class="film-info"):
        for link in section.descendants("a"):
            labels = [link.text(), link.attrs.get("title", ""), link.attrs.get("aria-label", "")]
            labels.extend(image.attrs.get("alt", "") for image in link.descendants("img"))
            if any(_clean(label).casefold() in {"imdb", "imdb.com"} for label in labels):
                urls.append(link.attrs.get("href", ""))
    return sorted(set(_unique(_url_id(url, {"imdb.com", "www.imdb.com"}, _IMDB_PATH) for url in urls)))


def parse_detail(html: str | bytes, expected_id: int | str, *, include_synopsis=False) -> dict:
    """Return verified profile data. The first entry in ``titles`` is the local heading."""
    identifier = str(expected_id)
    if not re.fullmatch(r"[1-9][0-9]*", identifier):
        raise ValueError("Invalid expected ČSFD ID")
    root = _Document(html).root
    canonicals = [link for link in root.descendants("link") if "canonical" in link.attrs.get("rel", "").split()]
    if len(canonicals) != 1 or _url_id(canonicals[0].attrs.get("href", ""), _CSFD_HOSTS, _FILM_PATH) != identifier:
        raise ValueError("ČSFD film canonical URL missing or different from expected ID")
    profiles = list(root.descendants(css_class="main-movie"))
    if len(profiles) != 1:
        raise ValueError("Missing or ambiguous ČSFD film profile")
    profile, = profiles
    recent = _json_object(profile.attrs.get("data-recent-profile", ""), "film profile data")
    if recent.get("type") != "film" or str(recent.get("id")) != identifier:
        raise ValueError("ČSFD film profile identifies a different item")

    header = next(profile.descendants(css_class="film-header"), None)
    heading = next(header.descendants("h1"), None) if header else None
    title = heading.text() if heading else ""
    movie = _movie_metadata(profile)
    if not title or any(_clean(value).casefold() != title.casefold() for value in (recent.get("value"), movie.get("name"))):
        raise ValueError("Missing or inconsistent ČSFD film title")
    years = {_date_year(recent.get("year")), _date_year(movie.get("dateCreated"))}
    origin = next(profile.descendants(css_class="origin"), None)
    if origin:
        years.update(int(value) for value in re.findall(rf"\b{_YEAR.pattern}\b", origin.text()))
    years.discard(None)
    if len(years) != 1:
        raise ValueError("Missing or inconsistent ČSFD film year")

    aliases = [item.text(skip=("more-name-link", "less-name-link")) for names in header.descendants(css_class="film-names") for item in names.descendants("li")]
    score, votes = _community_rating(profile, movie, allow_unrated=include_synopsis)
    detail = {
        "id": int(identifier),
        "titles": _unique([title, *aliases]),
        "year": years.pop(),
        "score": score,
        "votes": votes,
        "directors": _person_names(profile, "Režie:", movie, "director"),
        "cast": _person_names(profile, "Hrají:", movie, "actor"),
        "imdb_ids": _imdb_ids(profile, movie),
        "type": "Movie",
    }
    if include_synopsis:
        from csfd_plot_local import profile_plot
        plot = profile_plot(profile)
        detail["synopsis"] = plot["text"] if plot else None
    return detail


def parse_search(html: str | bytes) -> list[dict]:
    """Return unique film candidates in page order, excluding the series results."""
    root = _Document(html).root
    results = next((node for node in root.descendants() if node.attrs.get("id") == "search-results"), None)
    if results is None:
        raise ValueError("Missing ČSFD search results page")
    films = next((node for node in results.descendants("section") if node.attrs.get("data-search-results") == "films"), None)
    if films is None:
        raise ValueError("Missing ČSFD film search section")
    candidates = {}
    for article in films.descendants("article"):
        link = next(article.descendants("a", "film-title-name"), None)
        if not link:
            continue
        identifier = _url_id(link.attrs.get("href", ""), _CSFD_HOSTS, _FILM_PATH, relative=True)
        title = link.text()
        if not identifier or not title or identifier in candidates:
            continue
        info = next(article.descendants(css_class="film-title-info"), None)
        year = re.search(rf"\b{_YEAR.pattern}\b", info.text()) if info else None
        aliases = [node.text().removeprefix("(").removesuffix(")").strip() for node in article.descendants(css_class="search-name")]
        candidates[identifier] = {
            "id": int(identifier),
            "title": title,
            "year": int(year.group()) if year else None,
            "titles": _unique([title, *aliases]),
        }
    return list(candidates.values())
