from http.client import HTTPConnection
from urllib.parse import urlencode
from xml.etree import ElementTree as ET
import re, json, time
"""Scoped native Plex artwork transport. Append after the initialized PMS prefix."""
import base64
import binascii
from hashlib import sha256
from http.client import HTTPException
import struct
import zlib

BULK_LIMIT = 16 * 1024 * 1024
BULK_BATCH = 24
BULK_TYPE_TAGS = {'movie': 'Video', 'show': 'Directory', 'season': 'Directory', 'episode': 'Video'}
BULK_MIME = {'image/jpeg': 'jpg', 'image/png': 'png'}
BULK_PILOT = {}
BULK_SCORE = re.compile(r'^ČSFD:[ \t]*(\d{1,3}(?:[,.]\d)?)[ \t]*%(?=[ \t]*(?:·|\r?\n|$))')
BULK_DIGEST = re.compile(r'[0-9a-f]{64}')
BULK_REDIRECTS = {301, 302, 303, 307, 308}


class BulkHTTPError(ValueError):
    def __init__(self, path, method, status):
        super().__init__(f'Plex HTTP {status} pro {method} {path.split("?")[0]}')
        self.status = status


class UnusableArt(ValueError):
    pass


def bulk_emit(event, **fields):
    print(json.dumps({'event': event, **fields}, ensure_ascii=False), flush=True)


def bulk_hash(data):
    return sha256(data).hexdigest()


def bulk_json_hash(value):
    return bulk_hash(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                separators=(',', ':')).encode())


def bulk_request(path, method='GET', body=None, accept='application/xml', content_type=None):
    connection = HTTPConnection('127.0.0.1', 32400, timeout=15)
    headers = {'X-Plex-Token': token, 'Accept': accept, 'Accept-Encoding': 'identity'}
    if body is not None:
        headers['Content-Type'] = content_type
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status not in {200, 201, 202, 204}:
            raise BulkHTTPError(path, method, response.status)
        result = response.read(BULK_LIMIT + 1)
        if len(result) > BULK_LIMIT:
            raise ValueError('Plex vrátil obrázek větší než limit dávky.')
        length = response.getheader('Content-Length')
        if length is not None and (not length.isdecimal() or int(length) != len(result)):
            raise ValueError('Odpověď Plexu má neúplná data.')
        return result
    finally:
        connection.close()


def bulk_xml(path):
    try:
        document = ET.fromstring(bulk_request(path))
    except ET.ParseError:
        raise ValueError('Plex nevrátil platná XML metadata.') from None
    if document.tag != 'MediaContainer':
        raise ValueError('Plex vrátil jiný typ metadat.')
    return document


def bulk_scope(row, allow_details):
    if not isinstance(row, dict):
        raise ValueError('Položka dávky není záznam.')
    key, section, kind, score = (row.get(field) for field in ('key', 'section', 'type', 'score'))
    if (not isinstance(key, str) or not re.fullmatch(r'[1-9][0-9]{0,15}', key)
            or not isinstance(section, str) or not re.fullmatch(r'[1-9][0-9]{0,8}', section)
            or not isinstance(kind, str) or kind not in BULK_TYPE_TAGS
            or type(score) not in (int,float) or not 0 <= score <= 100 or round(score*10) != score*10
            or row.get('title') is not None and not isinstance(row['title'], str)):
        raise ValueError('Chybí ověřený klíč, knihovna, typ nebo skóre ČSFD.')
    if kind in {'season', 'episode'} and (not allow_details or row.get('verified_match') is not True):
        raise ValueError('Sezóna nebo epizoda nemá potvrzenou samostatnou shodu.')
    return key, section, kind, score



def bulk_art_kind(row):
    declared = row['type']
    layout = row.get('art_kind', declared)
    if layout != declared and not (
        layout == 'episode' and declared == 'movie' and row.get('verified_match') is True
    ):
        raise ValueError('Formát obrázku neodpovídá ověřenému typu.')
    return layout

