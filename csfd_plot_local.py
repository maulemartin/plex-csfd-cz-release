"""Read the primary synopsis on an already saved ČSFD film profile.

The command accepts an offline HTML copy and prints source metadata.
"""

import argparse
import json
from pathlib import Path
import re

from csfd_parse import _Document, _CSFD_HOSTS, _FILM_PATH, _json_object, _url_id


_WORD = re.compile(r"[^\W\d_]+")
_ENGLISH = set(
    "the a an and that with after who when during her his they their from upon which finds wants becomes through "
    "against while must into have has are then before she him as by along was were how its them out only where "
    "for more can about there film young one begins herself himself".split()
)
_CZECH = set(
    "aby ale ani ačkoliv byl byla byli bylo bude budou do i jak jako je jeho její jejich jen ještě již jsou "
    "k když kde kdo která které kterého kteří který má mezi může na nad nebo než od po podle pod pro před "
    "předtím při se si spolu stále však svým tak také tam teď ten to toho tuto už v ve velmi včetně zatím že ze".split()
)
_CZECH_DISTINCTIVE = re.compile(r"[ěřů]", re.I)
_CZECH_TERMS = set(
    "ačkoli chlapec který které kterého kteří celý dívka jejich jich může můžeš musí nejdřív nejprve něco"
    " poté právě proč společně svůj své svého svým teprve všechno začne zůstane".split()
)
_SLOVAK_TERMS = {"bol", "bola", "keď", "kdeže", "ktorá", "ktoré", "ktorý", "môže", "sa", "svojho", "všetko"}
_SLOVAK_DISTINCTIVE = re.compile(r"[äĺľôŕ]", re.I)


def clearly_english(text):
    words = _WORD.findall(text.casefold())
    if len(words) < 5 or _CZECH_DISTINCTIVE.search(text):
        return False
    markers = [word for word in words if word in _ENGLISH]
    return len(set(markers)) >= 2 and len(markers) / len(words) >= 0.18 and len(set(words) & _CZECH) < 2


def wants_synopsis(body):
    return not body.strip() or clearly_english(body)


def selected_synopsis(body, synopsis):
    return synopsis if synopsis and wants_synopsis(body) else body


def profile_plot(profile):
    """Read one unambiguous Czech description from an already identified profile."""
    containers = list(profile.descendants(css_class="body--plots"))
    if len(containers) != 1:
        return None
    blocks = list(containers[0].descendants(css_class="plot-full"))
    if len(blocks) != 1:
        return None
    block, = blocks
    paragraphs = list(block.descendants("p"))
    languages = {node.attrs["lang"].lower().split("-")[0]
                 for node in (profile, containers[0], block, *paragraphs) if node.attrs.get("lang")}
    text = "\n\n".join(part for part in (p.text(skip=("span-more-small",)) for p in paragraphs) if part)
    words = set(_WORD.findall(text.casefold()))
    czech_markers = words & _CZECH
    czech_evidence = _CZECH_DISTINCTIVE.search(text) or len(words & _CZECH_TERMS) >= 2
    if (len(text) < 35 or clearly_english(text) or languages - {"cs"}
            or _SLOVAK_DISTINCTIVE.search(text) or len(words & _SLOVAK_TERMS) >= 2
            or not ("cs" in languages or len(czech_markers) >= 2 and czech_evidence)):
        return None
    credits = [el for el in block.descendants("em", "span-more-small") if el.text()]
    return {"text": text, "credit": [el.text().strip("() ") for el in credits],
            "credit_links": [link.attrs["href"] for el in credits for link in el.descendants("a")
                             if link.attrs.get("href")]}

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
    plot = profile_plot(profile)
    if plot is None:
        return None
    return {'id': film_id, 'url': canonical[0], 'title': data.get('value'), **plot}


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
