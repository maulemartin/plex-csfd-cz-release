"""Read the primary synopsis on an already saved ČSFD film profile.

Use the text locally as a fact reference for an independently worded synopsis.
This helper accepts no network URLs and prints only attribution metadata.
"""

import argparse
import json
from pathlib import Path
import re

from csfd_parse import _Document, _CSFD_HOSTS, _FILM_PATH, _json_object, _url_id


def primary_plot(html, expected_id):
    film_id = str(expected_id)
    if not re.fullmatch(r'[1-9][0-9]*', film_id):
        raise ValueError('Neplatné ID ČSFD')
    root = _Document(html).root
    canonical = [link.attrs.get('href', '') for link in root.descendants('link')
                 if 'canonical' in link.attrs.get('rel', '').split()]
    if len(canonical) != 1 or _url_id(canonical[0], _CSFD_HOSTS, _FILM_PATH) != film_id:
        raise ValueError('Kanonický odkaz ČSFD neodpovídá očekávanému filmu')
    profiles = list(root.descendants(css_class='main-movie'))
    if len(profiles) != 1:
        raise ValueError('Chybí jednoznačný profil filmu')
    profile = profiles[0]
    data = _json_object(profile.attrs.get('data-recent-profile', ''), 'film profile data')
    if data.get('type') != 'film' or str(data.get('id')) != film_id:
        raise ValueError('Profil ČSFD uvádí jiné dílo')
    containers = list(profile.descendants(css_class='body--plots'))
    if not containers:
        return None
    if len(containers) != 1:
        raise ValueError('Na profilu je více sekcí s popisem')
    blocks = list(containers[0].descendants(css_class='plot-full'))
    if not blocks:
        return None
    if len(blocks) != 1:
        raise ValueError('Na profilu je více hlavních popisů')
    paragraphs = list(blocks[0].descendants('p'))
    text = '\n\n'.join(part for part in (p.text(skip=('span-more-small',)) for p in paragraphs) if part)
    if len(text) < 40:
        return None
    credit_elements = [em for em in blocks[0].descendants('em') if em.has_class('span-more-small')]
    credits = [el.text().strip('() ') for el in credit_elements if el.text()]
    credit_links = [link.attrs.get('href') for el in credit_elements for link in el.descendants('a')
                    if link.attrs.get('href')]
    return {'id': film_id, 'url': canonical[0], 'title': data.get('value'),
            'text': text, 'credit': credits, 'credit_links': credit_links}


def main():
    parser = argparse.ArgumentParser(description='Ověřuje místní kopii popisu na ČSFD.')
    parser.add_argument('html_file', type=Path)
    parser.add_argument('film_id')
    args = parser.parse_args()
    plot = primary_plot(args.html_file.read_bytes(), args.film_id)
    if plot is None:
        print(json.dumps({'id': args.film_id, 'has_plot': False}, ensure_ascii=False))
        return
    text = plot.pop('text')
    print(json.dumps({**plot, 'words': len(text.split()), 'has_plot': True}, ensure_ascii=False))


if __name__ == '__main__':
    main()
