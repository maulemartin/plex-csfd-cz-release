"""Match shows offline and verify show/episode scores from official ČSFD profiles."""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urljoin, urlsplit

from csfd_parse import (
    _CSFD_HOSTS, _Document, _community_rating, _date_year, _imdb_ids,
    _json_object, _person_names, _unique,
)
from csfd_plot_local import profile_plot
from review_csfd import normalized


CSFD = 'https://www.csfd.cz'
PUBLIC_TV_CATALOG = Path(__file__).with_name('public-tv-wikidata.csv')
SHOW_TYPES = {'seriál', 'pořad', 'minisérie', 'seriálový pořad'}
EPISODE_TYPE = 'epizoda'
PROFILE = re.compile(r'/film/([1-9][0-9]*)(?:-[^/]+)?(?:/([1-9][0-9]*)(?:-[^/]+)?)?/(prehled|epizody)/?')
CODE = re.compile(r'\(\s*(?:S(\d{1,4}))?E(\d{1,5})\s*\)\s*$', re.IGNORECASE)
GENERIC_TITLE = re.compile(r'(?:epizoda|dil|cast|episode|chapter|part)(?: \d+)?|\d+ (?:dil|cast)|s\d+e\d+', re.IGNORECASE)
NUMBER = re.compile(r'[1-9][0-9]*')
IMDB = re.compile(r'tt[0-9]{7,}')
PERCENT = re.compile(r'([0-9]{1,3}(?:[.,][0-9])?)\s*%')
PROVIDERS = {'imdb': 'imdb', 'tmdb': 'tmdbTv', 'tvdb': 'tvdb'}


@dataclass(frozen=True)
class TvIndex:
    by_provider: dict[str, dict[str, set[str]]]
    linked: dict[str, dict[str, set[str]]]


def load_tv_index(csv_path=PUBLIC_TV_CATALOG, imdb_fallback=None):
    """Use public series columns only. Optional legacy catalog is IMDb-only fallback."""
    by_provider = {provider: defaultdict(set) for provider in PROVIDERS}
    linked = defaultdict(lambda: {provider: set() for provider in PROVIDERS})
    with Path(csv_path).open(encoding='utf-8-sig', newline='') as source:
        rows = csv.DictReader(source)
        if not {'csfd', *PROVIDERS.values()} <= set(rows.fieldnames or []):
            raise ValueError('Veřejný seriálový katalog má nečekané sloupce.')
        for row in rows:
            csfd = str(row.get('csfd') or '').strip()
            if not NUMBER.fullmatch(csfd):
                continue
            for provider, column in PROVIDERS.items():
                value = str(row.get(column) or '').strip()
                if (IMDB if provider == 'imdb' else NUMBER).fullmatch(value):
                    by_provider[provider][value].add(csfd)
                    linked[csfd][provider].add(value)
    if imdb_fallback is not None:
        with Path(imdb_fallback).open(encoding='utf-8-sig', newline='') as source:
            rows = csv.DictReader(source)
            if not {'csfd', 'imdb'} <= set(rows.fieldnames or []):
                raise ValueError('Veřejný doplňkový katalog neobsahuje IMDb a ČSFD.')
            for row in rows:
                csfd, imdb = (str(row.get(col) or '').strip() for col in ('csfd', 'imdb'))
                if NUMBER.fullmatch(csfd) and IMDB.fullmatch(imdb):
                    by_provider['imdb'][imdb].add(csfd)
                    linked[csfd]['imdb'].add(imdb)
    if not any(by_provider.values()):
        raise ValueError('Veřejný seriálový katalog je prázdný.')
    return TvIndex(by_provider, dict(linked))


def plex_ids(row):
    values = {provider: set() for provider in PROVIDERS}
    for guid in row.get('guid') or row.get('guids') or ():
        if isinstance(guid, dict):
            guid = guid.get('id')
        if not isinstance(guid, str):
            continue
        provider, _, identifier = guid.partition('://')
        if provider in values and (IMDB if provider == 'imdb' else NUMBER).fullmatch(identifier):
            values[provider].add(identifier)
    return values