def bulk_check_batch(rows):
    if not isinstance(rows, list) or not rows or len(rows) > BULK_BATCH:
        raise ValueError(f'Dávka musí mít jednu až {BULK_BATCH} položek.')
    keys = [row.get('key') for row in rows if isinstance(row, dict)]
    if len(keys) != len(rows) or not all(isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
        raise ValueError('Dávka obsahuje neplatný nebo duplicitní klíč.')


def bulk_thumb(key, path, *, candidate=False):
    endpoint = r'(?:thumb|poster|posters)' if candidate else 'thumb'
    if (not isinstance(path, str) or len(path) > 1024
            or not re.fullmatch(rf'/library/metadata/{key}/{endpoint}(?:/[A-Za-z0-9_.\-]+)*', path)
            or any(segment in {'.', '..'} for segment in path.split('/'))):
        raise UnusableArt('Položka nemá ověřený místní obrázek ke svému vlastnímu klíči.')
    return path


def bulk_identity(value):
    if (not isinstance(value, str) or not value or len(value) > 2048
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or 'x-plex-token' in value.casefold()):
        raise ValueError('Plex vrátil neplatnou identitu obrázku.')
    return value


def bulk_metadata(row, allow_details):
    key, section, kind, score = bulk_scope(row, allow_details)
    root = bulk_xml(f'/library/metadata/{key}?skipRefresh=1')
    children = [node for node in root if node.tag in {'Video', 'Directory'}]
    if len(children) != 1 or children[0].tag != BULK_TYPE_TAGS[kind]:
        raise ValueError('Plex nevrátil jeden prvek očekávaného typu.')
    item = children[0]
    actual_section = item.get('librarySectionID') or root.get('librarySectionID')
    title, summary = item.get('title'), item.get('summary', '')
    actual_score = BULK_SCORE.match(summary)
    if (item.get('ratingKey') != key or item.get('type') != kind or actual_section != section
            or not title or row.get('title') not in {None, title}
            or not actual_score or float(actual_score.group(1).replace(',','.')) != score):
        raise ValueError('Identita položky nebo přesné skóre v záhlaví Plexu nesouhlasí.')
    art_kind = bulk_art_kind(row)
    fingerprint = bulk_json_hash({
        'key': key, 'section': section, 'type': kind, 'title': title, 'summary': summary,
        'ratings': {name: value for name, value in item.attrib.items() if 'rating' in name.lower()},
        'ratings_detail': sorted(tuple(sorted(element.attrib.items())) for element in item.findall('./Rating')),
    })
    return {
        'key': key, 'section': section, 'type': kind, 'title': title, 'score': score,
        'verified_match': row.get('verified_match') is True, 'fingerprint': fingerprint, 'art_kind': art_kind,
        'thumb': bulk_thumb(key, item.get('thumb')),
        'thumb_locked': any(field.get('name') == 'thumb' and field.get('locked') in {'1', 'true'}
                            for field in item.findall('./Field')),
    }


def bulk_photos(key):
    root = bulk_xml(f'/library/metadata/{key}/posters')
    options = {}
    selected = set()
    for node in root.findall('./Photo'):
        chosen = node.get('selected') in {'1', 'true'}
        try:
            identity = bulk_identity(node.get('ratingKey'))
        except ValueError:
            if chosen:
                raise
            continue
        thumb = node.get('thumb')
        if identity in options and thumb != options[identity]:
            raise ValueError('Plex vrátil konfliktní možnosti plakátů.')
        options[identity] = thumb
        if chosen:
            selected.add(identity)
    if len(selected) > 1:
        raise ValueError('Plex vrátil více vybraných obrázků.')
    return options, next(iter(selected), None)


def bulk_jpeg_dimensions(data):
    if data.rfind(b'\xff\xd9') < max(10, len(data) - 65536):
        raise UnusableArt('Data JPEG nejsou ukončená.')
    frames = {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}
    offset = 2
    while offset + 3 < len(data) and data[offset] == 0xff:
        while offset < len(data) and data[offset] == 0xff:
            offset += 1
        if offset + 3 >= len(data) or data[offset] in {0xd9, 0xda}:
            break
        marker = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 3], 'big')
        if length < 2 or offset + 1 + length > len(data):
            break
        if marker in frames and length >= 8:
            height = int.from_bytes(data[offset + 4:offset + 6], 'big')
            width = int.from_bytes(data[offset + 6:offset + 8], 'big')
            if width and height:
                return width, height
            break
        offset += length + 1
    raise UnusableArt('Rozměry JPEG nelze ověřit.')


