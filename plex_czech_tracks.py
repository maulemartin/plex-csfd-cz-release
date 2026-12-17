"""Classify available Czech audio and subtitles from saved Plex track metadata."""

from __future__ import annotations

import hashlib
import json
from math import ceil, isfinite
import re
import unicodedata
from xml.etree import ElementTree as ET


_CZ = {"cs", "ces", "cze"}
_NO_LANGUAGE = {"und", "mul", "zxx"}
_RESTRICTED_SUBTITLE = re.compile(r"\b(?:forced|signs(?: and songs)?|vynucen\w*|n[aá]pisy|vybran\w* pas[aá][žz]\w*)\b")
_SPECIAL_AUDIO = re.compile(r"\b(?:commentary|koment[aá][řr]\w*|audio description|descriptive audio|audio description track|audiopopis)\b")
_FEW_LABEL = "CZ titulky jen k vybraným pasážím"


def _flag(value):
    value = str(value).strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    return None


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _language_codes(values):
    return {
        value.strip().lower().replace("_", "-").split("-", 1)[0]
        for value in values if isinstance(value, str) and value.strip()
    } - _NO_LANGUAGE


def _czech(codes):
    if codes & _CZ:
        return True if codes <= _CZ else None
    return False if codes else None


def _plex_czech(stream):
    codes = _language_codes([stream.get("languageTag"), stream.get("languageCode")])
    if codes:
        return _czech(codes)
    return True if (stream.get("language") or "").strip().casefold() in {"czech", "čeština"} else None


def _track_name(stream, props):
    text = " ".join(filter(None, (
        stream.get("title"), stream.get("displayTitle"), stream.get("extendedDisplayTitle"), props.get("track_name"),
    )))
    return unicodedata.normalize("NFC", text).casefold().replace("&", " and ")


def subtitle_coverage(timestamps, duration, *, complete=False):
    """Summarize subtitle starts in seconds. A Cues index is not a complete list."""
    movie_length = _number(duration)
    if movie_length is None or movie_length <= 0:
        return None
    valid = set()
    for timestamp in timestamps:
        second = _number(timestamp)
        if second is not None and 0 <= second <= movie_length:
            valid.add(second)
    if not valid:
        return None
    return {
        "count": len(valid),
        "duration_sec": movie_length,
        "span_sec": max(valid) - min(valid),
        "segments": len({min(4, int(5 * second / movie_length)) for second in valid}),
        "complete": complete,
    }


def _coverage_kind(coverage):
    if not isinstance(coverage, dict):
        return None
    count = _number(coverage.get("count"))
    duration = _number(coverage.get("duration_sec"))
    span = _number(coverage.get("span_sec"))
    segments = _number(coverage.get("segments"))
    if None in (count, duration, span, segments) or not (0 <= span <= duration and duration > 0):
        return None
    if segments == 5 and count >= min(100, max(30, ceil(duration / 22.5))) and span >= 0.75 * duration:
        return "full"
    if coverage.get("complete") is True and duration >= 180 and 1 <= count <= min(35, max(10, duration / 90)):
        if segments <= 2 and span <= 0.4 * duration:
            return "few"
    return None


def _external(stream):
    return stream.get("streamType") == "3" and stream.get("index") is None and bool(stream.get("key"))


def _private_or_transient(stream):
    return (
        _flag(stream.get("transient")) is True
        or bool(stream.get("providerTitle") or stream.get("sourceKey"))
        or (stream.get("userID") or "0") != "0"
    )


def _coverage(evidence):
    summary = evidence.get("coverage")
    if isinstance(summary, dict) and evidence.get("complete") is True:
        return {**summary, "complete": True}
    return summary


def _matched_track(stream, evidence, require_source):
    """Return source properties and timings, or None for a mismatch."""
    stream_id = stream.get("id", "")
    if _external(stream):
        sidecar = evidence.get("sidecars", {}).get(stream_id, {})
        if require_source and not sidecar:
            return None
        if _czech(_language_codes([sidecar.get("language")])) is False:
            return None
        return sidecar, _coverage(sidecar)

    evidence_for_stream = evidence.get("tracks", {}).get(stream_id, {})
    track_id = evidence_for_stream.get("track_id", stream.get("index"))
    coverage = _coverage(evidence_for_stream)
    mkv = evidence.get("mkv")
    if mkv is None:
        return None if require_source else ({}, coverage)
    tracks = mkv.get("tracks", [])
    candidates = [track for track in tracks if track_id is not None and str(track.get("id")) == str(track_id)]
    if len(candidates) != 1:
        return None
    track, = candidates
    props = track.get("properties", {})
    expected_type = "audio" if stream.get("streamType") == "2" else "subtitles"
    if track.get("type") != expected_type or _flag(props.get("enabled_track")) is False:
        return None
    if _czech(_language_codes([props.get("language"), props.get("language_ietf")])) is not True:
        return None
    return props, coverage


def _is_main_audio(stream, props, name):
    flags = (stream.get("visualImpaired"), stream.get("commentary"), props.get("flag_visual_impaired"), props.get("flag_commentary"))
    return not any(_flag(value) is True for value in flags) and not _SPECIAL_AUDIO.search(name)


def _subtitle_kind(stream, props, coverage, name):
    flags = {_flag(value) for value in (stream.get("forced"), props.get("forced"), props.get("forced_track"))} - {None}
    timing = _coverage_kind(coverage)
    restricted = bool(_RESTRICTED_SUBTITLE.search(name))
    if timing == "full":
        return None if True in flags or restricted else "full"
    if timing == "few" or flags == {True}:
        return "few"
    return None


