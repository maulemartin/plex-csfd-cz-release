from http.client import HTTPConnection
from pathlib import Path
from xml.etree import ElementTree as ET
import json, re, subprocess
from tempfile import TemporaryDirectory
import hashlib
import shutil

mkvmerge = shutil.which('mkvmerge')
mkvextract = shutil.which('mkvextract')

def track_attributes(part):
    allowed = ('id', 'index', 'streamType', 'languageTag', 'languageCode', 'language', 'forced',
               'codec', 'title', 'displayTitle', 'key', 'providerTitle', 'sourceKey', 'transient',
               'userID', 'visualImpaired', 'commentary')
    return {
        'part': {name: part.get(name) for name in ('id', 'file', 'duration', 'size', 'exists', 'accessible')},
        'streams': [tuple(stream.get(name) for name in allowed) for stream in part.findall('./Stream')
                    if stream.get('streamType') in ('2','3')],
    }

def signature(video):
    parts = [[track_attributes(part) for part in medium.findall('./Part')]
             for medium in video.findall('./Media')]
    text = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()

def audio_or_sub_cs(stream):
    code = (stream.get('languageTag') or stream.get('languageCode') or '').lower().split('-',1)[0]
    return (stream.get('streamType') in ('2','3') and
            (code in ('cs','ces','cze') or not code and stream.get('language','').casefold() in ('czech','čeština')))

media_roots = {}


def file_path(part, section):
    from plex_video_languages import _resolve_source

    source = _resolve_source(part.get('file', ''), mounts, media_roots.get(section, ()))
    if source.suffix.lower() != '.mkv':
        raise ValueError('Soubor není Matroska.')
    size = part.get('size')
    if size and int(size) != source.stat().st_size:
        raise ValueError('Velikost souboru se liší od velikosti evidované v Plexu.')
    return source


def cue_stats(times, duration):
    points = sorted({point for point in times if 0 <= point <= duration})
    if not points or duration <= 0:
        return None
    return {'count': len(points), 'span_sec': round(points[-1] - points[0]), 'duration_sec': round(duration),
            'segments': len({min(4, int(5 * second / duration)) for second in points})}

def at_time(hour, minute, seconds):
    return int(hour) * 3600 + int(minute) * 60 + float(seconds.replace(',', '.'))

def collect_cues(source, tids, duration):
    if not tids:
        return {}
    with TemporaryDirectory(prefix='plex-cs-stopy-') as tmp:
        targets = {tid: Path(tmp) / str(tid) for tid in tids}
        args = [mkvextract, str(source), 'cues', *(f'{tid}:{file}' for tid,file in targets.items())]
        try:
            result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16)
        except subprocess.TimeoutExpired:
            return {}
        if result.returncode not in (0,1):
            return {}
        return {tid:cue_stats((at_time(*match) for match in
                               re.findall(r'^timestamp=(\d+):(\d+):(\d+(?:\.\d+)?) ', file.read_text(), re.M)), duration)
                for tid,file in targets.items() if file.is_file()}

def sidecar_cues(stream, duration):
    location = stream.get('key','')
    if not re.fullmatch(r'/library/streams/[0-9]+', location) or stream.get('codec') != 'srt':
        return None
    if stream.get('providerTitle') or stream.get('sourceKey') or stream.get('userID') or stream.get('transient') == '1':
        return None
    conn = HTTPConnection('127.0.0.1',32400,timeout=8)
    try:
        conn.request('GET',location,headers={'X-Plex-Token':token})
        response=conn.getresponse()
        if response.status != 200:
            return None
        raw=response.read(1500001)
    finally:
        conn.close()
    if not raw or len(raw)>1500000:
        return None
    text=raw.decode('utf-8-sig','replace') if not raw.startswith((b'\xff\xfe',b'\xfe\xff')) else raw.decode('utf-16','replace')
    number_of_arrows = sum('-->' in line for line in text.splitlines())
    matches=re.findall(r'^\s*(\d+):(\d+):(\d+[.,]\d+)\s+-->\s+\d+:\d+:\d+[.,]\d+',text,re.M)
    if not matches or len(matches) != number_of_arrows:
        return None
    stats=cue_stats((at_time(*match) for match in matches),duration)
    return {'coverage':stats,'forced':stream.get('forced')=='1','complete':True}

def check_part(part, medium, section):
    if part.get('exists') == '0' or part.get('accessible') == '0':
        return {'error':'Plex hlásí nedostupnou část.'}
    streams = [s for s in part.findall('./Stream') if audio_or_sub_cs(s)]
    if not streams:
        return {}
    if not mkvmerge or not mkvextract:
        return {'error':'Chybí nástroje MKVToolNix.'}
    source = file_path(part, section)
    result = subprocess.run([mkvmerge, '-J', str(source)], capture_output=True, check=True, timeout=12)
    description = json.loads(result.stdout)
    metadata = description.get('container', {}).get('properties', {})
    duration = metadata.get('duration',0)/1e9 or int(part.get('duration') or medium.get('duration') or '0')/1e3
    embedded = {str(t['id']):t for t in description.get('tracks',[])}
    matching = {s.get('id'):int(s.get('index')) for s in streams if s.get('streamType')=='3'
                and not s.get('key') and embedded.get(s.get('index'),{}).get('type')=='subtitles'}
    cues = collect_cues(source, set(matching.values()),duration)
    track_evidence={}
    for stream_id,track_id in matching.items():
        coverage = cues.get(track_id)
        properties = embedded[str(track_id)].get('properties',{})
        track_evidence[stream_id]={'track_id':track_id,'coverage':coverage,
                                   'complete':bool(coverage and str(coverage['count'])==properties.get('tag_number_of_frames'))}
    sidecars = {}
    for stream in streams:
        if stream.get('streamType') != '3' or not stream.get('key'):
            continue
        sidecar=sidecar_cues(stream,duration)
        if sidecar is not None:
            sidecars[stream.get('id')]=sidecar
    return {'mkv':{'tracks':list(embedded.values())},'tracks':track_evidence,'sidecars':sidecars}

def scan(row):
    video=ET.fromstring(row['xml'])
    result={}
    for medium in video.findall('./Media'):
        for part in medium.findall('./Part'):
            if not part.get('id'):
                continue
            try:
                result[part.get('id')]=check_part(part, medium, row['section'])
            except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
                result[part.get('id')]={'error':type(error).__name__}
    return {'key':row['key'],'section':row['section'],'identity':signature(video),'parts':result}