def bulk_png_dimensions(data):
    if len(data) < 45:
        raise UnusableArt('Data PNG jsou neúplná.')
    offset = 8
    dimensions = None
    data_blocks = 0
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], 'big')
        end = offset + size + 12
        if end > len(data):
            break
        chunk = data[offset + 4:end - 4]
        kind, payload = chunk[:4], chunk[4:]
        if zlib.crc32(chunk) != int.from_bytes(data[end - 4:end], 'big'):
            break
        if offset == 8:
            if kind != b'IHDR' or size != 13:
                break
            dimensions = struct.unpack('>II', payload[:8])
        elif kind in {b'acTL', b'fcTL', b'fdAT'}:
            raise UnusableArt('Animovaný obrázek se nepřepisuje.')
        elif kind == b'IDAT':
            data_blocks += 1
        elif kind == b'IEND' and size == 0 and end == len(data) and dimensions and data_blocks:
            return dimensions
        offset = end
    raise UnusableArt('Kontrolní součty nebo rozměry PNG nesouhlasí.')


def bulk_image_info(data):
    if data.startswith(b'\xff\xd8\xff'):
        return ('jpg', *bulk_jpeg_dimensions(data))
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return ('png', *bulk_png_dimensions(data))
    raise UnusableArt('Plex nevrátil nativní statický obrázek JPEG nebo PNG.')


def bulk_usable_dimensions(kind, width, height):
    if not 200 <= width <= 4000 or not 200 <= height <= 6000 or width * height > 24_000_000:
        raise UnusableArt('Obrázek je mimo ověřitelné rozměry.')
    aspect = width / height
    if (0.45 <= aspect <= 0.86 and height >= 300
            or kind == 'episode' and 1.55 <= aspect <= 2.0 and width >= 360 and height >= 200):
        return
    raise UnusableArt('Poměr stran neodpovídá použitelnému obrázku pro tento typ položky.')


def bulk_image(key, path, transport=None, *, candidate=False, native_only=False, kind=None):
    target = bulk_thumb(key, path, candidate=candidate)
    if transport not in {None, 'raw', 'transcode'} or native_only and transport == 'transcode':
        raise ValueError('Neplatný způsob čtení obrázku.')
    if transport != 'transcode':
        try:
            data = bulk_request(target, accept='image/*')
            return data, bulk_image_info(data), 'raw'
        except BulkHTTPError as error:
            if native_only or transport == 'raw' or error.status not in BULK_REDIRECTS:
                raise
        except UnusableArt:
            if native_only or transport == 'raw':
                raise
    width, height = (1600, 900) if kind == 'episode' else (1200, 1800)
    query = urlencode({'url': target, 'width': width, 'height': height, 'minSize': 1, 'upscale': 0})
    data = bulk_request('/photo/:/transcode?' + query, accept='image/*')
    return data, bulk_image_info(data), 'transcode'


def bulk_asset(row, allow_details):
    current = bulk_metadata(row, allow_details)
    options, selected = bulk_photos(current['key'])
    data, (kind, width, height), transport = bulk_image(current['key'], current['thumb'],
                                                      row.get('active_transport'), kind=current['art_kind'])
    return current, options, selected, data, kind, width, height, transport


def bulk_upload(key, data, content_type):
    bulk_request(f'/library/metadata/{key}/posters', method='POST', body=data, content_type=content_type)


def bulk_select(key, identity):
    query = urlencode({'url': bulk_identity(identity)})
    bulk_request(f'/library/metadata/{key}/poster?{query}', method='PUT')


def bulk_new_photos(photos, before):
    return [identity for identity in photos if identity not in before and identity.startswith('upload://')]


def bulk_current_data(current, transport=None, *, native_only=False):
    return bulk_image(current['key'], current['thumb'], transport, native_only=native_only,
                      kind=current['art_kind'])[0]

