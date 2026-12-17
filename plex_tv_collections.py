"""Maintain verified TV-only ČSFD rankings and a show-level smart 80+ collection."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from plex_auto_collections import _credit_new_collection, _find_collection, _id, _pages, _path, _reorder, _server_uri, _title


TV_TYPES = {'show': (2, 'Directory', 'ČSFD – žebříček seriálů'),
            'episode': (4, 'Video', 'ČSFD – žebříček epizod')}
SMART_TITLE = 'ČSFD 80 % a víc – seriály'
SMART_LABEL = 'ČSFD 80 % a víc'
PREFIX = re.compile(r'^ČSFD: (100|[1-9]?[0-9])([,.][0-9])? %(?:[ \t]*$|(?= · ))', re.MULTILINE)


def tv_score(row):
    value = row.get('score_text') if row.get('score_text') is not None else row.get('score')
    if isinstance(value, bool) or value is None:
        raise ValueError('Chybí ověřené hodnocení ČSFD.')
    try:
        result = Decimal(str(value).replace(',', '.'))
    except InvalidOperation as error:
        raise ValueError('Neplatné hodnocení ČSFD.') from error
    if not result.is_finite() or not 0 <= result <= 100 or result.as_tuple().exponent < -1:
        raise ValueError('ČSFD hodnocení je mimo očekávaný rozsah.')
    return result


def persisted_score(node):
    matches = list(PREFIX.finditer(node.get('summary', '')))
    if len(matches) != 1:
        return None
    whole, fractional = matches[0].groups()
    return Decimal(whole + (fractional or '').replace(',', '.'))


def tv_details(api, section, key, title, subtype, smart=False):
    root = api(_path(f'/library/metadata/{key}', includePreferences=1, skipRefresh=1))
    nodes = root.findall('./Directory')
    if len(nodes) != 1:
        raise ValueError(f'Plex nevrátil přesná data TV kolekce {key}.')
    node, = nodes
    actual_section = node.get('librarySectionID') or root.get('librarySectionID')
    accepted_smart = {'1','true'} if smart else {'0','false'}
    if (node.get('type') != 'collection' or node.get('ratingKey') != key or node.get('title') != title
            or node.get('smart','0') not in accepted_smart or node.get('subtype') not in {subtype,None}
            or actual_section not in {section,None}):
        raise ValueError(f'TV kolekce {key} má jiný typ, název nebo videotéku.')
    return node


def tv_members(api, key, subtype):
    tag = TV_TYPES[subtype][1]
    path = f'/library/collections/{key}/items'
    rows = _pages(api, path, tag)
    if any(row.get('type') != subtype for row in rows):
        raise ValueError(f'TV kolekce {key} obsahuje jiný typ videa.')
    return [_id(row.get('ratingKey')) for row in rows]


def tv_create(api, section, subtype, title, path, smart=False):
    code = TV_TYPES[subtype][0]
    uri = _server_uri(api, path)
    api(_path('/library/collections', type=code, sectionId=section, title=title, uri=uri, smart=int(smart)), method='POST')
    key = _find_collection(api, section, title, None)
    if key is None:
        raise ValueError(f'Plex nepotvrdil vytvoření TV kolekce {title}.')
    _credit_new_collection(api, section, key, tv_details(api, section, key, title, subtype, smart))
    return key


def check_smart_content(content, section, label):
    parsed = urlsplit(unquote(content or ''))
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key not in ('includeGuids', 'sort')]
    return (parsed.path.rstrip('/').endswith(f'/library/sections/{section}/all')
            and sorted(query) == [('label', label), ('type', '2')])


def tv_smart(api, section, expectations, library, known, apply):
    path = f'/library/sections/{section}'
    choices = api(_path(path + '/label', type=2)).findall('./Directory')
    matches = [node for node in choices if _title(node.get('title', '')) == _title(SMART_LABEL)]
    if len(matches) > 1 or matches and matches[0].get('title') != SMART_LABEL:
        raise ValueError(f'Plex nevrátil jednoznačný štítek {SMART_LABEL}.')
    label = _id(matches[0].get('key')) if matches else None
    params = {'type': 2, 'label': label} if label else None
    wanted = {key for key, row in expectations.items() if tv_score(row) >= 80}
    # Use direct show metadata as independent evidence for 80+ matches and refuse drift.
    positive = {key for key, node in library.items()
                if any(tag.get('tag') == SMART_LABEL for tag in node.findall('./Label'))}
    if positive and positive != wanted:
        raise ValueError(f'Seriálový štítek {SMART_LABEL} neodpovídá ověřeným pořadům ({len(positive)}/{len(wanted)}).')
    actual = {_id(item.get('ratingKey')) for item in _pages(api, path + '/all', 'Directory', params)} if label else set()
    if actual != wanted:
        raise ValueError('Vyhledávání podle štítku neodpovídá doloženým seriálům 80 %.')
    key = _find_collection(api, section, SMART_TITLE, known)
    if key is None and apply and wanted:
        key = tv_create(api, section, 'show', SMART_TITLE, _path(path + '/all', **params), smart=True)
    if key is not None:
        details = tv_details(api, section, key, SMART_TITLE, 'show', smart=True)
        if label is None or not check_smart_content(details.get('content'), section, label):
            raise ValueError(f'Plex má jinak nastavený uložený filtr v chytré kolekci {key}.')
        if set(tv_members(api, key, 'show')) != wanted:
            raise ValueError(f'Chytrá kolekce {key} obsahuje neodpovídající seriály.')
    return {'smart_id': key, 'smart_count': len(wanted), 'smart_verified': key is not None}


def tv_rank(api, section, subtype, ranked, known, apply):
    _, _, title = TV_TYPES[subtype]
    key = _find_collection(api, section, title, known)
    details = tv_details(api, section, key, title, subtype) if key else None
    before = tv_members(api, key, subtype) if key else []
    if set(before) - set(ranked):
        raise ValueError(f'Kolekce {title} už obsahuje další položky. Opouštím ji beze změny.')
    proposed = set(ranked) - set(before)
    complete = before == ranked and details is not None and details.get('collectionSort') == '2'
    if apply and key is not None and not complete and known != key:
        raise ValueError(f'Existující TV kolekci {title} ({key}) nelze měnit bez jejího potvrzeného ID.')
    moves = 0
    if apply and not complete:
        if key is None:
            key = tv_create(api, section, subtype, title, '/library/metadata/' + ','.join(ranked))
            details = tv_details(api, section, key, title, subtype)
        else:
            if proposed:
                addition = [item for item in ranked if item in proposed]
                uri = _server_uri(api, '/library/metadata/' + ','.join(addition))
                api(_path(f'/library/collections/{key}/items', uri=uri), method='PUT')
        if details.get('collectionSort') != '2':
            api(_path(f'/library/metadata/{key}/prefs', collectionSort=2), method='PUT')
        current = tv_members(api, key, subtype)
        if set(current) != set(ranked):
            raise ValueError(f'Plex nepotvrdil členy žebříčku {title} ({key}).')
        moves = _reorder(api, key, current, ranked, set(ranked))
        complete = (tv_members(api, key, subtype) == ranked
                    and tv_details(api, section, key, title, subtype).get('collectionSort') == '2')
        if not complete:
            raise ValueError(f'Plex nepotvrdil přesné pořadí TV kolekce {title} ({key}).')
    return {'sorted_id':key, 'count':len(ranked), 'moves':moves, 'order_verified':complete}


def sync_tv_collections(api, rows, apply=False, *, include_episodes=False, known_ids=None):
    """Use confirmed, persisted show/episode scores. Dry run by default.

    ``include_episodes`` explicitly enables a separate manual episode collection.
    ``known_ids`` keys ``(section, 'show'|'episode'|'smart_show')`` authorize
    advancing a previously created managed collection whose order/membership changed.
    """
    known_ids = known_ids or {}
    grouped = defaultdict(dict)
    for row in rows:
        subtype = row.get('type') or row.get('kind')
        if subtype not in TV_TYPES or subtype == 'episode' and not include_episodes:
            continue
        if row.get('outcome') not in (None, 'ověřeno'):
            continue
        section, item_id = _id(row['section']), _id(row['key'])
        score = tv_score(row)
        prior = grouped[(section,subtype)].setdefault(item_id, row)
        if (tv_score(prior), prior['title']) != (score,row['title']):
            raise ValueError(f'Vstupní TV položka {section}/{item_id} má nepřesné údaje.')
    if not grouped:
        return []
    sections = {node.get('key'):node.get('type') for node in api('/library/sections').findall('./Directory')}
    prepared = []
    for (section, subtype), expected in sorted(grouped.items(), key=lambda entry: (entry[0][0], TV_TYPES[entry[0][1]][0])):
        if sections.get(section) != 'show':
            raise ValueError(f'Sekce {section} není seriálová videotéka.')
        code, tag, _ = TV_TYPES[subtype]
        items = {_id(node.get('ratingKey')): node
                 for node in _pages(api, f'/library/sections/{section}/all', tag, {'type':code})}
        for item, row in expected.items():
            node = items.get(item)
            if (node is None or node.get('type') != subtype or node.get('title') != row['title']
                    or persisted_score(node) != tv_score(row)):
                raise ValueError(f'Plex nepotvrdil identitu nebo uložené ČSFD skóre {section}/{item}.')
        def ranking_key(key):
            display_order = (-tv_score(expected[key]), _title(items[key].get('grandparentTitle', '')),
                             _title(items[key].get('title','')), int(key))
            return display_order
        ranked = sorted(expected, key=ranking_key)
        prepared.append((section, subtype, expected, items, ranked))
    result = []
    for section, subtype, expected, items, ranked in prepared:
        row = {'section':section,'type':subtype}
        known = known_ids.get((section, subtype))
        if subtype == 'show':
            smart_id = known_ids.get((section, 'smart_show'))
            row.update(tv_smart(api, section, expected, items, _id(smart_id) if smart_id else None, apply))
        row.update(tv_rank(api, section, subtype, ranked, _id(known) if known else None, apply))
        result.append(row)
    return result
