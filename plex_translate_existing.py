"""Translate only explicit source English text already stored in the user's Plex."""

import argparse
import json
from pathlib import Path
from plex_auto import STATE, atomic, read_json, check_translated
from plex_wide_meta import STATEFILE, WidePlex, apply, rating, snapshot
from translator import translate_english

def current_parts(summary,entry):
    first,separator,body=summary.partition('\n\n')
    if first==entry.get('heading') or rating(summary) is not None:
        return first,body if separator else ''
    return '',summary

def run(plex,plan):
    film_book=read_json(STATE/'state.json',{}).get('entries',{})
    others=read_json(STATEFILE,{}).get('entries',{})
    entries={**film_book,**others}
    translated=0
    for target in plan:
        key,section,kind,target_body=(target[field] for field in ('key','section','kind','english'))
        try:
            item=plex.item(key,section,kind)
            if item.get('guid')!=target['internal_guid'] or item.get('title')!=target['title']:
                raise ValueError('Plex mezitím změnil identitu položky.')
            head,body=current_parts(item.get('summary',''),entries.get(key,{}))
            if body!=target_body:
                raise ValueError('Plex už zobrazuje jiný popis.')
            czech=target.get('czech') or translate_english(body)
            if not target.get('czech') and not check_translated(body,czech):
                raise ValueError('Česká věta neprošla kontrolou čísel, délky či jazyka.')
            after=f'{head}\n\n{czech}' if head else czech
            changed=apply(plex,item,snapshot(item,section),after,None)
            translated+=int(changed)
            record={'action':'přeloženo' if changed else 'ověřeno','key':key,'kind':kind,'section':section}
        except (ValueError,TypeError,OSError) as exc:
            record={'action':'přeskočeno','key':key,'kind':kind,'section':section,'reason':str(exc)}
        print(json.dumps(record,ensure_ascii=False),flush=True)
    print(json.dumps({'translated':translated}),flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan',type=Path)
    opt=parser.parse_args()
    run(WidePlex(),json.loads(opt.plan.read_text()))
