"""Scheduled discovery, score refresh and artwork for all configured Plex video sections."""

from collections import defaultdict
import argparse
import fcntl
import json
import os
from pathlib import Path
import time
from xml.etree import ElementTree as ET

from collect_csfd_tv import collect
from csfd_plot_local import selected_synopsis, wants_synopsis
from csfd_score import load_public_index, verify_movie
from csfd_tv import PublicFetcher, load_tv_index
from plex_auto import STATE, DAY, atomic, credits_for, log, read_json
from plex_csfd_config import load_settings
import plex_auto_probe as tools
from plex_poster_jobs import run_posters
from plex_tv_collections import sync_tv_collections
from plex_video_languages import classify_video_row, collect_video_evidence, language_signature
from plex_wide_meta import STATEFILE, WidePlex, apply, merged, movement, owned_summary, rating, score_result, snapshot

SHARED_STATE=STATE/'state.json'

def inventory(plex, settings):
    all_items={}
    for section,library in plex.sections().items():
        if section not in settings:
            continue
        config=settings[section]
        if library['name']!=config['name'] or library['kind']!=config['type']:
            raise ValueError(f'Konfigurovaná videotéka {section} změnila název nebo typ.')
        library={**library,'roots':config['media_roots']}
        kinds={'show':('show','season','episode'),'movie':('movie',),'clip':('clip',)}[library['kind']]
        for kind in kinds:
            for node in plex.browse(section,kind,library['name']):
                key=node.get('ratingKey','')
                if not key.isdecimal() or key in all_items:
                    raise RuntimeError('Plex vrátil neplatnou nebo duplicitní položku.')
                all_items[key]=(section,kind,node,library['roots'])
    return all_items

def schedule(items,entries,film_keys,mode,now):
    selected=[]
    for key,(section,kind,node,roots) in items.items():
        if section in film_keys: continue
        entry=entries.get(key,{})
        changed=entry.get('signal')!=movement(node)
        needs_retry=mode!='watch' and entry.get('retry_at',now+DAY)<=now
        weekly=mode=='weekly' and kind in ('movie','show','episode') and entry.get('score_at',0)<=now-6*DAY
        if entry.get('pending') or changed or needs_retry or weekly:
            selected.append((key,changed,weekly))
    limit={'watch':24,'evening':64,'weekly':900}[mode]
    return selected[:limit]

def live_node(plex,items,key,cache):
    if key not in cache:
        section,kind,_,roots=items[key]
        cache[key]=plex.item(key,section,kind)
    return cache[key]

def media_row(node,section,roots):
    return {'key':node.get('ratingKey'),'section':section,'xml':ET.tostring(node,encoding='unicode'),'roots':roots}

def tv_row(node,section):
    row=snapshot(node,section)
    if row['type']=='show':
        row['credits']=credits_for(node)
    return row

