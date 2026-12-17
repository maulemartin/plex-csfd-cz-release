from pathlib import Path
import copy
import json
import re
import sys
import xml.etree.ElementTree as ET
import plex_czech_tracks as classifier

PREFIX = re.compile(r'^ČSFD: (?:100|[1-9]?[0-9]) %(?:\n\n|\Z)')
FULL_NAMED = re.compile(r'\b(?:full|úpln\w+|kompletn\w+)\b')
original_duration = classifier._coverage_kind

def reviewed_coverage(coverage):
    outcome = original_duration(coverage)
    if outcome == 'full' and coverage['duration_sec'] >= 1500 and coverage['count'] / coverage['duration_sec'] < 2/60:
        return None
    return outcome

def reviewed_kind(stream, props, coverage, name):
    flags = {classifier._flag(value) for value in (stream.get('forced'), props.get('forced'), props.get('forced_track'))} - {None}
    timing = reviewed_coverage(coverage)
    restricted = bool(classifier._RESTRICTED_SUBTITLE.search(name))
    if timing == 'full':
        return 'full' if True not in flags and not restricted else None
    if timing == 'few' and not FULL_NAMED.search(name):
        return 'few'
    if flags != {True} or not coverage or FULL_NAMED.search(name):
        return None
    total = coverage['count'] if coverage.get('complete') is True else classifier._number(props.get('tag_number_of_frames'))
    if total is None or total < coverage['count'] or total > 60:
        return None
    rate = total / coverage['duration_sec'] * 60
    return 'few' if rate <= 1 else None

classifier._subtitle_kind = reviewed_kind


def notes_for(video, result):
    if not result['versions']:
        return []
    all_ids = {version['media_id'] for version in result['versions']}
    resolutions = {media.get('id'):media.get('videoResolution') for media in video.findall('./Media')}
    label_resolution = {'4k':'4K', '2160':'4K', '1080':'1080p', '1080p':'1080p', '720':'720p', '720p':'720p'}
    def note_for(text, availability):
        if availability == all_ids:
            return text
        labels = {label_resolution.get(resolutions.get(key,'')) for key in availability}
        others = {label_resolution.get(resolutions.get(key,'')) for key in all_ids-availability}
        if len(labels)==1 and None not in labels and labels.isdisjoint(others):
            return f'{text} ({next(iter(labels))})'
        return f'{text} (u některých verzí)'
    audio = {version['media_id'] for version in result['versions'] if version['audio']}
    full = {version['media_id'] for version in result['versions'] if version['full']}
    few = {version['media_id'] for version in result['versions'] if version['few']}
    notes = []
    if audio:
        notes.append(note_for('Český zvuk',audio))
    if full and full == few:
        notes.append(note_for('České titulky (úplné i jen k vybraným pasážím)',full))
    else:
        if full:
            notes.append(note_for('Úplné české titulky',full))
        if few:
            text = 'České titulky jen k vybraným pasážím' if result['few_only'] else 'České titulky k vybraným pasážím'
            notes.append(note_for(text,few))
    return notes
