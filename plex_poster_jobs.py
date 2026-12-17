"""Render explicitly verified ČSFD scores, keeping only source and output hashes."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from http.client import HTTPException
import json
from pathlib import Path
import time

from plex_auto import Plex, STATE, atomic, read_json
import plex_auto_probe
import plex_poster_native as native
from plex_poster_renderer import render

STYLE = 'csfd-top-left-v1'
LEDGER = STATE / 'poster-labels.json'


def _snapshot(row, known):
    meta, choices, selected, active, fmt, width, height, transport = native.bulk_asset(row, True)
    active_hash = native.bulk_hash(active)
    own_badge = known.get('sha256') == active_hash or (
        known.get('selected_photo') is not None and known['selected_photo'] == selected
    )
    if own_badge and known.get('style') == STYLE and known.get('score') == row['score']:
        return None, None

    source, source_fmt, source_photo = active, fmt, selected
    source_path, source_transport = meta['thumb'], transport
    if own_badge:
        source_photo = known.get('source_photo')
        source_path = choices.get(source_photo)
        if not source_path or source_photo == selected or source_path == meta['thumb']:
            raise ValueError('Původní obrázek bez štítku už Plex nenabízí.')
        source, (source_fmt, candidate_w, candidate_h), source_transport = native.bulk_image(
            meta['key'], source_path, candidate=True, kind=meta['art_kind'],
        )
        if (native.bulk_hash(source) != known.get('source_sha256')
                or (candidate_w, candidate_h) != (width, height)):
            raise ValueError('Podklad bez štítku se po změně skóre nepodařilo ověřit.')
    native.bulk_usable_dimensions(meta['art_kind'], width, height)
    return {
        **meta, 'event': 'poster', 'active_photo': selected, 'active_sha256': active_hash,
        'active_transport': transport, 'source_thumb': source_path, 'source_photo': source_photo,
        'source_sha256': native.bulk_hash(source), 'source_transport': source_transport,
        'format': source_fmt, 'width': width, 'height': height,
    }, source


def run_posters(plex, rows, limit, *, apply=False):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('Limit obrázků musí být v rozsahu 1 až 500.')
    keys = [native.bulk_scope(row, True)[0] for row in rows]
    if len(set(keys)) != len(keys):
        raise ValueError('V plánu se opakuje stejný klíč.')
    native.token = plex.token
    ledger = read_json(LEDGER, {})
    counts = Counter()
    config = plex.mounts['/config'] if hasattr(plex, 'mounts') else plex_auto_probe.mounts['/config']
    started = 0
    now = int(time.time())

    for row in rows:
        key = row['key']
        prior = ledger.get(key, {})
        if prior.get('score') == row['score'] and prior.get('internal_guid') == row.get('internal_guid'):
            if prior.get('style') == STYLE and prior.get('thumb') == row.get('thumb'):
                continue
            if prior.get('retry_at', 0) > now:
                continue
        if started >= limit:
            break
        started += 1
        captured = []
        previous_emit = native.bulk_emit
        try:
            snapshot, source = _snapshot(row, prior)
            if snapshot is None:
                continue
            if not apply:
                captured.append({'event': 'would_render', 'key': key, 'score': row['score']})
            else:
                jpeg = render(source, snapshot['art_kind'], snapshot['width'], snapshot['height'],
                              snapshot['score'], config)
                upload = {
                    **snapshot, 'content_type': 'image/jpeg',
                    'image_base64': base64.b64encode(jpeg).decode('ascii'),
                    'image_sha256': native.bulk_hash(jpeg),
                }
                native.bulk_emit = lambda event, **fields: captured.append({'event': event, **fields})
                native.bulk_write([upload], True)
        except (ValueError, OSError, RuntimeError, HTTPException) as error:
            captured.append({'event': 'failed', 'key': key, 'reason': str(error)})
        finally:
            native.bulk_emit = previous_emit

        for item in captured:
            print(json.dumps(item, ensure_ascii=False), flush=True)
            kind = item['event']
            counts[kind] += 1
            if not apply:
                continue
            if kind == 'verified':
                ledger[key] = {**item, 'style': STYLE, 'internal_guid': row.get('internal_guid')}
            elif kind in {'failed', 'skipped', 'rollback_verified'}:
                # A failed refresh must not replace the score of the still-active badge.
                ledger[key] = {**prior, 'retry_at': now + 86400, 'reason': item.get('reason')}
            elif kind == 'rollback_incomplete':
                raise RuntimeError('Plex nepotvrdil původní obrázek po neúspěšné výměně. Dávka zastavena.')
        if apply and captured:
            atomic(LEDGER, ledger)
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('--limit', type=int, default=24)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding='utf-8'))
    if not isinstance(plan, list):
        parser.error('Plán musí být seznam přesně ověřených položek.')
    result = run_posters(Plex(), plan, args.limit, apply=args.apply)
    print(json.dumps({'art_summary': result}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
