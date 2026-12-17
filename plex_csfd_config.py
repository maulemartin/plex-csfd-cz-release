"""Read the local Plex library and mount configuration."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re

SECTION = re.compile(r"[1-9][0-9]*")
LIBRARY_TYPES = {"movie", "show", "clip"}
FIELDS = {"id", "name", "type", "media_roots", "ranking_title", "sorted_collection_id", "smart_collection_id"}


def approved_media_root(value):
    if not isinstance(value, str) or "\0" in value or "//" in value:
        raise ValueError("Kořen médií musí být jedna absolutní cesta uvnitř kontejneru.")
    path = PurePosixPath(value)
    if not path.is_absolute() or path == PurePosixPath("/") or ".." in path.parts or path.parts[1] == "config":
        raise ValueError("Kořen médií nesmí pokrývat celý kontejner ani konfiguraci Plexu.")
    return path.as_posix()


def load_settings(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"libraries"} or not isinstance(data["libraries"], list):
        raise ValueError("Konfigurace musí obsahovat seznam libraries.")
    libraries = {}
    for entry in data["libraries"]:
        if not isinstance(entry, dict) or entry.keys() - FIELDS:
            raise ValueError("Neznámé položky v nastavení knihovny.")
        key, name, kind = (entry.get(field) for field in ("id", "name", "type"))
        if (not isinstance(key, str) or not SECTION.fullmatch(key) or key in libraries
                or not isinstance(name, str) or not name.strip()
                or not isinstance(kind, str) or kind not in LIBRARY_TYPES):
            raise ValueError("Každá knihovna musí mít jedinečné ID, název a podporovaný typ.")
        raw_roots = entry.get("media_roots", [])
        if not isinstance(raw_roots, list):
            raise ValueError("media_roots musí být seznam cest.")
        roots = tuple(dict.fromkeys(approved_media_root(root) for root in raw_roots))
        saved = {"name": name, "type": kind, "media_roots": roots}
        if "ranking_title" in entry:
            title = entry["ranking_title"]
            if not isinstance(title, str) or not title.strip():
                raise ValueError("Neplatný název žebříčku.")
            saved["ranking_title"] = title
        for field in ("sorted_collection_id", "smart_collection_id"):
            if field in entry:
                value = entry[field]
                if not isinstance(value, str) or not SECTION.fullmatch(value):
                    raise ValueError("ID kolekce musí být číselný řetězec.")
                saved[field] = value
        libraries[key] = saved
    return libraries