def tv_lookup(plex,items,selection,cache,state,mode,now):
    groups=defaultdict(list)
    movies=[]
    synopses={}
    for key,_,weekly in selection:
        section,kind,node,roots=items[key]
        if kind not in ('movie','show','episode'): continue
        entry=state['entries'].get(key,{})
        real=live_node(plex,items,key,cache)
        row=tv_row(real,section)
        if entry.get('identity',{}).get('internal_guid')!=row['internal_guid'] or entry.get('identity',{}).get('guid')!=row['guid']:
            entry={}
        try:
            needs_synopsis=wants_synopsis(owned_summary(real.get('summary',''),entry))
        except ValueError:
            needs_synopsis=False
        if entry.get('source') and not weekly and not needs_synopsis:
            continue
        if needs_synopsis:
            synopses[key]=None
        if kind=='show':
            groups.setdefault(key,[])
        elif kind=='episode' and row.get('grandparentRatingKey') in items:
            groups[row['grandparentRatingKey']].append(row)
        elif kind=='movie' and row['guid']:
            movies.append((row,credits_for(real)))
    if not groups and not movies:
        return {},set(),{}
    ids=STATE/'public-tv-wikidata.csv'
    base=STATE/'public-wikidata.csv'
    ratings={}
    checked=set()
    fetch=PublicFetcher(interval=2.1)
    try:
        if groups and ids.exists():
            index=load_tv_index(ids,base if base.is_file() else None)
            chart_path=STATE/'tv-chart-candidates.jsonl'
            charts={}
            if chart_path.is_file():
                for line in chart_path.read_text().splitlines():
                    row=json.loads(line)
                    charts[row['key']]=row
            parents={key:tv_row(live_node(plex,items,key,cache),items[key][0]) for key in groups}
            for key,episode_rows in groups.items():
                parent=parents[key]
                if key in charts and sorted(charts[key].get('guid',()))!=parent['guid']:
                    charts.pop(key)
                for episode in episode_rows:
                    if (episode.get('originalTitle') or '').casefold() in {
                            (parent.get('title') or '').casefold(),(parent.get('originalTitle') or '').casefold()}:
                        episode['originalTitle']=None
            results=collect(parents,groups,index,fetch=lambda url:plex.host_call(fetch,url),
                            detail_budget=24 if mode=='weekly' else 8,charts=charts,synopses=synopses,
                            synopsis_budget={'watch':4,'evening':8,'weekly':12}[mode])
            for row in results:
                checked.add(row['key'])
                if row.get('outcome')=='ověřeno' and score_result(row) is not None:
                    ratings[row['key']]=row
        if movies:
            index=load_public_index(base)
            from review_csfd import normal_fetch
            for row,credits in movies:
                now_check=time.monotonic()
                if now_check<fetch.next_request:
                    time.sleep(fetch.next_request-now_check)
                try:
                    result=verify_movie(row,credits,index,fetch=lambda csfd:plex.host_call(normal_fetch,csfd),
                                        include_synopsis=row['key'] in synopses)
                finally:
                    fetch.next_request=time.monotonic()+2.1
                checked.add(row['key'])
                if result.get('outcome')=='ověřeno':
                    if plot:=result.pop('synopsis',None):
                        synopses[row['key']]=plot
                    if score_result(result) is not None:
                        ratings[row['key']]=result
    except PermissionError:
        state['blocked_until']=now+DAY
        shared=read_json(SHARED_STATE,{})
        if shared:
            shared['blocked_until']=max(shared.get('blocked_until',0),now+DAY)
            atomic(SHARED_STATE,shared)
        atomic(STATEFILE,state)
        log('zdroj přihlásil omezení',hours=24)
    return ratings,checked,synopses

def classify(plex,node,section,roots,entry):
    if node.get('type') not in ('movie','episode','clip'):
        return [],None,True
    signature=language_signature(node)
    if signature==entry.get('media_signature'):
        return entry.get('notes',[]),signature,True
    row=media_row(node,section,roots)
    evidence=collect_video_evidence(row,tools.mounts,tools=tools,media_roots=roots)
    result=classify_video_row(row,evidence)
    notes=result['notes']
    if not result['analysis_complete'] and entry.get('notes'):
        notes=list(dict.fromkeys([*entry['notes'],*notes]))
    return notes,signature if result['analysis_complete'] else None,result['analysis_complete']

