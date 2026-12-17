"""Read-only Czech track evidence for Plex movies, episodes and local videos."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
from xml.etree import ElementTree as ET

import plex_czech_tracks as classifier


SECTION_MEDIA_ROOTS = {}
_VIDEO_KINDS = {"movie": 1, "episode": 4, "clip": 12}
_GENERIC_FORMATS = {".mp4", ".m4v", ".mov", ".webm", ".avi", ".mpeg", ".mpg", ".ts", ".m2ts"}
_LANGUAGE_HEADING = re.compile(r"^(?:Český zvuk|Úplné české titulky|České titulky)\b")


def video_type_for_library(library_type):
    """Plex section type to leaf media filter for /library/sections/<id>/all."""
    return {"movie": 1, "show": 4, "clip": 12}.get(library_type)


def video_node(xml):
    if isinstance(xml, (str, bytes)):
        xml = ET.fromstring(xml)
    kind = xml.get("type") or {"Movie": "movie", "Episode": "episode", "Clip": "clip"}.get(xml.tag)
    if xml.tag not in {"Video", "Movie", "Episode", "Clip"} or kind not in _VIDEO_KINDS:
        raise ValueError("Plex XML does not contain a supported video leaf")
    key = xml.get("ratingKey", "")
    if not re.fullmatch(r"[1-9][0-9]*", key):
        raise ValueError("Missing or invalid Plex video rating key")
    return xml, kind


def _projection(video):
    # The existing classifier's public parser accepts movie-shaped elements.
    # Only its Media tree is reused here, after the real leaf type is checked.
    projected = ET.Element("Video", {**video.attrib, "type": "movie"})
    projected.extend(video.findall("./Media"))
    return projected


def language_signature(xml):
    video, _ = video_node(xml)
    return classifier.track_signature(_projection(video))


def _absolute_path(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("Invalid media path")
    parsed = PurePosixPath(value)
    if not parsed.is_absolute() or ".." in parsed.parts or parsed == PurePosixPath("/"):
        raise ValueError("Media path is not a scoped absolute path")
    return parsed


def _under(path, root):
    return path == root or path.is_relative_to(root)


def _resolve_source(container_path, mounts, media_roots):
    path = _absolute_path(container_path)
    roots = [_absolute_path(root) for root in media_roots]
    matching_roots = [root for root in roots if _under(path, root)]
    if not matching_roots:
        raise ValueError("Media is outside its configured Plex section locations")
    allowed = max(matching_roots, key=lambda root: len(root.parts))

    covered = []
    for location, data in mounts.items():
        if location == "/":
            continue
        dest = _absolute_path(location)
        if _under(path, dest):
            covered.append((dest, data))
    if not covered:
        raise ValueError("Plex media has no inspected source bind")
    dest, mount = max(covered, key=lambda item: len(item[0].parts))
    if mount.get("Type") != "bind" or not _under(allowed, dest):
        raise ValueError("Plex media resolves through an unapproved or nested mount")
    configured = Path(mount["Source"])
    if not configured.is_absolute():
        raise ValueError("Plex mount source is not an absolute host path")
    base = configured.resolve(strict=True)
    host_root = (base / allowed.relative_to(dest)).resolve(strict=True)
    source = (base / path.relative_to(dest)).resolve(strict=True)
    if not _under(host_root, base) or not _under(source, host_root) or not source.is_file():
        raise ValueError("Plex path resolves outside its approved media location")
    return source


def _ffprobe_metadata(source, executable):
    result = subprocess.run(
        [executable, "-v", "error", "-protocol_whitelist", "file", "-show_streams",
         "-show_format", "-of", "json", "-i", str(source)],
        capture_output=True, check=True, timeout=12,
    )
    info = json.loads(result.stdout)
    tracks = []
    for stream in info.get("streams", []):
        kind = stream.get("codec_type")
        if kind not in {"video", "audio", "subtitle"}:
            continue
        disposal = stream.get("disposition", {})
        tags = stream.get("tags", {})
        properties = {
            "language": tags.get("language"), "track_name": tags.get("title"),
            "forced_track": disposal.get("forced"), "flag_commentary": disposal.get("comment"),
            "flag_visual_impaired": disposal.get("visual_impaired"),
        }
        tracks.append({"id": stream.get("index"), "type": "subtitles" if kind == "subtitle" else kind, "properties": properties})
    return tracks, classifier._number(info.get("format", {}).get("duration"))


def _probe_part(part, media, mounts, media_roots, tools, ffprobe, settle_seconds, now):
    if any(classifier._flag(part.get(name)) is False for name in ("accessible", "exists")):
        return {"error": "plex-part-unavailable"}
    resolved = _resolve_source(part.get("file", ""), mounts, media_roots)
    state = resolved.stat()
    size = part.get("size")
    if size and int(size) != state.st_size:
        return {"error": "media-size-changed"}
    if settle_seconds and now - state.st_mtime < settle_seconds:
        return {"error": "media-still-settling"}
    streams = [stream for stream in part.findall("./Stream")
               if stream.get("streamType") in {"2", "3"}
               and classifier._plex_czech(stream) is True and not classifier._private_or_transient(stream)]
    evidence = {"tracks": {}, "sidecars": {}}
    if not streams:
        return evidence

    milliseconds = classifier._number(part.get("duration") or media.get("duration")) or 0
    duration = milliseconds / 1000
    ext = resolved.suffix.lower()
    embedded_streams = [stream for stream in streams if not classifier._external(stream)]
    if embedded_streams and ext == ".mkv":
        result = subprocess.run([tools.mkvmerge, "-J", str(resolved)], capture_output=True, check=True, timeout=12)
        metadata = json.loads(result.stdout)
        tracks = metadata.get("tracks", [])
        actual_duration = classifier._number(metadata.get("container", {}).get("properties", {}).get("duration"))
        duration = actual_duration / 1e9 if actual_duration else duration
        indexed = {str(track["id"]): track for track in tracks}
        matched = {}
        for stream in embedded_streams:
            track = indexed.get(stream.get("index"), {})
            props = track.get("properties", {})
            if (stream.get("streamType") == "3" and track.get("type") == "subtitles"
                    and classifier._czech(classifier._language_codes((props.get("language"), props.get("language_ietf")))) is True):
                matched[stream.get("id")] = track
        timings = tools.collect_cues(resolved, {track["id"] for track in matched.values()}, duration)
        for stream_id, track in matched.items():
            coverage = timings.get(track["id"])
            frames = track.get("properties", {}).get("tag_number_of_frames")
            evidence["tracks"][stream_id] = {
                "track_id": track["id"], "coverage": coverage,
                "complete": bool(coverage and str(coverage["count"]) == str(frames)),
            }
        evidence["mkv"] = {"tracks": tracks}
    elif embedded_streams and ext in _GENERIC_FORMATS and ffprobe:
        tracks, actual_duration = _ffprobe_metadata(resolved, ffprobe)
        evidence["mkv"] = {"tracks": tracks}
        duration = actual_duration or duration

    if duration > 0:
        for stream in streams:
            if not classifier._external(stream) or stream.get("codec") != "srt":
                continue
            stream_id = stream.get("id", "")
            if not re.fullmatch(r"[1-9][0-9]*", stream_id) or stream.get("key") != f"/library/streams/{stream_id}":
                continue
            try:
                sidecar = _resolve_source(stream.get("file", ""), mounts, media_roots)
            except (OSError, ValueError):
                continue
            side_state = sidecar.stat()
            if sidecar.suffix.lower() == ".srt" and side_state.st_size <= 1_500_000:
                checked = tools.sidecar_cues(stream, duration)
                if checked is not None and _file_signal(sidecar.stat()) == _file_signal(side_state):
                    evidence["sidecars"][stream_id] = checked
    final = resolved.stat()
    if _file_signal(final) != _file_signal(state):
        return {"error": "media-changed-during-analysis"}
    return evidence


def _file_signal(stat_result):
    return stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns


def collect_video_evidence(row, mounts, *, tools, media_roots=None, ffprobe=None, settle_seconds=180, now=None):
    """Run bounded local read-only probes using caller-initialized Plex helpers."""
    video, _ = video_node(row["xml"])
    section = str(row["section"])
    if str(row["key"]) != video.get("ratingKey") or video.get("librarySectionID", section) != section:
        raise ValueError("Plex inventory has inconsistent video identity")
    roots = media_roots if media_roots is not None else SECTION_MEDIA_ROOTS.get(section)
    if not roots:
        raise ValueError("No approved Plex media location for this library")
    now = time.time() if now is None else now
    parts = {}
    for media in video.findall("./Media"):
        for part in media.findall("./Part"):
            part_id = part.get("id")
            if not part_id or part_id in parts:
                raise ValueError("Plex video has a missing or duplicated part identity")
            try:
                parts[part_id] = _probe_part(part, media, mounts, roots, tools, ffprobe, settle_seconds, now)
            except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
                parts[part_id] = {"error": type(error).__name__}
    return {"key": str(row["key"]), "section": section, "identity": language_signature(video), "parts": parts}


def _unresolved_audio(video, evidence_parts):
    for part in video.findall("./Media/Part"):
        evidence = evidence_parts.get(part.get("id"), {})
        for stream in part.findall("./Stream"):
            if stream.get("streamType") != "2" or classifier._private_or_transient(stream):
                continue
            czech = classifier._plex_czech(stream)
            if czech is None or czech and classifier._matched_track(stream, evidence, True) is None:
                return True
    return False


def classify_video_row(row, evidence):
    """Classify a saved video/episode and matching raw evidence without querying Plex."""
    from plex_auto_notes import notes_for

    video, kind = video_node(row["xml"])
    key, section = str(row["key"]), str(row["section"])
    projection = _projection(video)
    if (
        key != video.get("ratingKey") or section != video.get("librarySectionID", section)
        or key != str(evidence["key"]) or section != str(evidence["section"])
        or evidence["identity"] != classifier.track_signature(projection)
    ):
        raise ValueError("Saved video and track evidence identify different Plex items")
    parts = evidence.get("parts", {})
    expected_ids = {part.get("id") for part in video.findall("./Media/Part")}
    result = classifier.classify_video(projection, parts, require_source=True)
    complete = (
        bool(expected_ids) and expected_ids <= parts.keys() and not _unresolved_audio(video, parts)
        and all(version["complete"] and not any(part["uncertain_ids"] for part in version["parts"])
                for version in result["versions"])
    )
    return {
        **result, "section": section, "kind": kind, "type": _VIDEO_KINDS[kind],
        "notes": notes_for(video, result), "analysis_complete": complete, "media_signature": evidence["identity"],
    }


def plan_language_summary(summary, previous_heading, notes, *, complete):
    """Plan an owned language heading without rewriting synopsis or score text."""
    if summary.lstrip().casefold().startswith("čsfd:"):
        return {"summary": summary, "heading": previous_heading, "action": "score-owner"}
    first, separator, body = summary.partition("\n\n")
    if previous_heading and first != previous_heading:
        return {"summary": summary, "heading": previous_heading, "action": "ownership-changed"}
    if not previous_heading and _LANGUAGE_HEADING.match(first):
        return {"summary": summary, "heading": "", "action": "existing-heading"}
    if previous_heading and not complete:
        return {"summary": summary, "heading": previous_heading, "action": "evidence-incomplete"}
    if any(not isinstance(note, str) or "\n" in note or not _LANGUAGE_HEADING.match(note) for note in notes):
        raise ValueError("Unexpected generated language note")
    heading = " · ".join(dict.fromkeys(notes))
    original_body = body if previous_heading and separator else "" if previous_heading else summary
    replacement = f"{heading}\n\n{original_body}" if heading and original_body else heading or original_body
    return {"summary": replacement, "heading": heading, "action": "update" if replacement != summary else "unchanged"}