def match_tv_show(row, index):
    if row.get('type', 'show') != 'show':
        raise ValueError('Propojení přes seriálové ID vyžaduje položku Plex typu show.')
    ids = plex_ids(row)
    if any(len(identifiers) > 1 for identifiers in ids.values()):
        raise ValueError('Plex uvádí více identifikátorů od stejného poskytovatele.')
    candidates = set()
    for provider, values in ids.items():
        for identifier in values:
            matches = index.by_provider[provider].get(identifier, set())
            if len(matches) > 1:
                raise ValueError('Poskytovatel vede k více profilům ČSFD.')
            candidates.update(matches)
    if len(candidates) != 1:
        raise ValueError('Není k dispozici jednoznačné veřejné propojení na seriál ČSFD.')
    csfd, = candidates
    linked = index.linked[csfd]
    if any(len(values) > 1 for values in linked.values()):
        raise ValueError('Veřejný profil ČSFD má rozporná propojení.')
    if any(values and linked[provider] and values != linked[provider] for provider, values in ids.items()):
        raise ValueError('Identifikátory seriálu v Plexu odporují katalogu.')
    return {'csfd': csfd, **{provider: next(iter(linked[provider] or ids[provider]), None) for provider in ids}}


def profile_path(url):
    target = urlsplit(url)
    if target.scheme != 'https' or target.netloc.lower() not in _CSFD_HOSTS or target.fragment:
        raise ValueError('Profil není na ověřené adrese ČSFD.')
    match = PROFILE.fullmatch(target.path)
    if match is None:
        raise ValueError('Nečekaná adresa seriálu či epizody ČSFD.')
    return match.groups()


def canonical_profile(html, show_id, child_id=None, page='prehled'):
    root = _Document(html).root
    canonical = [node.attrs.get('href', '') for node in root.descendants('link')
                 if 'canonical' in node.attrs.get('rel', '').split()]
    expected = (str(show_id), str(child_id) if child_id is not None else None, page)
    if len(canonical) != 1 or profile_path(canonical[0]) != expected:
        raise ValueError('Kanonický odkaz ČSFD neodpovídá očekávanému seriálu nebo epizodě.')
    profiles = list(root.descendants(css_class='main-movie'))
    if len(profiles) != 1:
        raise ValueError('Stránka neobsahuje přesně jeden hlavní profil ČSFD.')
    profile = profiles[0]
    recent = _json_object(profile.attrs.get('data-recent-profile', ''), 'veřejný profil ČSFD')
    if recent.get('type') != 'film' or str(recent.get('id')) != (expected[1] or expected[0]):
        raise ValueError('ČSFD vrátila profil jiné položky.')
    return root, profile, recent, canonical[0]


def visible_aliases(header):
    return [item.text(skip=('more-name-link', 'less-name-link'))
            for names in header.descendants(css_class='film-names') for item in names.descendants('li')]


