"""Read a local Plex XML snapshot and verify TV ratings in two bounded public passes."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
from subprocess import TimeoutExpired
import xml.etree.ElementTree as ET

from csfd_episode_plot import read_episode_plot
from csfd_tv import (
    PublicFetcher, episode_index_url, episode_number, load_tv_index, match_tv_show,
    parse_episode_index, parse_profile, plex_ids, show_url, title_names, verify_episode, verify_show,
)
from review_csfd import normalized


def read_inventory(path):
    groups = defaultdict(list)
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            record = json.loads(line)
            if record.get('entry') != 'item' or record.get('kind') not in ('show', 'episode'):
                continue
            item = ET.fromstring(record['xml'])
            if item.get('ratingKey') != str(record['key']) or item.get('type') != record['kind']:
                raise ValueError(f'Položka Plexu {record["key"]} neodpovídá snímku.')
            fields = ('title', 'originalTitle', 'year', 'originallyAvailableAt', 'parentRatingKey',
                      'grandparentRatingKey', 'index', 'parentIndex', 'type')
            row = {**{field: item.get(field) for field in fields}, 'key': str(record['key']),
                   'section': record['section'], 'guid': [node.get('id') for node in item.findall('./Guid')]}
            if record['kind'] == 'show':
                row['credits'] = {field: [node.get('tag') for node in item.findall('./' + tag) if node.get('tag')]
                                  for field, tag in (('directors', 'Director'), ('cast', 'Role'))}
            groups[record['kind']].append(row)
    shows = {row['key']: row for row in groups['show']}
    episodes = defaultdict(list)
    for episode in groups['episode']:
        key = episode.get('grandparentRatingKey')
        if key not in shows or episode['section'] != shows[key]['section']:
            raise ValueError(f'Epizoda {episode["key"]} nemá potvrzenou rodičovskou položku Plexu.')
        if normalized(episode.get('originalTitle')) in title_names(shows[key]):
            episode['originalTitle'] = None
        episodes[key].append(episode)
    return shows, episodes


def stripped(row):
    return {key: value for key, value in row.items() if key != 'credits'}


def rejected(row, reason):
    return {**stripped(row), 'outcome': 'přeskočeno', 'reason': str(reason)}


def verified_chart_show(show, chart, fetch, *, include_synopsis=False):
    csfd = str(chart['csfd'])
    detail = parse_profile(fetch(show_url(csfd)), csfd, include_synopsis=include_synopsis)
    credits = show['credits']
    directors = {normalized(x) for x in credits['directors']} & {normalized(x) for x in detail['directors']}
    cast = {normalized(x) for x in credits['cast']} & {normalized(x) for x in detail['cast']}
    if int(show['year']) != detail['year'] or not (len(cast) >= 2 or directors and cast):
        raise ValueError('Profil ČSFD nepotvrdil rok a tvůrce seriálu z ročníkového žebříčku.')
    imdb = plex_ids(show)['imdb']
    if len(imdb) > 1:
        raise ValueError('Plex uvádí nejednoznačné IMDb seriálu.')
    mapping = {'csfd': csfd, 'imdb': next(iter(imdb), None)}
    verified = verify_show(stripped(show), mapping, detail, credits)
    if include_synopsis:
        verified['synopsis'] = detail['synopsis']
    return verified


def collect(shows, episodes, index, *, fetch, detail_budget, charts=None, charts_only=False,
            synopses=None, synopsis_budget=0):
    # The optional mapping contains candidate Plex keys and receives only verified descriptions.
    synopsis_rows = []
    retries = []
    charts = charts or {}
    for key, show in shows.items():
        if charts_only and key not in charts:
            continue
        show_synopsis = synopses is not None and key in synopses
        episode_synopsis = synopses is not None and any(row['key'] in synopses for row in episodes[key])
        needs_synopsis = show_synopsis or episode_synopsis
        try:
            try:
                mapping = match_tv_show(show, index)
            except ValueError:
                if key not in charts:
                    raise
                verified_show = verified_chart_show(show, charts[key], fetch, include_synopsis=needs_synopsis)
                show_plot = verified_show.pop('synopsis', None)
            else:
                if charts_only:
                    raise ValueError('Kandidát ze žebříčku má už existující veřejné propojení.')
                show_html = fetch(show_url(mapping['csfd']))
                show_detail = parse_profile(show_html, mapping['csfd'], include_synopsis=needs_synopsis)
                verified_show = verify_show(stripped(show), mapping, show_detail, show['credits'])
                show_plot = show_detail.get('synopsis')
        except (ValueError, TimeoutExpired) as error:
            yield rejected(show, error)
            for episode in episodes[key]:
                yield rejected(episode, 'Neověřila se identita rodičovského seriálu na ČSFD.')
            continue
        if show_synopsis and show_plot:
            synopses[key] = show_plot
        yield verified_show
        if not episodes[key]:
            continue
        try:
            listing = parse_episode_index(fetch(episode_index_url(verified_show)), verified_show['csfd'])
        except (ValueError, TimeoutExpired) as error:
            for episode in episodes[key]:
                yield rejected(episode, error)
            continue
        for episode in episodes[key]:
            try:
                pair = (episode_number(episode.get('parentIndex')), episode_number(episode.get('index')))
            except ValueError as error:
                yield rejected(episode, error)
                continue
            entry = listing.get(pair)
            if entry is None or min(pair) < 1:
                yield rejected(episode, 'ČSFD nemá jednoznačný díl pro danou řadu a číslo.')
                continue
            if episode_synopsis and episode['key'] in synopses:
                synopsis_rows.append((episode, entry, verified_show))
            try:
                yield verify_episode(episode, entry)
            except ValueError as error:
                retries.append((episode, entry, error))
    # Give episode synopses a separate small budget. Reuse these public responses for score retries.
    fetched = {}
    for episode, entry, show in synopsis_rows[:synopsis_budget]:
        try:
            html = fetch(entry['url'])
            fetched[entry['url']] = html
            plot = read_episode_plot(html, episode, entry, show)
        except (ValueError, TimeoutExpired):
            continue
        if plot:
            synopses[episode['key']] = plot['source_text']
    for position, (episode, entry, baseline) in enumerate(retries):
        if position >= detail_budget:
            yield rejected(episode, baseline)
            continue
        try:
            html = fetched.get(entry['url'])
            if html is None:
                html = fetch(entry['url'])
            detail = parse_profile(html, entry['parent_csfd'], entry['csfd'])
            yield verify_episode(episode, entry, detail)
        except (ValueError, TimeoutExpired) as error:
            yield rejected(episode, error)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inventory', type=Path)
    parser.add_argument('--catalog', required=True, type=Path)
    parser.add_argument('--imdb-fallback', type=Path)
    parser.add_argument('--chart-candidates', type=Path, help='local JSONL from generic public TV rankings')
    parser.add_argument('--charts-only', action='store_true', help='verify only otherwise unmapped chart candidates')
    parser.add_argument('--detail-budget', type=int, default=30, help='maximum detail lookups after episode tables')
    parser.add_argument('--match-only', action='store_true', help='offline diagnostic; never fetches a profile')
    args = parser.parse_args()
    if args.detail_budget < 0:
        parser.error('detail-budget must be at least zero')
    shows, episodes = read_inventory(args.inventory)
    index = load_tv_index(args.catalog, args.imdb_fallback)
    counts = Counter()
    charts = {}
    if args.chart_candidates:
        for entry in map(json.loads, args.chart_candidates.read_text(encoding='utf-8').splitlines()):
            key = str(entry['key'])
            if key in charts or key not in shows or entry['outcome'] != 'k ověření':
                raise ValueError('Soubor kandidátů ze žebříčku neodpovídá snímku Plexu.')
            charts[key] = entry
    if args.charts_only and not args.chart_candidates:
        parser.error('--charts-only requires --chart-candidates')
    if args.match_only:
        for key, show in shows.items():
            try:
                value = match_tv_show(show, index)
            except ValueError as error:
                result = rejected(show, error)
            else:
                result = {**stripped(show), **value, 'outcome': 'k ověření'}
            result['episodes_in_plex'] = len(episodes[key])
            counts[(result['type'], result['outcome'])] += 1
            print(json.dumps(result, ensure_ascii=False), flush=True)
    else:
        try:
            for result in collect(shows, episodes, index, fetch=PublicFetcher(), detail_budget=args.detail_budget,
                                  charts=charts, charts_only=args.charts_only):
                print(json.dumps(result, ensure_ascii=False), flush=True)
                counts[(result['type'], result['outcome'])] += 1
        except PermissionError as error:
            print(f'{error} Další dotazy zastaveny.', file=sys.stderr, flush=True)
            return 3
    print(dict(counts), file=sys.stderr, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
