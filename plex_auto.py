"""Update Czech display metadata for movies already imported into Plex."""

import argparse
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode
from xml.etree import ElementTree as ET

from csfd_parse import parse_detail
from csfd_plot_local import primary_plot
from csfd_score import load_public_index, verify_movie
import plex_auto_probe as probe
from plex_auto_notes import notes_for
from plex_auto_collections import sync_collections
from plex_csfd_config import load_settings
from plex_czech_tracks import classify_inventory_row
from review_csfd import identity_rejection, known_imdb, normal_fetch

DAY = 86400
SECTION_NAMES = {}
LIBRARY_SETTINGS = {}
BANDS = ('ČSFD 0–59 %', 'ČSFD 60–69 %', 'ČSFD 70–79 %', 'ČSFD 80–89 %', 'ČSFD 90–100 %')
TOP = 'ČSFD 80 % a víc'
SCORE = re.compile(r'^ČSFD: (100|[1-9]?[0-9]) %(?=$| · |\n)')
STATE = Path(os.environ.get('PLEX_CSFD_STATE', '/var/lib/plex-csfd-cz'))
HOME = Path(__file__).resolve().parent
VALID_GUID = re.compile(r'^(?:imdb://tt[0-9]{7,}|tmdb://[1-9][0-9]*)$')
CZ_CHARS = re.compile(r'[ěščřžýáíéúůťďň]', re.I)
ENGLISH_WORDS = set('the an and that with after who when during her his they their from upon which finds wants becomes through against while must into have has are then before she him as by along was were how its them out only where for more can about there film young one begins herself himself'.split())

def log(action, **info):
    print(json.dumps({'action':action, **info}, ensure_ascii=False), flush=True)

class Plex:
    def __init__(self):
        info = json.loads(subprocess.check_output(
            ['docker','inspect','--type','container','plex'],text=True,timeout=12))[0]
        if not info['State']['Running']:
            raise RuntimeError('Plex není spuštěný.')
        probe.mounts = {m['Destination']:m for m in info['Mounts']}
        config = Path(probe.mounts['/config']['Source'])
        prefs = config / 'Library/Application Support/Plex Media Server/Preferences.xml'
        self.token = ET.parse(prefs).getroot().get('PlexOnlineToken')
        if not self.token:
            raise RuntimeError('Plex nemá místní přihlášení vlastníka.')
        probe.token = self.token
        self.host = os.open('/proc/self/ns/net',os.O_RDONLY)
        self.plex = os.open(f'/proc/{info["State"]["Pid"]}/ns/net',os.O_RDONLY)
        os.setns(self.plex,os.CLONE_NEWNET)

    def api(self,path,method='GET'):
        conn=HTTPConnection('127.0.0.1',32400,timeout=15)
        try:
            conn.request(method,path,headers={'Accept':'application/xml','X-Plex-Token':self.token})
            reply=conn.getresponse()
            raw=reply.read()
            if reply.status not in (200,201,204):
                raise RuntimeError(f'Plex {method} {path.split("?")[0]}: HTTP {reply.status}.')
            return ET.fromstring(raw) if raw else None
        finally:
            conn.close()

    def host_call(self,func,*args):
        os.setns(self.host,os.CLONE_NEWNET)
        try:
            return func(*args)
        finally:
            os.setns(self.plex,os.CLONE_NEWNET)

    def movies(self,section):
        listing=self.api(f'/library/sections/{section}/all?type=1')
        videos=listing.findall('./Video')
        if listing.get('librarySectionTitle')!=SECTION_NAMES[section]:
            raise RuntimeError(f'Knihovna {section} změnila název nebo typ.')
        if listing.get('totalSize') is not None and int(listing.get('totalSize'))!=len(videos):
            raise RuntimeError('Plex vrátil neúplný seznam filmů.')
        return videos

    def movie(self,key,section):
        root=self.api(f'/library/metadata/{key}?skipRefresh=1')
        video=root.find('./Video')
        if (video is None or video.get('ratingKey')!=key or video.get('type')!='movie'
            or (video.get('librarySectionID') or root.get('librarySectionID'))!=section):
            raise RuntimeError(f'Položka {key} změnila identitu nebo knihovnu.')
        return video