def parse_profile(html, show_id, child_id=None, *, include_synopsis=False):
    root, profile, recent, url = canonical_profile(html, show_id, child_id)
    kind = str(recent.get('type_translation', '')).casefold()
    if kind not in (SHOW_TYPES if child_id is None else {EPISODE_TYPE}):
        raise ValueError(f'ČSFD označuje výsledek odlišným typem {kind!r}.')
    metadata = []
    for node in profile.descendants('script'):
        if node.attrs.get('type') == 'application/ld+json':
            obj = _json_object(node.raw_text(), 'strukturovaný profil ČSFD')
            if obj.get('@type') in {'TVSeries', 'TVEpisode'}:
                metadata.append(obj)
    if len(metadata) != 1:
        raise ValueError('Chybí jednoznačná strukturovaná metadata pořadu ČSFD.')
    movie = metadata[0]
    if child_id is None and movie['@type'] != 'TVSeries':
        raise ValueError('Strukturovaná data nepředstavují hlavní seriál.')
    years = {_date_year(recent.get('year')), _date_year(movie.get('dateCreated'))} - {None}
    if len(years) != 1:
        raise ValueError('Není možné potvrdit jeden rok uvedení položky ČSFD.')
    headers = list(profile.descendants(css_class='film-header'))
    headings = list(headers[0].descendants('h1')) if len(headers) == 1 else []
    if len(headings) != 1 or not headings[0].text():
        raise ValueError('Chybí jednoznačný hlavní nadpis položky ČSFD.')
    title = headings[0].text()
    season = episode = None
    if child_id is not None:
        label = CODE.search(title)
        if label is None:
            raise ValueError('Hlavní nadpis epizody neobsahuje číslo dílu.')
        season, episode = (int(value) if value is not None else None for value in label.groups())
        title = title[:label.start()].strip()
    schema_title, data_title = str(movie.get('name') or ''), str(recent.get('value') or '')
    canonical_name = normalized(title)
    if not canonical_name or normalized(schema_title) != normalized(data_title):
        raise ValueError('Hlavní názvy v datech ČSFD se neshodují.')
    if child_id is None and canonical_name != normalized(data_title):
        raise ValueError('Název v nadpisu seriálu se neshoduje s daty.')
    if child_id is not None and not normalized(data_title).endswith(canonical_name):
        raise ValueError('Název v nadpisu dílu se neshoduje s daty.')
    score, votes = _community_rating(profile, movie, allow_unrated=include_synopsis)
    date = str(movie.get('dateCreated') or '')
    premiere_dates = [date] if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date) else []
    detail = {'csfd': str(child_id if child_id is not None else show_id), 'parent_csfd': str(show_id),
            'type': 'episode' if child_id is not None else 'show', 'year': years.pop(),
            'titles': _unique([title, *visible_aliases(headers[0])]), 'url': url, 'score': score,
            'votes': votes, 'season': season, 'episode': episode, 'premieres': premiere_dates,
            'imdb_ids': _imdb_ids(profile, movie),
            'directors': _person_names(profile, 'Režie:', movie, 'director'),
            'cast': _person_names(profile, 'Hrají:', movie, 'actor')}
    if include_synopsis:
        plot = profile_plot(profile)
        detail['synopsis'] = plot['text'] if plot else None
    return detail


def title_names(row):
    return {normalized(value) for value in (row.get('title'), row.get('original'), row.get('originalTitle')) if value}


def verify_show(row, mapping, detail, credits=None):
    if detail['type'] != 'show' or detail['csfd'] != str(mapping['csfd']):
        raise ValueError('ČSFD neidentifikuje namapovaný pořad.')
    if mapping.get('imdb') and detail['imdb_ids'] and {mapping['imdb']} != set(detail['imdb_ids']):
        raise ValueError('Přímý odkaz IMDb na ČSFD odporuje mapování.')
    if not title_names(row) & {normalized(value) for value in detail['titles']}:
        raise ValueError('Názvy pořadu na Plexu a ČSFD se neshodují.')
    try:
        gap = abs(int(row['year']) - detail['year'])
    except (TypeError, ValueError, KeyError) as error:
        raise ValueError('Plex neposkytuje platný rok seriálu.') from error
    if gap:
        directors = {normalized(x) for x in (credits or {}).get('directors', ())} & {normalized(x) for x in detail['directors']}
        cast = {normalized(x) for x in (credits or {}).get('cast', ())} & {normalized(x) for x in detail['cast']}
        if gap != 1 or not (directors and cast or len(cast) >= 2):
            raise ValueError('Rok seriálu na ČSFD se liší bez odpovídajícího ověření tvůrců.')
    return {**row, **{key: detail[key] for key in ('csfd', 'score', 'votes', 'url')},
            'csfd_title': detail['titles'][0], 'csfd_year': detail['year'], 'outcome': 'ověřeno'}


