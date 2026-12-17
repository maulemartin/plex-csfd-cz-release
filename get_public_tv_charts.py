"""Download a fixed generic public ČSFD TV chart sample, with no Plex inputs."""

import base64
import codecs
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode


for year, page in ((2026, 1), (2026, 2), (2024, 1)):
    path = Path(f'public-tv-chart-{year}-{page}.html')
    if path.exists():
        continue
    time.sleep(3.0)
    selection = {'type': 3, 'country_id': None, 'genre': [], 'year_from': year,
                 'year_to': year, 'actor': [], 'director': []}
    query = codecs.encode(base64.b64encode(json.dumps(selection,separators=(',',':')).encode()).decode(),'rot_13')
    url = 'https://www.csfd.cz/zebricky/vlastni-vyber/?' + urlencode({'page': page, 'filter': query})
    result = subprocess.run(['curl','-q','-sSL','--max-time','12','--connect-timeout','4','--max-redirs','2',
        '--max-filesize','2000000','--proto','=https','--proto-redir','=https','-w','\n%{http_code}',url], capture_output=True)
    body, sep, status = result.stdout.rpartition(b'\n')
    markers = (b'making sure you',b'<title>oh noes!', b'cf-chl-', b'anubis_challenge',b'<title>access denied')
    if not sep or result.returncode or status != b'200' or any(x in body[:16000].lower() for x in markers):
        raise SystemExit(f'ČSFD {year}/{page} HTTP {status.decode(errors="replace")}, končím.')
    if body.count(f'value="{year}" selected'.encode()) != 2 or b'<option value="3" selected>seri' not in body:
        raise SystemExit(f'ČSFD neposkytla požadovaný ročníkový žebříček seriálů {year}/{page}.')
    path.write_bytes(body)
    print(f'Veřejný žebříček uložen {year}/{page}.',flush=True)