def classify_part(part, evidence=None, *, require_source=False):
    """Classify only streams Plex actually exposes for this exact part."""
    evidence = evidence or {}
    streams = part.findall("./Stream")
    readable = not evidence.get("error") and not any(_flag(part.get(name)) is False for name in ("accessible", "exists"))
    complete = readable and any(stream.get("streamType") in {"1", "2"} for stream in streams)
    result = {"part_id": part.get("id"), "complete": complete, "audio_ids": [], "full_ids": [], "few_ids": [], "uncertain_ids": []}
    if not complete:
        return result
    for stream in streams:
        kind = stream.get("streamType")
        stream_id = stream.get("id")
        if kind not in {"2", "3"} or not stream_id or _private_or_transient(stream):
            continue
        czech = _plex_czech(stream)
        if czech is not True:
            if kind == "3" and czech is None:
                result["uncertain_ids"].append(stream_id)
            continue
        match = _matched_track(stream, evidence, require_source)
        if match is None:
            if kind == "3":
                result["uncertain_ids"].append(stream_id)
            continue
        props, coverage = match
        name = _track_name(stream, props)
        if kind == "2":
            if _is_main_audio(stream, props, name):
                result["audio_ids"].append(stream_id)
        else:
            subtitle_kind = _subtitle_kind(stream, props, coverage, name) or "uncertain"
            result[f"{subtitle_kind}_ids"].append(stream_id)
    return result


def _classify_version(media, evidence_by_part, require_source):
    parts = [
        classify_part(part, evidence_by_part.get(part.get("id", "")), require_source=require_source)
        for part in media.findall("./Part")
    ]
    complete = bool(parts) and all(part["complete"] for part in parts)
    return {
        "media_id": media.get("id"),
        "parts": parts,
        "complete": complete,
        "audio": complete and all(part["audio_ids"] for part in parts),
        "full": complete and all(part["full_ids"] for part in parts),
        "few": complete and any(part["few_ids"] for part in parts),
    }


def _movie_element(video):
    if isinstance(video, (str, bytes)):
        try:
            video = ET.fromstring(video)
        except ET.ParseError as error:
            raise ValueError("Invalid Plex XML") from error
    if video.tag != "Video" or video.get("type") not in {"movie", None}:
        raise ValueError("Expected one Plex movie Video element")
    return video


def track_signature(video):
    """Reproduce the track probe's identity signature without running its collector."""
    video = _movie_element(video)
    names = (
        "id", "index", "streamType", "languageTag", "languageCode", "language", "forced",
        "codec", "title", "displayTitle", "key", "providerTitle", "sourceKey", "transient",
        "userID", "visualImpaired", "commentary",
    )
    versions = []
    for media in video.findall("./Media"):
        parts = []
        for part in media.findall("./Part"):
            parts.append({
                "part": {key: part.get(key) for key in ("id", "file", "duration", "size", "exists", "accessible")},
                "streams": [
                    tuple(stream.get(name) for name in names) for stream in part.findall("./Stream")
                    if stream.get("streamType") in {"2", "3"}
                ],
            })
        versions.append(parts)
    payload = json.dumps(versions, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def classify_video(video, evidence_by_part=None, *, require_source=False):
    """Return positive labels and version evidence from one Plex Video node or XML string.

    Optional evidence is keyed by Plex Part ID. Each value may provide a raw
    ``mkvmerge -J`` object as ``mkv`` and ``tracks`` entries keyed by Plex
    Stream ID and containing ``track_id`` and ``coverage``. The ``sidecars``
    map uses the same Stream ID keys and contains ``coverage``, ``forced`` and
    optional ``language``. A missing evidence record cannot establish full
    subtitle coverage.
    """
    video = _movie_element(video)
    evidence = evidence_by_part or {}
    versions = [_classify_version(media, evidence, require_source) for media in video.findall("./Media")]
    audio = any(version["audio"] for version in versions)
    full = any(version["full"] for version in versions)
    few = any(version["few"] for version in versions)
    complete = bool(versions) and all(version["complete"] for version in versions)
    only_few = few and complete and not any(
        part["full_ids"] or part["uncertain_ids"] for version in versions for part in version["parts"]
    )

    labels = ["CZ zvuk"] if audio else []
    if full:
        audio_and_full = any(version["audio"] and version["full"] for version in versions)
        labels.append("CZ titulky" if not audio or audio_and_full else "CZ titulky dle verze")
    if only_few:
        audio_and_few = any(version["audio"] and version["few"] for version in versions)
        labels.append(_FEW_LABEL if not audio or audio_and_few else _FEW_LABEL + " dle verze")
    return {
        "key": video.get("ratingKey"), "title": video.get("title"), "label": " · ".join(labels),
        "audio": audio, "full": full, "few": few, "few_only": only_few, "versions": versions,
    }


def classify_inventory_row(row, probe):
    """Join saved inventory and MKV probe rows with exact item and stream identity."""
    video = _movie_element(row["xml"])
    if row["key"] != video.get("ratingKey") or row["key"] != probe["key"] or row["section"] != probe["section"]:
        raise ValueError("Plex inventory and track probe identify different movies")
    if probe["identity"] != track_signature(video):
        raise ValueError("Plex tracks changed between inventory and the probe")
    result = classify_video(video, probe.get("parts", {}), require_source=True)
    return {**result, "section": row["section"], "identity": probe["identity"]}
