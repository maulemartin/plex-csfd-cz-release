"""Render one ČSFD badge with the local Plex Transcoder and no artwork storage."""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import tempfile

DOCKER = '/usr/bin/docker'
TRANSCODER = '/usr/lib/plexmediaserver/Plex Transcoder'
SPRITES = Path(__file__).resolve().with_name('score-badges')
MAX_ART_BYTES = 16 * 1024 * 1024
MAX_SPRITE_BYTES = 2 * 1024 * 1024
JPEG_FRAMES = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
FORMATS = {'jpg': 'jpg', 'jpeg': 'jpg', 'image/jpeg': 'jpg', 'png': 'png', 'image/png': 'png'}
ART_KINDS = {'movie', 'show', 'season', 'episode'}


def _png_size(data):
    if (len(data) < 45 or data[:8] != b'\x89PNG\r\n\x1a\n'
            or data[8:16] != b'\x00\x00\x00\x0dIHDR' or not data.endswith(b'IEND\xaeB\x60\x82')):
        raise ValueError('Soubor PNG je neúplný.')
    return struct.unpack('>II', data[16:24])


def _jpg_size(data):
    if not data.startswith(b'\xff\xd8\xff') or data.rfind(b'\xff\xd9') < max(10, len(data) - 65536):
        raise ValueError('Soubor JPEG je neúplný.')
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
        if marker in JPEG_FRAMES and length >= 8:
            height = int.from_bytes(data[offset + 4:offset + 6], 'big')
            width = int.from_bytes(data[offset + 6:offset + 8], 'big')
            return width, height
        offset += length + 1
    raise ValueError('Rozměry souboru JPEG se nepodařilo ověřit.')


def _art_format(art_bytes, art_kind, width, height):
    if not isinstance(art_bytes, bytes) or not art_bytes or len(art_bytes) > MAX_ART_BYTES:
        raise ValueError('Vstupní obrázek je prázdný nebo překračuje velikost.')
    if (type(width) is not int or type(height) is not int or not 1 <= width <= 4000
            or not 1 <= height <= 6000 or width * height > 24_000_000):
        raise ValueError('Vstupní obrázek má neplatné rozměry.')
    if art_bytes.startswith(b'\xff\xd8\xff'):
        fmt, size = 'jpg', _jpg_size(art_bytes)
    else:
        fmt, size = 'png', _png_size(art_bytes)
    if not isinstance(art_kind, str) or (art_kind not in ART_KINDS and FORMATS.get(art_kind) != fmt):
        raise ValueError('Formát vstupu nesouhlasí s údaji o obrázku.')
    if size != (width, height):
        raise ValueError('Rozměry vstupu nesouhlasí s údaji o obrázku.')
    return fmt


def _score_sprite(score):
    if isinstance(score, bool) or not isinstance(score, (str, int, float, Decimal)):
        raise ValueError('Hodnota ČSFD je neplatná.')
    textual_score = str(score)
    if not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,12})?', textual_score):
        raise ValueError('Hodnota ČSFD je neplatná.')
    try:
        tenths = Decimal(textual_score) * 10
    except InvalidOperation:
        raise ValueError('Hodnota ČSFD je neplatná.') from None
    if not tenths.is_finite() or not 0 <= tenths <= 1000 or tenths != tenths.to_integral_value():
        raise ValueError('Hodnota ČSFD není v rozsahu 0 až 100 s nejvýše jednou desetinnou číslicí.')
    path = SPRITES / f'{int(tenths)}.png'
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= MAX_SPRITE_BYTES:
                raise ValueError('Zdroj štítku nemá očekávaný typ nebo velikost.')
            data = stream.read(MAX_SPRITE_BYTES + 1)
    except FileNotFoundError:
        raise ValueError('Pro toto ověřené skóre chybí místní zdroj štítku.') from None
    if len(data) > MAX_SPRITE_BYTES:
        raise ValueError('Zdroj štítku je příliš velký.')
    width, height = _png_size(data)
    if not 16 <= width <= 3000 or not 8 <= height <= 1500 or not 1.5 <= width / height <= 6:
        raise ValueError('Zdroj štítku má neočekávané rozměry.')
    return data, width, height