def episode_number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise ValueError('Plex neposkytuje platné číslo řady nebo dílu.')


def parse_episode_index(html, show_id):
    root, _, recent, url = canonical_profile(html, show_id, page='epizody')
    if str(recent.get('type_translation', '')).casefold() not in SHOW_TYPES:
        raise ValueError('Seznam dílů nepatří potvrzenému seriálu.')
    tabs = list(root.descendants(css_class='movie-profile--tab-episodes'))
    if len(tabs) != 1:
        raise ValueError('Chybí jednoznačná stránka se seznamem epizod.')
    tab = tabs[0]
    has_season_selector = any(node.attrs.get('name') == 'filterSeason' for node in tab.descendants('select'))
    found = defaultdict(list)
    for table in tab.descendants('table', css_class='updated-box-table'):
        for tr in table.descendants('tr'):
            anchors = list(tr.descendants('a', css_class='film-title-name'))
            if len(anchors) != 1:
                continue
            labels = [node.text() for group in tr.descendants(css_class='film-title-info')
                      for node in group.descendants(css_class='info')]
            matches = [CODE.fullmatch(label) for label in labels]
            matches = [match for match in matches if match is not None]
            if len(matches) != 1:
                continue
            explicit_season, episode = matches[0].groups()
            if explicit_season is None and has_season_selector:
                continue
            season = int(explicit_season) if explicit_season is not None else 1
            episode = int(episode)
            href = urljoin(url, anchors[0].attrs.get('href', ''))
            parent, child, tab_type = profile_path(href)
            if parent != str(show_id) or not child or tab_type != 'prehled' or urlsplit(href).query:
                raise ValueError('Tabulka dílů odkazuje na nesprávný nebo neurčitý typ profilu.')
            ratings = [PERCENT.fullmatch(node.text()) for node in tr.descendants('td', css_class='td-rating')]
            ratings = [match for match in ratings if match is not None]
            score_text = ratings[0][1].replace(',', '.') if len(ratings) == 1 else None
            if score_text is not None and not 0 <= Decimal(score_text) <= 100:
                raise ValueError('ČSFD v tabulce uvádí neplatné skóre dílu.')
            found[(season, episode)].append({'csfd': child, 'parent_csfd': parent, 'url': href,
                'title': anchors[0].text(), 'season': season, 'episode': episode,
                'explicit_season': explicit_season is not None, 'score_text': score_text})
    if not found:
        raise ValueError('Ze seznamu ČSFD se nepodařilo načíst číslované epizody.')
    repeated = defaultdict(set)
    for pair, items in found.items():
        for item in items:
            repeated[item['csfd']].add(pair)
    # Ambiguous numbering is deliberately excluded instead of returning a guessed item.
    return {pair: rows[0] for pair, rows in found.items()
            if len(rows) == 1 and len(repeated[rows[0]['csfd']]) == 1}