def atomic(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', prefix=f'.{path.name}-', delete=False) as stream:
        temp=Path(stream.name)
        try:
            json.dump(value,stream,ensure_ascii=False,separators=(',',':'))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp,path)
            fd=os.open(path.parent,os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)

def read_json(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else default

def movie_id(video):
    return sorted(item.get('id') for item in video.findall('./Guid') if VALID_GUID.fullmatch(item.get('id','')))

def signal(video):
    part_ids=list((part.get('id'),part.get('size'),part.get('file')) for part in video.findall('./Media/Part'))
    values=(video.get('updatedAt'),video.get('guid'),video.get('title'),video.get('year'),part_ids)
    return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode()).hexdigest()

def matched_record(video,section):
    return {'key':video.get('ratingKey'),'title':video.get('title'),'original':video.get('originalTitle'),
            'year':video.get('year'),'section':section,'guid':movie_id(video)}

def credits_for(video):
    return {name:[item.get('tag') for item in video.findall('./'+tag) if item.get('tag')]
            for name,tag in (('directors','Director'),('cast','Role'))}

def split_summary(summary,entry):
    heading,separator,body=summary.partition('\n\n')
    if heading and heading==entry.get('heading'):
        return heading, body if separator else ''
    match=SCORE.fullmatch(heading)
    if match:
        return heading, body if separator else ''
    if summary.startswith('ČSFD:'):
        raise ValueError('Popis filmu už obsahuje vlastní řádek ČSFD.')
    return '',summary

def main_stream(video,entry,probe_languages):
    if not probe_languages or entry.get('media_sig')==probe.signature(video):
        return entry.get('notes',[]), False
    media=video.findall('./Media')
    parts=[part for item in media for part in item.findall('./Part')]
    if not parts or any(part.get('exists')=='0' or part.get('accessible')=='0' for part in parts):
        return entry.get('notes',[]),True
    for part in parts:
        name=part.get('file','')
        if not name:
            return entry.get('notes',[]),True
        if Path(name).suffix.lower()!='.mkv':
            return entry.get('notes',[]),False
        try:
            source=probe.file_path(part)
            if time.time()-source.stat().st_mtime < 180:
                return entry.get('notes',[]),True
        except (OSError,ValueError):
            return entry.get('notes',[]),True
    row={'key':video.get('ratingKey'),'section':entry['section'],'xml':ET.tostring(video,encoding='unicode')}
    result=probe.scan(row)
    if any(part.get('error') for part in result['parts'].values()):
        return entry.get('notes',[]),True
    classified=classify_inventory_row(row,result)
    return notes_for(video,classified),False

def clearly_english(text):
    words=re.findall(r'[^\W\d_]+',text.casefold())
    markers=[word for word in words if word in ENGLISH_WORDS]
    return (35 <= len(text) <= 3600 and len(words)>=12 and len(set(markers))>=4
            and len(markers)/len(words)>=0.18 and len(CZ_CHARS.findall(text)) < 0.035*len(text))

def check_translated(english,czech):
    if not czech or czech==english or not 0.42*len(english) <= len(czech) <= 1.65*len(english):
        return False
    digits=lambda text: sorted(re.sub(r'[^0-9]','',value) for value in re.findall(r'\b\d+(?:[,. ]\d{3})*\b',text))
    return digits(czech)==digits(english) and bool(re.search(r'[ěščřžýůťďň]',czech,re.I)) and not clearly_english(czech)

def compare_rating(video):
    return (
        {key:value for key,value in video.attrib.items() if 'rating' in key.casefold()},
        sorted(tuple(sorted(item.attrib.items())) for item in video.findall('./Rating')),
        sorted(tuple(sorted(item.attrib.items())) for item in video.findall('./Field') if 'rating' in item.get('name','').casefold()),
    )

def labels_for(score):
    band=next(label for upper,label in zip((60,70,80,90,101),BANDS) if score<upper)
    return [band,TOP] if score>=80 else [band]