"""Return ephemeral source images scoped to explicitly verified ČSFD rows."""


def bulk_original_source(metadata, active, options, selected, known):
    key = metadata['key']
    active_data, active_kind, width, height, active_transport = active
    active_hash = bulk_hash(active_data)
    known_score = known.get('score')
    known_photo = known.get('selected_photo')
    known_hash = known.get('sha256', known.get('image_sha256'))
    known_badge = (known_hash is not None and active_hash == known_hash
                   or known_photo is not None and selected == known_photo)
    if known_badge and known_score == metadata['score']:
        raise UnusableArt('Tato ověřená hodnota je už na aktivním obrázku.')
    if not known_badge and key not in BULK_PILOT:
        return metadata['thumb'], selected, active_data, active_kind, width, height, active_transport

    base_identity = known.get('source_photo', known.get('original_selector'))
    if base_identity is None or base_identity == selected or base_identity not in options:
        raise UnusableArt('Nelze určit původní obrázek bez již vloženého štítku.')
    candidate = options[base_identity]
    if candidate == metadata['thumb']:
        raise UnusableArt('Volba zdroje ukazuje na nynější obrázek se štítkem.')
    source, (kind, width, height), source_transport = bulk_image(
        key, candidate, known.get('source_transport'), candidate=True, kind=metadata['art_kind'])
    expected = known.get('source_sha256')
    source_hash = bulk_hash(source)
    if source_hash == active_hash or expected and source_hash != expected:
        raise UnusableArt('Původní obrázek bez štítku se nepodařilo ověřit.')
    return candidate, base_identity, source, kind, width, height, source_transport


def bulk_read(rows, allow_details, known_by_key):
    bulk_check_batch(rows)
    if not isinstance(known_by_key, dict):
        raise ValueError('Přehled dříve vložených štítků nemá správný formát.')
    for row in rows:
        try:
            key, _, _, score = bulk_scope(row, allow_details)
            if BULK_PILOT.get(key) == score:
                bulk_emit('skipped', key=key, reason='Ověřený štítek z pilotu má totožné skóre.')
                continue
            known = known_by_key.get(key, {})
            if not isinstance(known, dict):
                raise ValueError('Neplatný záznam předchozího obrázku.')
            meta, options, selected, data, fmt, width, height, transport = bulk_asset(row, allow_details)
            base_path, base_photo, base, base_fmt, base_w, base_h, base_transport = bulk_original_source(
                meta, (data, fmt, width, height, transport), options, selected, known)
            bulk_usable_dimensions(meta['art_kind'], base_w, base_h)
            after = bulk_metadata(row, allow_details)
            _, selected_after = bulk_photos(key)
            if after != meta or selected_after != selected:
                raise ValueError('Plex změnil obrázek nebo metadata během čtení.')
            bulk_emit(
                'poster', **meta,
                active_photo=selected, active_sha256=bulk_hash(data), active_transport=transport,
                source_thumb=base_path, source_photo=base_photo, source_sha256=bulk_hash(base),
                source_transport=base_transport, format=base_fmt, width=base_w, height=base_h,
                base64=base64.b64encode(base).decode('ascii'),
            )
        except (ValueError, OSError, HTTPException) as error:
            bulk_emit('skipped', key=row.get('key'), reason=str(error))


"""Write native Plex artwork only after an exact reread of the ephemeral snapshot."""

BULK_SEARCH_TYPE = {'movie': 1, 'show': 2, 'season': 3, 'episode': 4}
BULK_RESTORE_MIME = {'jpg': 'image/jpeg', 'png': 'image/png'}


