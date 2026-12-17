"""Safely update metadata of Plex movies, shows, seasons and individual videos."""

from pathlib import Path
import json
import re
import time
from urllib.parse import quote,urlencode
from xml.etree import ElementTree as ET

from plex_auto import Plex, STATE, TOP, BANDS, atomic, read_json, compare_rating, labels_for, log
from plex_video_languages import language_signature

TYPES={'movie':1,'show':2,'season':3,'episode':4,'clip':12}
SCORE=re.compile(r'^ČSFD: (100|[1-9]?[0-9])(?:,([0-9]))? %(?:$|(?= · |\n))')
STATEFILE=STATE/'video-state.json'

def rating(text):
    found=SCORE.match(text)
    if found is None:
        return None
    digit=found[2]
    return int(found[1]) if digit is None else float(found[1]+'.'+digit)

def score_result(row):
    if not row:
        return None
    number=str(row.get('score_text') or row.get('score')).replace('.',',')
    return rating(f'ČSFD: {number} %')

def format_score(value):
    return str(int(value)) if int(value)==value else f'{value:.1f}'.replace('.',',')

class WidePlex(Plex):
    def sections(self):
        return {node.get('key'): {'name':node.get('title'),'kind':node.get('type'),
                'roots':[loc.get('path') for loc in node.findall('./Location') if loc.get('path')]}
                for node in self.api('/library/sections').findall('./Directory')
                if node.get('key','').isdecimal() and node.get('type') in ('movie','show','clip')}

    def browse(self,section,kind,name):
        records=[]
        while True:
            page=self.api('/library/sections/'+section+'/all?'+urlencode({
                'type':TYPES[kind],'X-Plex-Container-Start':len(records),'X-Plex-Container-Size':100}))
            if page.get('librarySectionTitle')!=name:
                raise ValueError(f'Identita videotéky {section} se změnila.')
            found=[el for el in page if el.get('type')==kind]
            records.extend(found)
            total=page.get('totalSize')
            if total is not None:
                if len(records)==int(total): return records
                if len(records)>int(total) or not found: raise ValueError('Plex vrátil neúplný seznam.')
            elif len(found)<100:
                return records

    def item(self,key,section,kind):
        if not key.isdecimal() or not section.isdecimal() or kind not in TYPES:
            raise ValueError('Neplatný lokální klíč.')
        reply=self.api(f'/library/metadata/{key}?skipRefresh=1')
        found=[n for n in reply if n.get('type')==kind and n.get('ratingKey')==key]
        if len(found)!=1 or (found[0].get('librarySectionID') or reply.get('librarySectionID'))!=section:
            raise ValueError(f'Položka {key} změnila identitu nebo videotéku.')
        return found[0]

def snapshot(node,section):
    fields=('title','originalTitle','year','originallyAvailableAt','parentRatingKey','grandparentRatingKey','index','parentIndex','type')
    return {**{field:node.get(field) for field in fields}, 'key':node.get('ratingKey'),'section':section,
            'internal_guid':node.get('guid'),'guid':sorted(g.get('id') for g in node.findall('Guid') if g.get('id'))}

def movement(node):
    return [node.get('updatedAt'),node.get('guid'),node.get('title'),node.get('year'),
            [part.get('id') for part in node.findall('./Media/Part')]]

def owned_summary(current,entry):
    first,separated,tail=current.partition('\n\n')
    if first and first==entry.get('heading'):
        return tail if separated else ''
    pending=entry.get('pending')
    if pending and current==pending.get('summary'):
        return tail if separated else ''
    if rating(current) is not None:
        raise ValueError('Položka již má vlastní nebo neidentifikované záhlaví ČSFD.')
    return current

def ordered_labels(node):
    return [tag.get('tag') for tag in node.findall('./Label') if tag.get('tag')]