def change(plex,video,section,text,score,entry):
    key=video.get('ratingKey')
    current_labels=[node.get('tag') for node in video.findall('./Label') if node.get('tag')]
    wanted=list(current_labels)
    if score is not None:
        wanted=[label for label in current_labels if label not in {*BANDS,TOP}] + labels_for(score)
    old_text=video.get('summary','')
    current_lock=any(f.get('name')=='summary' and f.get('locked')=='1' for f in video.findall('./Field'))
    params={'type':1,'id':key}
    if old_text!=text or (text and not current_lock):
        params.update({'summary.value':text,'summary.locked':1})
    if set(current_labels)!=set(wanted):
        lock=any(f.get('name')=='label' and f.get('locked')=='1' for f in video.findall('./Field'))
        removed=set(current_labels)-set(wanted)
        if removed:
            params['label[].tag.tag-']=','.join(quote(tag,safe='') for tag in sorted(removed))
        params.update({f'label[{i}].tag.tag':tag for i,tag in enumerate(wanted)})
        params['label.locked']=int(lock)
    if len(params)==2:
        return False
    actual=plex.movie(key,section)
    if (actual.get('summary','')!=old_text or compare_rating(actual)!=compare_rating(video)
        or probe.signature(actual)!=probe.signature(video)
        or {tag.get('tag') for tag in actual.findall('./Label')}!=set(current_labels)):
        raise ValueError('Plex změnil popis, hodnocení, štítky nebo stopy mezi kontrolou a zápisem.')
    history=STATE/'backup'
    history.mkdir(mode=0o700,exist_ok=True)
    backup=history/f'{key}.json'
    if not backup.exists():
        atomic(backup,{'section':section,'title':video.get('title'),'summary':old_text,
                       'summary_locked':current_lock,'labels':current_labels})
    plex.api(f'/library/sections/{section}/all?'+urlencode(params),'PUT')
    updated=plex.movie(key,section)
    if (updated.get('summary','')!=text or compare_rating(updated)!=compare_rating(video)
        or {tag.get('tag') for tag in updated.findall('./Label')}!=set(wanted)
        or text and not any(f.get('name')=='summary' and f.get('locked')=='1' for f in updated.findall('./Field'))):
        raise RuntimeError(f'Plex nepotvrdil přesný výsledek zápisu u filmu {key}.')
    return True

def seed_state(plex,listings):
    seed=read_json(STATE/'seed-csfd.json',{})
    entries={}
    for section,movies in listings.items():
        for listing in movies:
            key=listing.get('ratingKey')
            entry=seed.get(key)
            if entry is None or entry.get('section')!=section:
                continue
            video=plex.movie(key,section)
            if entry.get('guid')!=movie_id(video) or entry.get('summary','')!=video.get('summary',''):
                continue
            for field in ('summary',):
                entry.pop(field,None)
            entry['signal']=signal(listing)
            entry['scanned_at']=int(time.time())
            entries[key]=entry
    return {'entries':entries,'blocked_until':0,'pending_collections':False}

def same_title_match(source,record):
    return (str(source.get('csfd','')).isdigit() and source.get('guid') and source['guid']==record['guid']
            and source.get('section')==record['section'])

class ScoreLookup:
    def __init__(self,plex,enabled,blocked_until):
        self.plex=plex
        self.enabled=enabled and blocked_until<=time.time()
        self.blocked_until=blocked_until
        self.index=None
        self.last=0.0
        self.raw=None

    def fetch(self,csfd):
        time.sleep(max(0, self.last + 2.0 - time.monotonic()))
        try:
            self.raw=self.plex.host_call(normal_fetch,csfd)
            return self.raw
        finally:
            self.last=time.monotonic()

    def rating(self,record,credits,source):
        if not self.enabled:
            return None,None
        self.raw=None
        try:
            if same_title_match(source,record):
                csfd=str(source['csfd'])
                raw,url=self.fetch(csfd)
                detail=parse_detail(raw,csfd)
                info={**record,'csfd':csfd}
                error=identity_rejection(info,detail,credits,known_imdb(info))
                if error:
                    log('zdroj přeskočen',key=record['key'],reason=error)
                    return None,None
                verified={**info,'score':detail['score'],'url':url,'outcome':'ověřeno'}
            else:
                if self.index is None:
                    self.index=load_public_index(STATE/'public-wikidata.csv')
                verified=verify_movie(record,credits,self.index,fetch=self.fetch)
            if verified.get('outcome')!='ověřeno' or type(verified.get('score')) is not int:
                return None,None
            try:
                plot=primary_plot(self.raw[0],verified['csfd']) if self.raw else None
            except (ValueError,TypeError):
                plot=None
            return verified,plot.get('text') if plot else None
        except PermissionError:
            self.blocked_until=int(time.time())+DAY
            self.enabled=False
            log('zdroj pozastaven',hours=24)
            return None,None
        except (ValueError,TypeError,subprocess.TimeoutExpired) as error:
            log('zdroj přeskočen',key=record['key'],reason=type(error).__name__)
            return None,None

