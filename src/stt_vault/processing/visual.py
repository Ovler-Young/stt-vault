import itertools
import json
import logging
import math
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from stt_vault.core.diagnostics.process import (
    ProcessFactory,
    command_name,
    start_process,
    start_stderr_drain,
)
from stt_vault.core.models.records import VisualEvent

FRAME_WIDTH = 32
FRAME_HEIGHT = 18
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT
THUMB_WIDTH = 160
THUMB_HEIGHT = 90
# Keyframe-only decoding sees a slide change only at the next keyframe, so it is used only when
# keyframes are about as dense as the sampling grid and detection stays as precise as full decoding.
KEYFRAME_GAP_FALLBACK_FACTOR = 1.5
_KEYFRAME_PROBE_TIMEOUT_SECONDS = 10
logger = logging.getLogger(__name__)


CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[object]]
ProbeRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
ThumbnailExtractor = Callable[[Path, Path, float, CommandRunner], Path]


class VisualProcessingError(RuntimeError):
    """A visual-processing failure whose public representation excludes command diagnostics."""

    def __init__(self, return_code: int) -> None:
        super().__init__("ffmpeg slide-change extraction failed")
        self.return_code = return_code


def run_checked_command(command: list[str]) -> subprocess.CompletedProcess[object]:
    return subprocess.run(command, check=True)


def _run_probe_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
        timeout=_KEYFRAME_PROBE_TIMEOUT_SECONDS,
    )


def _should_use_keyframe_only(
    media_path: Path,
    sample_interval_seconds: float,
    *,
    probe_runner: ProbeRunner | None = None,
) -> bool:
    """Return True when keyframes are dense enough to avoid full video decoding.

    Packet listing does not decode, so keyframes are identified by the ``K`` packet flag.
    """
    runner = probe_runner or _run_probe_command
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=pts_time,flags",
        "-of",
        "compact=p=0",
        str(media_path),
    ]
    try:
        result = runner(command)
    except (OSError, subprocess.SubprocessError):
        return False

    keyframe_times: list[float] = []
    last_packet_time: float | None = None
    for line in (result.stdout or "").splitlines():
        fields = dict(item.partition("=")[::2] for item in line.strip().split("|"))
        try:
            value = float(fields.get("pts_time", ""))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        last_packet_time = value if last_packet_time is None else max(last_packet_time, value)
        if "K" in fields.get("flags", ""):
            keyframe_times.append(value)

    if len(keyframe_times) < 2 or last_packet_time is None:
        return False

    keyframe_times.sort()
    keyframe_times.append(last_packet_time)
    max_allowed_gap = KEYFRAME_GAP_FALLBACK_FACTOR * sample_interval_seconds
    max_gap = max(later - earlier for earlier, later in itertools.pairwise(keyframe_times))
    return max_gap <= max_allowed_gap


def run_thumbnail_extractor(
    media_path: Path,
    output_path: Path,
    timestamp: float,
    runner: CommandRunner,
) -> Path:
    return extract_thumbnail(media_path, output_path, timestamp, runner=runner)