def verify_episode(row, entry, detail=None):
    season = episode_number(row.get('season', row.get('parentIndex')))
    episode = episode_number(row.get('episode', row.get('index')))
    if (season, episode) != (entry['season'], entry['episode']) or season < 1 or episode < 1:
        raise ValueError('Nejednoznačné číslo řady nebo epizody.')
    names = {name for name in title_names(row) if not GENERIC_TITLE.fullmatch(name)}
    expected = {normalized(entry['title'])}
    if detail is not None:
        if (detail['type'] != 'episode' or detail['csfd'] != entry['csfd']
                or detail['parent_csfd'] != entry['parent_csfd'] or detail['episode'] != episode
                or detail['season'] != (season if entry['explicit_season'] else None)):
            raise ValueError('Samostatný profil ČSFD nesouhlasí s číslem a pořadem epizody.')
        expected.update(normalized(value) for value in detail['titles'])
        known_year = _date_year(row.get('originallyAvailableAt')) or _date_year(row.get('airDate')) or _date_year(row.get('year'))
        if known_year is not None and known_year != detail['year']:
            raise ValueError('ČSFD a Plex uvádějí u dílu odlišný rok premiéry.')
        imdb = plex_ids(row)['imdb']
        if imdb and detail['imdb_ids'] and imdb != set(detail['imdb_ids']):
            raise ValueError('Přímý odkaz IMDb na ČSFD odporuje ID epizody v Plexu.')
    if not names & expected:
        direct_date = (row.get('originallyAvailableAt') or row.get('airDate'))
        if detail is None or direct_date not in detail['premieres']:
            raise ValueError('Název dílu se neshoduje a chybí nezávislé datum premiéry.')
    score_text = entry['score_text']
    if score_text is None and detail is None:
        raise ValueError('ČSFD v seznamu nezobrazuje hodnocení dílu.')
    if detail is None:
        # Do not silently round a decimal value from a different official view.
        score = None
    else:
        score = detail['score']
        if score_text is not None and abs(Decimal(score_text) - score) > Decimal('0.55'):
            raise ValueError('Skóre ze seznamu a z profilu dílu si odporují.')
    if score_text is None:
        score_text = str(score)
    return {**row, 'csfd': entry['csfd'], 'parent_csfd': entry['parent_csfd'],
            'score': score, 'score_text': score_text.replace('.', ','), 'url': entry['url'],
            'outcome': 'ověřeno', 'source': 'ČSFD – profil epizody' if detail else 'ČSFD – seznam epizod'}


class PublicFetcher:
    """One serial rate limiter for generic official public URLs. Never sends private IDs."""

    def __init__(self, interval=1.7):
        self.interval = interval
        self.next_request = 0.0

    def __call__(self, public_url):
        expected = profile_path(public_url)
        if urlsplit(public_url).query:
            raise ValueError('Na ČSFD se očekává čistý veřejný odkaz bez parametrů.')
        if self.next_request > time.monotonic():
            time.sleep(self.next_request - time.monotonic())
        try:
            request = subprocess.run(
                ['curl', '-q', '-sSL', '--max-time', '12', '--connect-timeout', '5', '--max-redirs', '4',
                 '--max-filesize', '4000000', '--proto', '=https', '--proto-redir', '=https',
                 '-w', '\n%{http_code} %{url_effective}', public_url], capture_output=True, timeout=15,
            )
        finally:
            self.next_request = time.monotonic() + self.interval
        html, separator, metadata = request.stdout.rpartition(b'\n')
        status, _, effective = metadata.decode('utf-8', 'replace').partition(' ')
        markers = (b'making sure you', b'<title>oh noes!', b'<title>access denied',
                   b'<title>just a moment', b'anubis_challenge', b'cf-chl-')
        if status in {'401', '403', '429', '503'} or any(marker in html[:16000].lower() for marker in markers):
            raise PermissionError(f'ČSFD omezila automatické načítání (HTTP {status or "?"}).')
        if request.returncode or not separator or status != '200' or profile_path(effective) != expected:
            raise ValueError(f'ČSFD HTTP {status or "?"} nebo neočekávaný cíl přesměrování.')
        return html


def show_url(csfd):
    return f'{CSFD}/film/{csfd}/prehled/'


def episode_index_url(verified_show):
    url = verified_show['url']
    parent, child, page = profile_path(url)
    if parent != str(verified_show['csfd']) or child is not None or page != 'prehled':
        raise ValueError('Epizody lze načíst jen z potvrzeného hlavního profilu seriálu.')
    parsed = urlsplit(url)
    return f'{parsed.scheme}://{parsed.netloc}{parsed.path.rsplit("/prehled", 1)[0]}/epizody/'