def run_extra(plex,items,selection,state,mode,now):
    entries=state['entries']
    cache={}
    shared=read_json(SHARED_STATE,{})
    enabled=max(shared.get('blocked_until',0),state.get('blocked_until',0))<=now
    ratings,verified_keys,synopses=tv_lookup(plex,items,selection,cache,state,mode,now) if enabled else ({},set(),{})
    for key,_,_ in selection:
        section,kind,quick,roots=items[key]
        node=live_node(plex,items,key,cache)
        identity=snapshot(node,section)
        old=entries.get(key,{})
        if old.get('identity',{}).get('internal_guid')!=identity['internal_guid'] or old.get('identity',{}).get('guid')!=identity['guid']:
            old={}
        previous=node.get('summary','')
        try:
            body=owned_summary(previous,old)
            notes,signature,confidence=classify(plex,node,section,roots,old)
        except (ValueError,OSError) as exc:
            log('přeskočeno',key=key,reason=str(exc))
            continue
        next_source=ratings.get(key) or old.get('source')
        next_score=score_result(next_source)
        new_body=selected_synopsis(body,synopses.get(key))
        synopsis_changed=new_body!=body
        heading,summary=merged(new_body,notes,next_score)
        next_entry={'identity':identity,'heading':heading,'notes':notes,'media_signature':signature,
                    'signal':movement(quick),'source':next_source,'score_at':now if key in ratings else old.get('score_at',0),
                    'retry_at':now+DAY*(1 if not confidence or not next_source or key in verified_keys and key not in ratings else 30)}
        if previous!=summary or next_score is not None:
            entries[key]={**old,'identity':identity,'pending':{'summary':summary}}
            atomic(STATEFILE,state)
            try:
                changed=apply(plex,node,identity,summary,next_score)
            except ValueError as exc:
                log('odloženo',key=key,reason=str(exc))
                continue
            if changed:
                next_entry['signal']=movement(plex.item(key,section,kind))
                if next_score is not None:
                    state['collections_pending']=True
                log('upraveno',key=key,kind=kind,score=next_score,synopsis_csfd=synopsis_changed)
        entries[key]=next_entry
        atomic(STATEFILE,state)
    if state.get('collections_pending'):
        rows=[entry['source'] for entry in entries.values() if entry.get('source')
              and entry.get('identity',{}).get('key') in items and entry['identity']['type'] in ('show','episode')]
        from plex_tv_collections import sync_tv_collections
        known={tuple(k.split(':')):v for k,v in state.get('collection_ids',{}).items()}
        result=sync_tv_collections(plex.api,rows,apply=True,include_episodes=True,known_ids=known) if rows else []
        persist_collections(state,result)
        state['collections_pending']=False
        atomic(STATEFILE,state)
        log('seriálové kolekce ověřeny',results=result)

def persist_collections(state,rows):
    ids=state.setdefault('collection_ids',{})
    for row in rows:
        section=row.get('section')
        kind=row.get('type')
        if section and kind and row.get('sorted_id'):
            ids[f'{section}:{kind}']=row['sorted_id']
        if section and kind=='show' and row.get('smart_id'):
            ids[f'{section}:smart_show']=row['smart_id']

def poster_rows(plex,items,state,film_state):
    rows=[]
    entries={**film_state.get('entries',{}),**state['entries']}
    for key,(section,kind,node,_) in items.items():
        source=entries.get(key,{}).get('source')
        score=score_result(source)
        if score is None or rating(node.get('summary',''))!=score:
            continue
        rows.append({'key':key,'section':section,'type':kind,'score':score,'thumb':node.get('thumb'),
                     'title':node.get('title'),'internal_guid':node.get('guid'),'verified_match':True})
    return rows

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=('watch','evening','weekly'),default='watch')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--config',type=Path,default=Path(os.environ.get('PLEX_CSFD_CONFIG', str(STATE/'config.json'))))
    args=parser.parse_args()
    settings=load_settings(args.config)
    plex=WidePlex()
    state=read_json(STATEFILE,{'entries':{},'blocked_until':0})
    film=read_json(SHARED_STATE,{})
    items=inventory(plex,settings)
    now=int(time.time())
    selected=schedule(items,state['entries'],{k for k,v in settings.items() if v['type']=='movie'},args.mode,now)
    log('rozšířený rozsah Plexu',mode=args.mode,apply=args.apply,
        libraries=len(settings),items=len(items),extra_due=len(selected))
    if args.apply:
        run_extra(plex,items,selected,state,args.mode,now)
        # Re-read tags and artwork if this cycle changed a field.
        current=inventory(plex,settings) if selected else items
        with open(STATE/'art.lock','a') as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                log('plakáty zpracovává jiný běh')
            else:
                counts=run_posters(plex,poster_rows(plex,current,state,read_json(SHARED_STATE,film)),
                                   {'watch':12,'evening':50,'weekly':260}[args.mode],apply=True)
                log('plakáty',**counts)

if __name__=='__main__':
    main()