def detect_slide_changes(
    media_path: Path,
    *,
    sample_interval_seconds: float = 2.0,
    threshold: float = 18.0,
    min_gap_seconds: float = 6.0,
    process_factory: ProcessFactory = start_process,
    keyframe_only: bool | None = None,
    probe_runner: ProbeRunner | None = None,
) -> list[VisualEvent]:
    if sample_interval_seconds <= 0:
        raise ValueError("sample_interval_seconds must be positive")

    if keyframe_only is None:
        if probe_runner is not None or (process_factory is start_process and media_path.exists()):
            use_keyframes = _should_use_keyframe_only(
                media_path, sample_interval_seconds, probe_runner=probe_runner
            )
        else:
            use_keyframes = True
    else:
        use_keyframes = keyframe_only

    if use_keyframes:
        # Keyframe-only decoding gains nothing from frame threads.
        decoder_options = ["-threads", "1", "-skip_frame", "nokey"]
    else:
        # Reference frames keep slide timing; ffmpeg picks the decoder thread count.
        decoder_options = ["-skip_frame", "noref"]
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        *decoder_options,
        "-i",
        str(media_path),
        "-an",
        "-sn",
        "-dn",
        "-vf",
        f"fps=1/{sample_interval_seconds},scale={FRAME_WIDTH}:{FRAME_HEIGHT},format=gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    process = process_factory(command)
    if process.stdout is None:
        raise RuntimeError("ffmpeg stdout pipe is unavailable")

    events: list[VisualEvent] = []
    previous: bytes | None = None
    frame_index = 0
    last_event_at = -min_gap_seconds
    diagnostics, stderr_thread = start_stderr_drain(process)
    return_code: int | None = None
    try:
        while True:
            frame = process.stdout.read(FRAME_BYTES)
            if not frame:
                break
            if len(frame) != FRAME_BYTES:
                break

            timestamp = frame_index * sample_interval_seconds
            if previous is not None:
                score = frame_difference(previous, frame)
                if score >= threshold and timestamp - last_event_at >= min_gap_seconds:
                    events.append(
                        {
                            "timestamp": timestamp,
                            "score": score,
                            "kind": "slide_change",
                        }
                    )
                    last_event_at = timestamp

            previous = frame
            frame_index += 1
    finally:

        def wait_for_process() -> None:
            nonlocal return_code
            return_code = process.wait()

        with ExitStack() as cleanup:
            if process.stderr is not None:
                cleanup.callback(process.stderr.close)
            cleanup.callback(stderr_thread.join)
            cleanup.callback(wait_for_process)
            cleanup.callback(process.stdout.close)
    assert return_code is not None
    if return_code != 0:
        logger.error(
            "ffmpeg slide-change extraction failed",
            extra={
                "asset_id": media_path.stem,
                "job_id": None,
                "event_name": "visual.ffmpeg_slide_change_failed",
                "return_code": return_code,
                "command": command_name(command),
                "stderr": diagnostics.formatted(),
            },
        )
        raise VisualProcessingError(return_code)

    return events


def frame_difference(left: bytes, right: bytes) -> float:
    length = min(len(left), len(right))
    if length == 0:
        return 0.0
    left_arr = np.frombuffer(left, dtype=np.uint8, count=length).astype(np.int16)
    right_arr = np.frombuffer(right, dtype=np.uint8, count=length).astype(np.int16)
    return float(np.abs(left_arr - right_arr).mean())


def write_visual_events_export(
    export_dir: Path,
    asset_id: str,
    events: list[VisualEvent],
) -> str:
    target = export_dir / asset_id
    target.mkdir(parents=True, exist_ok=True)
    path = target / "visual_events.json"
    path.write_text(json.dumps(events, indent=2), encoding="utf-8")
    return str(path)


def visual_event_thumbnail_path(export_dir: Path, asset_id: str, event_index: int) -> Path:
    return export_dir / asset_id / "visual-thumbnails" / f"event-{event_index:04d}.jpg"


def write_visual_event_thumbnails(
    media_path: Path,
    export_dir: Path,
    asset_id: str,
    events: list[VisualEvent],
    *,
    runner: CommandRunner = run_checked_command,
    extractor: ThumbnailExtractor | None = None,
) -> None:
    target = export_dir / asset_id / "visual-thumbnails"
    target.mkdir(parents=True, exist_ok=True)
    extractor = extractor or run_thumbnail_extractor
    for index, event in enumerate(events):
        extractor(media_path, target / f"event-{index:04d}.jpg", float(event["timestamp"]), runner)


def extract_thumbnail(
    media_path: Path,
    output_path: Path,
    timestamp: float,
    *,
    runner: CommandRunner = run_checked_command,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    runner(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{max(0.0, timestamp):.3f}",
            "-i",
            str(media_path),
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            "1",
            "-vf",
            f"scale={THUMB_WIDTH}:{THUMB_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={THUMB_WIDTH}:{THUMB_HEIGHT}:(ow-iw)/2:(oh-ih)/2",
            "-q:v",
            "4",
            str(output_path),
        ]
    )
    return output_path
