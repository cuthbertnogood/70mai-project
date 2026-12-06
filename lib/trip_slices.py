"""Disk-aware wall-clock slices for long Normal trips (one YouTube part)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from import_70mai import format_duration, log
from plan_estimate import MB_PER_MIN_BALANCED, ChunkPlan, Trip
from publish_paths import compose_chunk_dir

# ~59 GB / 180 min observed for chunk 3 (2-cam source on SSD during merge).
SOURCE_GB_PER_MIN_2CAM = 0.33
COMPOSE_GB_PER_MIN = MB_PER_MIN_BALANCED / 1024.0  # encoded part output
SLICE_MIN_MINUTES = 20.0
SLICE_MAX_MINUTES = 60.0
LONG_TRIP_MINUTES = 45.0
SLICE_DISK_HEADROOM_GB = 1.0
SLICE_PLAN_FILE = "disk_slice_plan.json"


@dataclass(frozen=True)
class TripSlice:
    index: int
    start: datetime
    end: datetime
    duration_sec: float

    @property
    def label(self) -> str:
        return (
            f"slice {self.index}: {self.start:%H:%M:%S}→{self.end:%H:%M:%S} "
            f"({format_duration(self.duration_sec)})"
        )


@dataclass(frozen=True)
class ImportWindow:
    """Minimal chunk shape for ``build_import_cmd`` (--from / --to)."""

    record_type: str
    index: int
    start: datetime
    end: datetime
    trips: tuple[Trip, ...]


def slice_plan_path(temp_dir: Path, record_type: str, chunk_index: int) -> Path:
    return compose_chunk_dir(temp_dir, record_type, chunk_index) / SLICE_PLAN_FILE


def save_slice_plan(
    temp_dir: Path,
    record_type: str,
    chunk_index: int,
    trip_index: int,
    slices: list[TripSlice],
) -> Path:
    path = slice_plan_path(temp_dir, record_type, chunk_index)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trip_index": trip_index,
        "slices": [
            {
                "index": s.index,
                "start": s.start.isoformat(timespec="seconds"),
                "end": s.end.isoformat(timespec="seconds"),
                "duration_sec": s.duration_sec,
            }
            for s in slices
        ],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load_slice_plan(path: Path) -> tuple[int, list[TripSlice]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    trip_index = int(data.get("trip_index") or 1)
    out: list[TripSlice] = []
    for raw in data.get("slices") or []:
        out.append(
            TripSlice(
                index=int(raw["index"]),
                start=datetime.fromisoformat(raw["start"]),
                end=datetime.fromisoformat(raw["end"]),
                duration_sec=float(raw["duration_sec"]),
            )
        )
    out.sort(key=lambda s: s.index)
    return trip_index, out


def estimated_whole_trip_peak_gb(trip: Trip) -> float:
    minutes = trip.duration_sec / 60.0
    return (
        minutes * SOURCE_GB_PER_MIN_2CAM
        + minutes * COMPOSE_GB_PER_MIN
        + SLICE_DISK_HEADROOM_GB
    )


def max_slice_minutes_for_disk(*, free_gb: float, min_free_gb: float) -> float:
    usable = free_gb - min_free_gb - SLICE_DISK_HEADROOM_GB
    if usable <= 0:
        return SLICE_MIN_MINUTES
    per_min = SOURCE_GB_PER_MIN_2CAM + COMPOSE_GB_PER_MIN
    if per_min <= 0:
        return SLICE_MAX_MINUTES
    mins = usable / per_min
    return max(SLICE_MIN_MINUTES, min(SLICE_MAX_MINUTES, mins))


def plan_disk_slices(trip: Trip, *, free_gb: float, min_free_gb: float) -> list[TripSlice]:
    """Split one trip into wall-clock slices sized for available SSD."""
    if trip.duration_sec <= 0:
        return [
            TripSlice(
                index=1,
                start=trip.start,
                end=trip.end,
                duration_sec=trip.duration_sec,
            )
        ]
    max_slice_sec = max_slice_minutes_for_disk(
        free_gb=free_gb, min_free_gb=min_free_gb
    ) * 60.0
    n_slices = max(1, math.ceil(trip.duration_sec / max_slice_sec))
    slice_sec = trip.duration_sec / n_slices
    slices: list[TripSlice] = []
    for i in range(n_slices):
        idx = i + 1
        start = trip.start + timedelta(seconds=i * slice_sec)
        if i + 1 == n_slices:
            end = trip.end
            dur = (end - start).total_seconds()
        else:
            end = trip.start + timedelta(seconds=(i + 1) * slice_sec)
            dur = slice_sec
        slices.append(
            TripSlice(index=idx, start=start, end=end, duration_sec=dur)
        )
    return slices


def chunk_needs_disk_slices(
    chunk: ChunkPlan,
    *,
    free_gb: float,
    min_free_gb: float,
) -> bool:
    if chunk.record_type != "Normal" or len(chunk.trips) != 1:
        return False
    trip = chunk.trips[0]
    if trip.duration_sec < LONG_TRIP_MINUTES * 60.0:
        return False
    peak = estimated_whole_trip_peak_gb(trip)
    budget = free_gb - min_free_gb
    return peak > budget


def import_window_for_slice(chunk: ChunkPlan, trip: Trip, sl: TripSlice) -> ImportWindow:
    return ImportWindow(
        record_type=chunk.record_type,
        index=chunk.index,
        start=sl.start,
        end=sl.end,
        trips=(trip,),
    )


def min_free_gb_for_shortest_slice(min_free_gb: float) -> float:
    """Free space required to complete one minimum-sized slice after reserve."""
    return (
        min_free_gb
        + SLICE_MIN_MINUTES * (SOURCE_GB_PER_MIN_2CAM + COMPOSE_GB_PER_MIN)
        + SLICE_DISK_HEADROOM_GB
    )


def log_slice_plan(slices: list[TripSlice], *, free_gb: float, min_free_gb: float) -> None:
    log(
        f"  [slice] disk-aware: {len(slices)} slice(s) "
        f"(free {free_gb:.1f} GB, reserve {min_free_gb:g} GB, "
        f"max ~{max_slice_minutes_for_disk(free_gb=free_gb, min_free_gb=min_free_gb):.0f} min/slice)"
    )
    for sl in slices:
        log(f"  [slice]   {sl.label}")