def bulk_prepared(row, allow_details):
    key, _, _, score = bulk_scope(row, allow_details)
    if BULK_PILOT.get(key) == score:
        raise ValueError('Ověřený štítek z pilotu má totožné skóre.')
    content_type = row.get('content_type')
    encoded = row.get('image_base64')
    checksum = row.get('image_sha256')
    if (row.get('event') != 'poster' or not isinstance(content_type, str) or content_type not in BULK_MIME
            or not isinstance(encoded, str) or len(encoded) > (BULK_LIMIT + 2) // 3 * 4
            or any(not isinstance(row.get(name), str) or not BULK_DIGEST.fullmatch(row[name])
                   for name in ('fingerprint', 'active_sha256', 'source_sha256', 'image_sha256'))
            or row.get('active_transport') not in {'raw', 'transcode'}
            or row.get('source_transport') not in {'raw', 'transcode'}):
        raise ValueError('Chybí ověřená identita obrazu, skóre nebo formát nahrávaného souboru.')
    for field in ('active_photo', 'source_photo'):
        if row.get(field) is not None:
            bulk_identity(row[field])
    bulk_thumb(key, row.get('thumb'))
    bulk_thumb(key, row.get('source_thumb'), candidate=True)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('Nahrávaný obrázek nemá platný přenosový formát.') from None
    fmt, width, height = bulk_image_info(data)
    if (fmt != BULK_MIME[content_type] or len(data) > BULK_LIMIT or bulk_hash(data) != checksum
            or checksum in {row['active_sha256'], row['source_sha256']}
            or width != row.get('width') or height != row.get('height')):
        raise ValueError('Kontrolní součet, formát nebo rozměry nahrávaného obrázku nesouhlasí.')
    bulk_usable_dimensions(bulk_art_kind(row), width, height)
    return data


def bulk_upload_preflight(row, allow_details):
    current, photos, selected, active_bytes, active_kind, width, height, transport = bulk_asset(row, allow_details)
    if (current['thumb'] != row['thumb'] or current['fingerprint'] != row['fingerprint']
            or current['thumb_locked'] != row.get('thumb_locked')
            or selected != row.get('active_photo') or bulk_hash(active_bytes) != row['active_sha256']):
        raise ValueError('Aktivní obrázek nebo metadata se po prohlédnutí změnily.')
    source_photo = row.get('source_photo')
    if row['source_thumb'] == row['thumb'] and source_photo == selected:
        source_hash = bulk_hash(active_bytes)
    else:
        if source_photo is None or photos.get(source_photo) != row['source_thumb']:
            raise ValueError('Zvolený zdroj bez štítku už Plex nenabízí.')
        source, _, _ = bulk_image(current['key'], row['source_thumb'], row['source_transport'],
                                  candidate=True, kind=current['art_kind'])
        source_hash = bulk_hash(source)
    if source_hash != row['source_sha256']:
        raise ValueError('Podkladový obrázek se od prohlédnutí změnil.')
    return current, photos, selected, active_bytes, active_kind, transport


def bulk_await(row, allow_details, before, previous, previous_thumb, expected_hash):
    key = row['key']
    selected_explicitly = False
    last_problem = 'Plex zatím nevrátil nový obrázek.'
    for _ in range(10):
        options, selected = bulk_photos(key)
        new = bulk_new_photos(options, before)
        if len(new) > 1:
            raise ValueError('Plex eviduje více současně nahraných obrázků.')
        if selected is not None and selected != previous and selected not in new:
            raise ValueError('Během výměny se aktivní obrázek změnil jinou cestou.')
        current = bulk_metadata(row, allow_details)
        if new or current['thumb'] != previous_thumb:
            try:
                data = bulk_current_data(current, native_only=True)
            except BulkHTTPError as error:
                if error.status not in BULK_REDIRECTS:
                    raise
                last_problem = 'Plex neposkytl nativní bajty obrázku.'
            else:
                if bulk_hash(data) == expected_hash:
                    return current, selected or (new[0] if len(new) == 1 else None)
                last_problem = 'Nativní bajty vybraného obrázku nesouhlasí s odeslaným souborem.'
        if len(new) == 1 and selected not in new and not selected_explicitly:
            bulk_select(key, new[0])
            selected_explicitly = True
        time.sleep(0.35)
    raise ValueError(last_problem)


def bulk_restore_lock(current, locked):
    query = urlencode({
        'id': current['key'], 'type': BULK_SEARCH_TYPE[current['type']], 'thumb.locked': int(locked),
    })
    bulk_request(f'/library/sections/{current["section"]}/all?{query}', method='PUT')


