#!/usr/bin/env python3
"""YouTube title/description/comment text from dashcam clip timelines."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from import_70mai import log
from plan_estimate import DEFAULT_SESSION_GAP, SINGLE_VIDEO_TYPES

RECORD_TYPE_RU: dict[str, str] = {
    "Normal": "простые записи",
    "Event": "запись события",
    "Parking": "запись парковки",
}

TITLE_MAX_LEN = 100
DESCRIPTION_MAX_LEN = 4900
COMMENT_MAX_LEN = 7000
DATETIME_FMT = "%d.%m.%Y %H:%M:%S"
DATETIME_TITLE_FMT = "%d.%m.%Y %H:%M"
TIME_ONLY_FMT = "%H:%M"
# Clips abutting within this gap stay one continuous range in YouTube text.
CONTIGUOUS_GAP_SECONDS = 2.0
# Wall-mode black fill between clips only up to a session gap (Normal).
WALL_FILL_GAP_SECONDS = float(DEFAULT_SESSION_GAP)


def record_type_label(record_type: str) -> str:
    return RECORD_TYPE_RU.get(record_type, record_type)


def _format_dt(dt: datetime) -> str:
    return dt.strftime(DATETIME_FMT)


def _format_title_start(dt: datetime) -> str:
    return dt.strftime(DATETIME_TITLE_FMT)


def _format_title_end(start: datetime, end: datetime) -> str:
    if start.date() == end.date():
        return end.strftime(TIME_ONLY_FMT)
    return end.strftime(DATETIME_TITLE_FMT)


def _title_prefix(base_title: str) -> str:
    text = (base_title or "70mai").strip()
    if not text:
        return "70mai"
    return text.split("|", 1)[0].strip()


def _clip_ranges_from_slots(slots) -> list[tuple[datetime, datetime]]:
    ranges: list[tuple[datetime, datetime]] = []
    for slot in slots:
        start = slot.wall
        end = start + timedelta(seconds=slot.duration)
        ranges.append((start, end))
    return ranges


def _filter_ranges_by_window(
    ranges: list[tuple[datetime, datetime]],
    wall_start: datetime | None,
    wall_end: datetime | None,
) -> list[tuple[datetime, datetime]]:
    if wall_start is None or wall_end is None:
        return ranges
    kept: list[tuple[datetime, datetime]] = []
    for start, end in ranges:
        if start < wall_end and end > wall_start:
            kept.append((start, end))
    return kept


def _load_manifest_entries(video_dir: Path, record_type: str) -> tuple[list, list]:
    from clip_timeline import load_manifest
    from compose_70mai import scan_merged_clips

    front_entries: list = []
    back_entries: list = []
    for camera, bucket in (("Front", front_entries), ("Back", back_entries)):
        for merged in scan_merged_clips(
            video_dir, camera, record_type=record_type, probe=False
        ):
            manifest = load_manifest(merged.path)
            if manifest and manifest.clips:
                bucket.extend(manifest.clips)
    return front_entries, back_entries


def _ranges_from_sd(
    source: Path,
    record_type: str,
    wall_start: datetime | None,
    wall_end: datetime | None,
    ffprobe: str = "ffprobe",
) -> list[tuple[datetime, datetime]]:
    from import_70mai import scan_clips
    from plan_estimate import probe_clips

    if not source.is_dir():
        return []
    raw = scan_clips(source, [record_type], ["Front"], warn=False)
    if not raw:
        return []
    clips = probe_clips(raw, ffprobe)
    ranges: list[tuple[datetime, datetime]] = []
    for clip in clips:
        start = clip.timestamp
        dur = float(clip.duration or 0.0)
        if dur <= 0:
            continue
        end = start + timedelta(seconds=dur)
        ranges.append((start, end))
    ranges.sort(key=lambda pair: pair[0])
    return _filter_ranges_by_window(ranges, wall_start, wall_end)


def collect_clip_ranges(
    video_dir: Path,
    record_type: str,
    wall_start: datetime | None = None,
    wall_end: datetime | None = None,
    *,
    source: Path | None = None,
    ffprobe: str = "ffprobe",
) -> list[tuple[datetime, datetime]]:
    """Chronological (start, end) for each source slot in a publish window."""
    from clip_timeline import build_slots

    front_entries, back_entries = _load_manifest_entries(video_dir, record_type)
    if front_entries or back_entries:
        mode = "slot" if record_type in SINGLE_VIDEO_TYPES else "wall"
        slots = build_slots(
            front_entries,
            back_entries,
            mode=mode,
            timeline_start=wall_start if mode == "wall" else None,
        )
        ranges = _clip_ranges_from_slots(slots)
        if record_type in SINGLE_VIDEO_TYPES:
            return ranges
        filtered = _filter_ranges_by_window(ranges, wall_start, wall_end)
        if filtered:
            return filtered

    if source is not None:
        sd_ranges = _ranges_from_sd(source, record_type, wall_start, wall_end, ffprobe)
        if sd_ranges:
            return sd_ranges

    if wall_start is not None and wall_end is not None:
        log(
            "  Warning: clip list unavailable — using trip/chunk window only "
            f"({wall_start:%Y-%m-%d %H:%M:%S} … {wall_end:%Y-%m-%d %H:%M:%S})"
        )
        return [(wall_start, wall_end)]
    return []


def format_video_timecode(seconds: float) -> str:
    """YouTube-clickable timecode: ``M:SS`` or ``H:MM:SS``."""
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def youtube_time_url(video_id: str, seconds: float) -> str:
    return f"https://youtu.be/{video_id}?t={max(0, int(round(float(seconds))))}"


def _timeline_mode(record_type: str) -> str:
    return "slot" if record_type in SINGLE_VIDEO_TYPES else "wall"


def merge_contiguous_ranges(
    ranges: list[tuple[datetime, datetime]],
    *,
    gap_seconds: float = CONTIGUOUS_GAP_SECONDS,
) -> list[tuple[datetime, datetime]]:
    """Collapse abutting clips into continuous wall-clock spans."""
    return [
        (start, end)
        for start, end, _offset in merge_contiguous_spans(
            ranges, gap_seconds=gap_seconds, mode="slot"
        )
    ]


def merge_contiguous_spans(
    ranges: list[tuple[datetime, datetime]],
    *,
    gap_seconds: float = CONTIGUOUS_GAP_SECONDS,
    mode: str = "slot",
    wall_fill_gap_seconds: float = WALL_FILL_GAP_SECONDS,
) -> list[tuple[datetime, datetime, float]]:
    """Collapse abutting clips; return ``(wall_start, wall_end, video_offset)``.

    ``slot`` (Event/Parking): packed timeline — only clip durations count.
    ``wall`` (Normal): small holes (≤ session gap) are black-filled in the
    video; larger holes are trip boundaries and are not added to the offset.
    """
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda pair: (pair[0], pair[1]))
    abut = timedelta(seconds=max(0.0, float(gap_seconds)))
    fill_limit = max(float(gap_seconds), float(wall_fill_gap_seconds))

    spans: list[tuple[datetime, datetime, float]] = []
    video_t = 0.0
    prev_end: datetime | None = None
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    cur_offset = 0.0

    def flush() -> None:
        nonlocal cur_start, cur_end, cur_offset
        if cur_start is not None and cur_end is not None:
            spans.append((cur_start, cur_end, cur_offset))
        cur_start = cur_end = None

    for start, end in ordered:
        if prev_end is not None:
            hole = (start - prev_end).total_seconds()
            if mode == "wall" and hole > gap_seconds and hole <= fill_limit:
                video_t += hole
        clip_offset = video_t
        video_t += max(0.0, (end - start).total_seconds())

        if cur_end is not None and start <= cur_end + abut:
            if end > cur_end:
                cur_end = end
        else:
            flush()
            cur_start, cur_end, cur_offset = start, end, clip_offset
        prev_end = end if prev_end is None else max(prev_end, end)

    flush()
    return spans


def build_youtube_title(
    base_title: str,
    record_type: str,
    ranges: list[tuple[datetime, datetime]],
) -> str:
    type_ru = record_type_label(record_type)
    prefix = _title_prefix(base_title)
    if not ranges:
        return f"{prefix} | {type_ru}"[:TITLE_MAX_LEN]
    start = ranges[0][0]
    end = ranges[-1][1]
    span = f"{_format_title_start(start)} — {_format_title_end(start, end)}"
    title = f"{prefix} | {type_ru} | {span}"
    if len(title) <= TITLE_MAX_LEN:
        return title
    short_span = f"{start:%d.%m.%Y} — {end:%d.%m.%Y}"
    title = f"{prefix} | {type_ru} | {short_span}"
    return title[:TITLE_MAX_LEN]


def _format_span_line(
    start: datetime,
    end: datetime,
    offset_sec: float,
    *,
    video_id: str | None,
) -> str:
    wall = f"{_format_dt(start)} — {_format_dt(end)}"
    if video_id:
        return f"{youtube_time_url(video_id, offset_sec)}  {wall}"
    return f"{format_video_timecode(offset_sec)}  {wall}"


def build_youtube_body(
    record_type: str,
    ranges: list[tuple[datetime, datetime]],
    *,
    max_len: int = DESCRIPTION_MAX_LEN,
    video_id: str | None = None,
) -> str:
    type_ru = record_type_label(record_type)
    header = f"Тип: {type_ru}\n"
    spans = merge_contiguous_spans(ranges, mode=_timeline_mode(record_type))
    if not spans:
        return header.strip()

    lines = [header, ""]
    used = len(header) + 1
    omitted = 0
    for idx, (start, end, offset) in enumerate(spans, start=1):
        line = _format_span_line(start, end, offset, video_id=video_id) + "\n"
        if used + len(line) > max_len:
            omitted = len(spans) - idx + 1
            break
        lines.append(line.rstrip("\n"))
        used += len(line)

    if omitted:
        footer = (
            f"… и ещё {omitted} диапазонов "
            "(список обрезан из‑за лимита YouTube)"
        )
        while lines and len("\n".join(lines + [footer])) > max_len:
            lines.pop()
            omitted += 1
        lines.append(footer)
    text = "\n".join(lines)
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def build_youtube_metadata(
    *,
    base_title: str,
    record_type: str,
    video_dir: Path,
    wall_start: datetime | None = None,
    wall_end: datetime | None = None,
    source: Path | None = None,
    ffprobe: str = "ffprobe",
    video_id: str | None = None,
) -> tuple[str, str, str, list[tuple[datetime, datetime]]]:
    """Return (title, description, comment, clip_ranges)."""
    ranges = collect_clip_ranges(
        video_dir,
        record_type,
        wall_start,
        wall_end,
        source=source,
        ffprobe=ffprobe,
    )
    title = build_youtube_title(base_title, record_type, ranges)
    description = build_youtube_body(
        record_type, ranges, max_len=DESCRIPTION_MAX_LEN, video_id=video_id
    )
    comment = build_youtube_body(
        record_type, ranges, max_len=COMMENT_MAX_LEN, video_id=video_id
    )
    return title, description, comment, ranges
