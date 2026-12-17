"""Find missed TV candidates by locally joining generic public ČSFD charts."""

import argparse
from collections import defaultdict
from pathlib import Path
import json
from urllib.parse import urljoin

from csfd_parse import _Document, _date_year
from csfd_tv import CSFD, profile_path, title_names
from collect_csfd_tv import read_inventory
from review_csfd import normalized


def chart_credits(article, role):
    found = set()
    for node in article.descendants('p', css_class='film-creators'):
        if node.text().startswith(role + ':'):
            found.update(normalized(link.text()) for link in node.descendants('a'))
    return found


def chart_providers(paths):
    known = defaultdict(dict)
    for file in paths:
        html = _Document(Path(file).read_bytes()).root
        for article in html.descendants('article'):
            anchors = list(article.descendants('a', css_class='film-title-name'))
            info = [tag.text().strip('() ') for span in article.descendants(css_class='film-title-info')
                    for tag in span.descendants(css_class='info')]
            years = [value for value in map(_date_year, info) if value is not None]
            if len(anchors) != 1 or len(years) != 1:
                continue
            url = urljoin(CSFD, anchors[0].attrs.get('href', ''))
            try:
                csfd, child, tab = profile_path(url)
            except ValueError:
                continue
            title = anchors[0].text()
            if not title or child or tab != 'prehled' or article.attrs.get('id') != f'highlight-{csfd}':
                continue
            known[normalized(title)][csfd] = {'csfd': csfd, 'url': url, 'canonical_title': title, 'year': years[0],
                'directors': chart_credits(article, 'Režie'), 'cast': chart_credits(article, 'Hrají')}
    return known


def chart_match(record, catalog):
    titles = title_names(record)
    if not titles or not str(record.get('year')).isdigit():
        return None
    credits = record.get('credits', {})
    directors = {normalized(x) for x in credits.get('directors', ())}
    actors = {normalized(x) for x in credits.get('cast', ())}
    year = int(record['year'])
    matches = {}
    for title in titles:
        for candidate in catalog.get(title, {}).values():
            same_cast = actors & candidate['cast']
            same_direction = directors & candidate['directors']
            difference = abs(year - candidate['year'])
            if difference == 0 and (len(same_cast) >= 2 or same_direction and same_cast):
                matches[candidate['csfd']] = candidate
    if len(matches) == 1:
        result, = matches.values()
        return {key: value for key, value in result.items() if key not in ('directors','cast')}
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inventory', type=Path)
    parser.add_argument('preview', type=Path)
    parser.add_argument('charts', nargs='+', type=Path)
    args = parser.parse_args()
    shows, _ = read_inventory(args.inventory)
    mapped = [json.loads(line) for line in args.preview.read_text(encoding='utf-8').splitlines()]
    catalog = chart_providers(args.charts)
    used = {row['csfd'] for row in mapped if row.get('csfd')}
    for row in mapped:
        if row.get('outcome') == 'přeskočeno':
            candidate = chart_match(shows[row['key']], catalog)
            if candidate and candidate['csfd'] not in used:
                print(json.dumps({**row, **candidate, 'outcome': 'k ověření'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