def bulk_rollback(row, allow_details, original, old_options, old_selected, original_bytes, original_kind, source_transport):
    key = row['key']
    options, selected = bulk_photos(key)
    active = bulk_metadata(row, allow_details)
    old_hash = bulk_hash(original_bytes)
    active_is_old_path = active['thumb'] == original['thumb'] and selected == old_selected
    if active_is_old_path:
        observed_hash = bulk_hash(bulk_current_data(active, source_transport))
    else:
        try:
            observed_hash = bulk_hash(bulk_current_data(active, native_only=True))
        except BulkHTTPError as error:
            if error.status not in BULK_REDIRECTS:
                raise
            observed_hash = None
    expected_selection = old_selected
    restore_transport = source_transport
    if observed_hash != old_hash or old_selected is not None and selected != old_selected:
        new = bulk_new_photos(options, old_options)
        own_selected = selected in new and (len(new) == 1 or observed_hash == row['image_sha256'])
        own_unmarked = (selected is None and active['thumb'] != original['thumb']
                        and (len(new) == 1 or observed_hash == row['image_sha256']))
        if not own_selected and not own_unmarked:
            raise ValueError('Aktivní obrázek nelze bezpečně připsat tomuto zápisu.')
        prior_matches = [identity for identity, path in old_options.items() if path == original['thumb']]
        prior = old_selected or (prior_matches[0] if len(prior_matches) == 1 else None)
        if prior is not None and prior in options:
            expected_selection = prior
            bulk_select(key, prior)
        else:
            bulk_upload(key, original_bytes, BULK_RESTORE_MIME[original_kind])
            _, expected_selection = bulk_await(
                row, allow_details, options, selected, active['thumb'], old_hash)
            restore_transport = 'raw'
    reset_lock = False
    for _ in range(8):
        current = bulk_metadata(row, allow_details)
        _, selected = bulk_photos(key)
        if selected is None or expected_selection is None or selected == expected_selection:
            if bulk_hash(bulk_current_data(current, restore_transport)) == old_hash:
                if current['thumb_locked'] == original['thumb_locked']:
                    return
                if not reset_lock:
                    bulk_restore_lock(current, original['thumb_locked'])
                    reset_lock = True
        time.sleep(0.35)
    raise ValueError('Plex nepotvrdil obnovení původního obrázku.')


def bulk_write(rows, allow_details):
    bulk_check_batch(rows)
    encoded_size = sum(len(row['image_base64']) for row in rows if isinstance(row.get('image_base64'), str))
    if encoded_size > 96 * 1024 * 1024:
        raise ValueError('Dávka obrázků je větší než přenosový limit 96 MiB.')
    for row in rows:
        try:
            data = bulk_prepared(row, allow_details)
            snapshot = bulk_upload_preflight(row, allow_details)
        except (ValueError, OSError, HTTPException) as error:
            bulk_emit('skipped', key=row['key'], reason=str(error))
            continue
        current, options, old_selected, old_bytes, old_kind, read_transport = snapshot
        key = current['key']
        try:
            bulk_upload(key, data, row['content_type'])
            after, selected = bulk_await(
                row, allow_details, options, old_selected, current['thumb'], row['image_sha256'])
            if after['fingerprint'] != current['fingerprint']:
                raise ValueError('Během výměny obrázku se změnila další metadata.')
        except (ValueError, OSError, HTTPException) as error:
            try:
                bulk_rollback(row, allow_details, current, options, old_selected, old_bytes, old_kind, read_transport)
            except (ValueError, OSError, HTTPException) as recovery:
                bulk_emit('rollback_incomplete', key=key, reason=str(error), recovery=str(recovery))
                raise ValueError('Další zápisy této dávky zastaveny po neověřené obnově.') from None
            bulk_emit('rollback_verified', key=key, reason=str(error))
            continue
        bulk_emit(
            'verified', key=key, title=after['title'], section=after['section'], type=after['type'],
            score=after['score'], thumb=after['thumb'], selected_photo=selected, sha256=row['image_sha256'],
            width=row['width'], height=row['height'], content_type=row['content_type'],
            source_photo=row.get('source_photo'), source_sha256=row['source_sha256'],
            source_transport=row['source_transport'],
        )