def apply(plex, current, identity, summary, score, *, initial=False):
    key,section,kind=(identity[field] for field in ('key','section','type'))
    before=current.get('summary','')
    fresh=plex.item(key,section,kind)
    if snapshot(fresh,section)!=identity or fresh.get('summary','')!=before or compare_rating(fresh)!=compare_rating(current):
        raise ValueError('Plex mezitím změnil identitu, popis nebo původní hodnocení.')
    if kind in ('movie','episode','clip') and language_signature(fresh)!=language_signature(current):
        raise ValueError('Plex mezitím změnil jazykové stopy položky.')
    params={'type':TYPES[kind],'id':key}
    old_tags=ordered_labels(fresh)
    want=old_tags
    if score is not None:
        want=[tag for tag in old_tags if tag not in {*BANDS,TOP}] + labels_for(score)
        if set(want)!=set(old_tags):
            removed=set(old_tags)-set(want)
            if removed:
                params['label[].tag.tag-']=','.join(quote(tag,safe='') for tag in sorted(removed))
            params.update({f'label[{i}].tag.tag':tag for i,tag in enumerate(want)})
            params['label.locked']=int(any(f.get('name')=='label' and f.get('locked')=='1' for f in fresh.findall('Field')))
    if before!=summary:
        params.update({'summary.value':summary,'summary.locked':1})
    if len(params)==2:
        return False
    backup=STATE/'backup'/f'{key}.json'
    if not backup.exists():
        backup.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        atomic(backup,{'section':section,'title':fresh.get('title'),'summary':before,
                       'summary_locked':any(f.get('name')=='summary' and f.get('locked')=='1' for f in fresh.findall('Field')),
                       'labels':old_tags})
    plex.api(f'/library/sections/{section}/all?'+urlencode(params),'PUT')
    changed=plex.item(key,section,kind)
    if (snapshot(changed,section)!=identity or changed.get('summary','')!=summary
            or compare_rating(changed)!=compare_rating(fresh) or set(ordered_labels(changed))!=set(want)
            or before!=summary and not any(f.get('locked')=='1' for f in changed.findall("Field[@name='summary']"))):
        raise RuntimeError(f'Plex nepotvrdil přesný výsledek u položky {key}.')
    return True

def merged(body,notes,value):
    prefix=[f'ČSFD: {format_score(value)} %'] if value is not None else []
    header=' · '.join([*prefix,*notes])
    return header,(f'{header}\n\n{body}' if header and body else header or body)

def apply_initial(plex,rows):
    state=read_json(STATEFILE,{'entries':{},'blocked_until':0})
    entries=state['entries']
    now=int(time.time())
    for row in rows:
        identity=row['identity']
        key,section,kind=(identity[field] for field in ('key','section','type'))
        current=plex.item(key,section,kind)
        if snapshot(current,section)!=identity:
            log('přeskočeno',key=key,reason='Identita se od ověření změnila.')
            continue
        entry=entries.get(key,{})
        supplied_score=score_result(row.get('score'))
        stored_score=score_result(entry.get('source'))
        source=row.get('score') or entry.get('source')
        before=current.get('summary','')
        expected=row['before']
        if before!=expected:
            try:
                body=owned_summary(before,entry)
            except ValueError as error:
                log('přeskočeno',key=key,reason=str(error))
                continue
            if row.get('body') is not None and body and not row.get('allow_translation'):
                log('přeskočeno',key=key,reason='Plex už má vlastní popis.')
                continue
        else:
            body=row['original_body']
        if row.get('body') is not None:
            body=row['body']
        notes=row['notes'] if 'notes' in row else entry.get('notes',[])
        if 'media_signature' in row and language_signature(current)!=row['media_signature']:
            log('přeskočeno',key=key,reason='Jazykové stopy se od kontroly změnily.')
            continue
        score=supplied_score if supplied_score is not None else stored_score
        head,after=merged(body,notes,score)
        outcome=apply(plex,current,identity,after,score,initial=True) if before!=after or score is not None else False
        entries[key]={'identity':identity,'heading':head,'notes':notes,'source':source,
                      'scanned_at':now,'signal':movement(plex.item(key,section,kind) if outcome else current),
                      'media_signature':row.get('media_signature',entry.get('media_signature')),
                      'score_at':now if row.get('score') else entry.get('score_at',0)}
        atomic(STATEFILE,state)
        log('upraveno' if outcome else 'ověřeno',key=key,section=section,kind=kind,score=score,
            language=bool(notes),synopsis=row.get('body') is not None)
    if not rows:
        atomic(STATEFILE,state)