def _mounted_config(config_mount):
    if isinstance(config_mount, Mapping):
        if config_mount.get('Destination') != '/config' or config_mount.get('RW') is not True:
            raise ValueError('Předaná cesta ke konfiguraci Plexu není zapisovatelná.')
        supplied = config_mount.get('Source')
    else:
        supplied = config_mount
    if not isinstance(supplied, (str, os.PathLike)) or not Path(supplied).is_absolute():
        raise ValueError('Neplatné hostitelské umístění konfigurace Plexu.')
    inspect_format = '{"id":{{json .Id}},"running":{{json .State.Running}},"mounts":{{json .Mounts}}}'
    try:
        inspected = subprocess.run(
            [DOCKER, 'inspect', '--type', 'container', '--format', inspect_format, 'plex'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError('Kontejner Plexu se nepodařilo bezpečně ověřit.') from None
    if inspected.returncode or len(inspected.stdout) > 1024 * 1024:
        raise RuntimeError('Docker nepotvrdil běžící Plex.')
    try:
        info = json.loads(inspected.stdout)
        matching = [item for item in info['mounts'] if item.get('Destination') == '/config']
        container = info['id']
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError('Docker vrátil neplatné údaje o Plexu.') from None
    if (info.get('running') is not True or not isinstance(container, str)
            or not re.fullmatch(r'[0-9a-f]{64}', container) or len(matching) != 1
            or matching[0].get('RW') is not True or matching[0].get('Type') not in {'bind', 'volume'}):
        raise RuntimeError('Běžící Plex nemá ověřené zapisovatelné umístění /config.')
    actual = matching[0].get('Source')
    if not isinstance(actual, str) or not Path(actual).is_absolute():
        raise RuntimeError('Docker nevrátil platné hostitelské umístění /config.')
    host = Path(actual).resolve(strict=True)
    if host == Path('/') or not host.is_dir() or Path(supplied).resolve(strict=True) != host:
        raise ValueError('Předané umístění neodpovídá aktuálnímu umístění /config.')
    return container, host


def _temporary_bytes(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(data)


def _commands(container, stage, fmt, width, height, sprite_width, sprite_height):
    margin = max(4, round(width * 0.033))
    badge_width = min(round(width * 0.31), width - 2 * margin,
                      (height - 2 * margin) * sprite_width // sprite_height)
    if badge_width < 38:
        raise ValueError('Obrázek je příliš malý pro čitelný štítek.')
    graph = (f'[1:v]scale={badge_width}:-1:flags=lanczos[badge];'
             f'[0:v][badge]overlay=x={margin}:y={margin}:format=yuv444[marked]')
    decoder = 'mjpeg' if fmt == 'jpg' else 'png'
    return [
        DOCKER, 'exec', '-i', '--user', '0:0', container,
        '/usr/bin/timeout', '-k', '2s', '25s', TRANSCODER,
        '-hide_banner', '-nostdin', '-loglevel', 'error',
        '-threads', '1', '-f', 'image2pipe', '-framerate', '1', '-c:v', decoder, '-i', 'pipe:0',
        '-threads', '1', '-framerate', '1', '-i', f'{stage}/badge.png',
        '-filter_complex_threads', '1', '-filter_complex', graph,
        '-map', '[marked]', '-map_metadata', '-1', '-an', '-sn', '-dn', '-frames:v', '1', '-r', '1',
        '-threads', '1', '-c:v', 'mjpeg', '-pix_fmt', 'yuvj444p', '-q:v', '2',
        '-fs', str(MAX_ART_BYTES), '-f', 'mjpeg', 'pipe:1',
    ]


def _jpeg_output(output, width, height):
    if not output or len(output) > MAX_ART_BYTES or not output.endswith(b'\xff\xd9'):
        raise ValueError('Vykreslený plakát má neočekávaný typ nebo velikost.')
    if _jpg_size(output) != (width, height):
        raise ValueError('Plex Transcoder změnil rozměry výstupního obrázku.')
    return output


def render(art_bytes, art_kind, width, height, score, config_mount):
    """Return one JPEG with a top-left badge without storing the original artwork."""
    fmt = _art_format(art_bytes, art_kind, width, height)
    sprite, sprite_width, sprite_height = _score_sprite(score)
    container, config = _mounted_config(config_mount)
    with tempfile.TemporaryDirectory(prefix='.plex-csfd-art-', dir=config) as temporary:
        stage = Path(temporary)
        in_container = '/config/' + stage.name
        command = _commands(container, in_container, fmt, width, height, sprite_width, sprite_height)
        _temporary_bytes(stage / 'badge.png', sprite)
        try:
            process = subprocess.run(command, input=art_bytes, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, timeout=30, check=False)
        except subprocess.TimeoutExpired:
            raise RuntimeError('Plex Transcoder překročil čas pro vykreslení jednoho obrázku.') from None
        except OSError:
            raise RuntimeError('Plex Transcoder se nepodařilo spustit.') from None
        if process.returncode:
            raise RuntimeError(f'Plex Transcoder nedokončil vykreslení (kód {process.returncode}).')
        return _jpeg_output(process.stdout, width, height)