def refreshed(new_result,source):
    if new_result:
        return {key:new_result[key] for key in ('key','section','title','csfd','score','url','guid')}
    return source

def check_file_source(state,now):
    path=STATE/'public-wikidata.csv'
    if path.exists() and now-path.stat().st_mtime < 30*DAY:
        return
    helper=HOME/'refresh-index.py'
    if helper.is_file():
        subprocess.run([sys.executable,str(helper)],check=False,timeout=240)

def process(args):
    plex=Plex()
    listings={section:plex.movies(section) for section in SECTION_NAMES}
    state_file=STATE/'state.json'
    if state_file.exists():
        state=read_json(state_file,{})
    else:
        state=seed_state(plex,listings)
    if args.seed:
        if state_file.exists():
            log('výchozí stav už existuje',entries=len(state['entries']))
        elif args.apply:
            atomic(state_file,state)
            log('výchozí stav uložen',entries=len(state['entries']))
        else:
            log('výchozí stav předběžně ověřen',entries=len(state['entries']))
        return
    now=int(time.time())
    if args.apply and args.mode=='weekly' and not args.key and state.get('blocked_until',0)<=now:
        try:
            plex.host_call(check_file_source,state,now)
        except (OSError,subprocess.TimeoutExpired) as error:
            log('katalog zůstává z minulé kontroly',reason=type(error).__name__)
    entries=state['entries']
    lookup=ScoreLookup(plex,args.apply,state.get('blocked_until',0))
    scheduled=[]
    present=set()
    for section,movies in listings.items():
        for listing in movies:
            key=listing.get('ratingKey','')
            if not key.isdecimal():
                raise RuntimeError('Plex v seznamu vrátil neplatný klíč.')
            present.add(key)
            entry=entries.get(key, {})
            updated=entry.get('signal')!=signal(listing)
            retry=args.mode!='watch' and entry.get('retry_at',now+DAY)<=now
            weekly=args.mode=='weekly' and section in SECTION_NAMES and entry.get('score_at',0)<=now-6*DAY
            media_at=entry.get('media_retry_at',0)
            media_due=bool(media_at and media_at<=now)
            due=(not entry or updated or retry or weekly or media_due or entry.get('pending')) and media_at<=now
            if (args.key and key==args.key) or (not args.key and due):
                scheduled.append((section,key,listing,entry,updated or not entry or media_due,retry,weekly))
    if args.key and args.key not in present:
        raise RuntimeError('Vybraný film nebyl v nastavených knihovnách nalezen.')
    limit={'watch':12,'evening':36,'weekly':500}[args.mode]
    log('kontrola',mode=args.mode,apply=args.apply,listed=len(present),due=len(scheduled),limit=limit)
    if not args.apply:
        return
    count=0
    for section,key,listing,entry,updated,retry,weekly in scheduled[:limit]:
        video=plex.movie(key,section)
        record=matched_record(video,section)
        if entry and (entry.get('section')!=section or entry.get('guid')!=record['guid']
                      or entry.get('internal_guid') not in (None,video.get('guid'))):
            log('nová identita po změně Plexu',key=key)
            entry={}
            updated=True
        entry={**entry,'guid':record['guid'],'section':section,'internal_guid':video.get('guid')}
        pending=entry.pop('pending',None)
        if pending and video.get('summary','')==pending['text']:
            entry.update(pending['entry'])
            state['pending_collections']=True
        source=entry.get('source') or {}
        weekly_lookup=bool(weekly and (not source or same_title_match(source,record)))
        attempt_score=bool(args.key or not source or weekly_lookup or retry and entry.get('retry_score'))
        evidence,waiting_media=main_stream(video,entry,updated or retry or bool(args.key))
        if waiting_media and updated:
            entries[key]={**entry,'media_retry_at':now+600,'signal':signal(listing)}
            continue
        old_text=video.get('summary','')
        try:
            _,body=split_summary(old_text,entry)
        except ValueError as error:
            log('přeskočeno',key=key,reason=str(error))
            entries[key]={**entry,'signal':signal(listing),'retry_at':now+7*DAY,'score_at':now}
            continue
        verified,public_plot=lookup.rating(record,credits_for(video),source) if attempt_score else (None,None)
        if state.get('blocked_until') != lookup.blocked_until:
            state['blocked_until']=lookup.blocked_until
            atomic(state_file,state)
        latest=refreshed(verified,source)
        score=latest.get('score')
        translated=False
        if clearly_english(body):
            try:
                from translator import translate_english
                czech=translate_english(body)
                if check_translated(body,czech):
                    body=czech
                    translated=True
            except (ImportError,RuntimeError,ValueError,OSError) as error:
                log('překlad odložen',key=key,reason=type(error).__name__)
        heading=' · '.join(([f'ČSFD: {score} %'] if score is not None else [])+evidence)
        text=f'{heading}\n\n{body}' if heading and body else heading or body
        next_entry={**entry,'heading':heading,'signal':signal(listing),'source':latest,'notes':evidence,
                    'media_retry_at':0,'media_sig':probe.signature(video) if not waiting_media else entry.get('media_sig'),
                    'scanned_at':now,'score_at':now if verified else entry.get('score_at',0),
                    'retry_score':bool(attempt_score and verified is None),
                    'retry_at':now+DAY if waiting_media or attempt_score and verified is None else now+45*DAY}
        if heading or translated or (entry.get('heading') and old_text!=text):
            entries[key]={**entry,'pending':{'text':text,'entry':next_entry}}
            atomic(state_file,state)
            try:
                changed=change(plex,video,section,text,score,entry)
            except ValueError as error:
                log('změna odložena',key=key,reason=str(error))
                continue
        else:
            changed=False
        if verified or (changed and score is not None):
            state['pending_collections']=True
        entries[key]=next_entry
        state['blocked_until']=lookup.blocked_until
        atomic(state_file,state)
        count+=int(changed)
        if changed:
            log('upraveno',key=key,section=section,csfd=score,translated=translated)
    if state.get('pending_collections'):
        fresh={section:plex.movies(section) for section in SECTION_NAMES}
        members=[]
        for section,movies in fresh.items():
            for movie in movies:
                key=movie.get('ratingKey')
                source=entries.get(key,{}).get('source') or {}
                phrase=SCORE.match(movie.get('summary','').partition('\n\n')[0])
                if source.get('section')==section and phrase and int(phrase.group(1))==source.get('score'):
                    members.append({'key':key,'section':section,'title':movie.get('title'),'score':source['score']})
        if members:
            results = sync_collections(
                plex.api, members, apply=True,
                ranking_titles={key: row['ranking_title'] for key, row in LIBRARY_SETTINGS.items()
                                if 'ranking_title' in row},
                sorted_ids={key: row['sorted_collection_id'] for key, row in LIBRARY_SETTINGS.items()
                            if 'sorted_collection_id' in row},
                smart_ids={key: row['smart_collection_id'] for key, row in LIBRARY_SETTINGS.items()
                           if 'smart_collection_id' in row},
            )
            log('kolekce ověřeny',results=results)
        state['pending_collections']=False
    atomic(state_file,state)
    log('kontrola skončila',changed=count,processed=min(len(scheduled),limit))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=('watch','evening','weekly'),default='watch')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--seed',action='store_true')
    parser.add_argument('--key')
    parser.add_argument('--config', type=Path,
                        default=Path(os.environ.get('PLEX_CSFD_CONFIG', str(STATE / 'config.json'))))
    args=parser.parse_args()
    if args.key and not re.fullmatch(r'[1-9][0-9]*',args.key):
        parser.error('Neplatný klíč Plexu.')
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError) as error:
        parser.error(f'Místní konfiguraci se nepodařilo načíst: {error}')
    LIBRARY_SETTINGS.update(settings)
    SECTION_NAMES.update({key: value['name'] for key, value in settings.items() if value['type'] == 'movie'})
    if not SECTION_NAMES:
        parser.error('Konfigurace musí obsahovat alespoň jednu filmovou knihovnu.')
    probe.media_roots.update({key: value['media_roots'] for key, value in settings.items()})
    STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    process(args)

if __name__=='__main__':
    main()
