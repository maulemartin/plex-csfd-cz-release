"""Validate the frozen public Argos archive and extract inference files only."""

import argparse
import hashlib
import json
from pathlib import Path
from shutil import copyfileobj
from zipfile import ZipFile


ARCHIVE_SHA256 = 'f2f5b93fc5a5aa3aa6bece99e0fa9f80487bb9a2ea4e0c3def58d6a4af37c81f'
PREFIX = 'translate-en_cs-1_9_6/'
MODEL_FILES = {
    'metadata.json': 161,
    'README.md': 390,
    'bpe.model': 341185,
    'model/config.json': 221,
    'model/shared_vocabulary.json': 889801,
    'model/model.bin': 81476277,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    sha = hashlib.sha256()
    with args.archive.open('rb') as raw:
        for chunk in iter(lambda: raw.read(1024 * 1024), b''):
            sha.update(chunk)
        if sha.hexdigest() != ARCHIVE_SHA256:
            raise SystemExit('Archiv modelu neodpovídá ověřenému SHA-256.')
        raw.seek(0)
        with ZipFile(raw) as contents:
            entries = contents.namelist()
            for name, size in MODEL_FILES.items():
                member = PREFIX + name
                if entries.count(member) != 1 or contents.getinfo(member).file_size != size:
                    raise SystemExit(f'Archiv nemá očekávaný soubor {name}.')
            metadata = json.loads(contents.read(PREFIX + 'metadata.json'))
            if (metadata.get('from_code'), metadata.get('to_code'), metadata.get('package_version')) != ('en', 'cs', '1.9.6'):
                raise SystemExit('Archiv neobsahuje očekávaný anglicko-český model.')
            args.destination.mkdir(parents=True, exist_ok=False)
            for name in MODEL_FILES:
                target = args.destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with contents.open(PREFIX + name) as extracted, target.open('xb') as written:
                    copyfileobj(extracted, written, length=1024 * 1024)


if __name__ == '__main__':
    main()
