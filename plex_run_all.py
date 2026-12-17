"""Run film and other video updates under the service's shared lock."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
from plex_attribution import PROJECT_CREDIT
from plex_csfd_config import load_settings

def main():
    parser=argparse.ArgumentParser(prog='plex-csfd-cz',description=__doc__,epilog=PROJECT_CREDIT)
    parser.add_argument('--about',action='version',version=PROJECT_CREDIT,help='Zobrazí autora původní verze.')
    parser.add_argument('--mode',choices=('watch','evening','weekly'),default='watch')
    parser.add_argument('--apply',action='store_true')
    state=Path(os.environ.get('PLEX_CSFD_STATE','/var/lib/plex-csfd-cz'))
    parser.add_argument('--config',type=Path,default=Path(os.environ.get('PLEX_CSFD_CONFIG',str(state/'config.json'))))
    options=parser.parse_args()
    settings=load_settings(options.config)
    commands=['plex_all_videos.py']
    if any(entry['type']=='movie' for entry in settings.values()):
        commands.insert(0,'plex_auto.py')
    args=['--mode',options.mode,'--config',str(options.config)]
    if options.apply:
        args.append('--apply')
    failed=0
    for filename in commands:
        result=subprocess.run([sys.executable,str(Path(__file__).with_name(filename)),*args],check=False)
        failed=result.returncode or failed
    return failed

if __name__=='__main__':
    raise SystemExit(main())
