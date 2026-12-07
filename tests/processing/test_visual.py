import io
import subprocess
from pathlib import Path

import pytest

from stt_vault.processing.visual import (
    FRAME_BYTES,
    VisualProcessingError,
    _should_use_keyframe_only,
    detect_slide_changes,
    extract_thumbnail,
    frame_difference,
    write_visual_event_thumbnails,
)


class FailedFfmpeg:
    stdout = None
    stderr = None

    def __init__(self) -> None:
        self.stdout = type(
            "Output", (), {"read": lambda _self, _size: b"", "close": lambda _self: None}
        )()
        self.stderr = io.BytesIO(b"invalid media")

    def wait(self) -> int:
        return 1


class NoisyStderrFfmpeg:
    def __init__(self) -> None:
        self.stderr_read = False
        self._stderr = b"ffmpeg diagnostic\n" * 10_000
        self.stdout = type(
            "Output", (), {"read": lambda _self, _size: b"", "close": lambda _self: None}
        )()
        self.stderr = type(
            "Errors",
            (),
            {
                "read": lambda instance, _size=-1: self._read_stderr(instance),
                "close": lambda _self: None,
            },
        )()

    def _read_stderr(self, _instance) -> bytes:
        if self.stderr_read:
            return b""
        self.stderr_read = True
        return self._stderr

    def wait(self) -> int:
        if not self.stderr_read:
            raise RuntimeError("stderr was not drained before waiting")
        return 1


class ReadFailureFfmpeg:
    def __init__(self) -> None:
        self.waited = False
        self.stdout_closed = False
        self.stderr_closed = False
        self.stdout = type(
            "Output",
            (),
            {
                "read": lambda _self, _size: (_ for _ in ()).throw(OSError("frame read failed")),
                "close": lambda _self: setattr(self, "stdout_closed", True),
            },
        )()
        self.stderr = type(
            "Errors",
            (),
            {
                "read": lambda _self, _size=-1: b"",
                "close": lambda _self: setattr(self, "stderr_closed", True),
            },
        )()

    def wait(self) -> int:
        self.waited = True
        return 0


class SuccessFfmpeg:
    def __init__(self, frames: list[bytes]) -> None:
        self._chunks = [*frames, b""]
        self.stdout = type(
            "Output",
            (),
            {"read": lambda _self, _size: self._chunks.pop(0), "close": lambda _self: None},
        )()
        self.stderr = io.BytesIO(b"")

    def wait(self) -> int:
        return 0


def test_slide_change_failure_does_not_expose_ffmpeg_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "Bearer diagnostic-secret /srv/private/broken.mp4"
    process = FailedFfmpeg()
    process.stderr = io.BytesIO(secret.encode())

    with pytest.raises(VisualProcessingError) as error:
        detect_slide_changes(Path("broken.mp4"), process_factory=lambda *_args, **_kwargs: process)

    assert secret not in str(error.value)
    assert "diagnostic-secret" not in caplog.text
    assert "/srv/private/broken.mp4" not in caplog.text


def test_slide_change_failure_drains_noisy_stderr_before_waiting() -> None:
    process = NoisyStderrFfmpeg()

    with pytest.raises(VisualProcessingError) as error:
        detect_slide_changes(Path("broken.mp4"), process_factory=lambda _command: process)

    assert process.stderr_read is True
    assert error.value.return_code == 1


def test_slide_change_read_failure_waits_joins_and_closes_pipes() -> None:
    process = ReadFailureFfmpeg()

    with pytest.raises(OSError, match="frame read failed"):
        detect_slide_changes(Path("broken.mp4"), process_factory=lambda _command: process)

    assert process.waited is True
    assert process.stdout_closed is True
    assert process.stderr_closed is True


def probe_result(
    command: list[str], *, keyframes: list[float], last_packet: float, frame_rate: float = 10.0
) -> subprocess.CompletedProcess[str]:
    """Mimic ffprobe compact packet output: every packet, with keyframes flagged ``K``."""
    lines = []
    for index in range(int(last_packet * frame_rate) + 1):
        pts = index / frame_rate
        flags = "K__" if any(abs(pts - key) < 1e-9 for key in keyframes) else "___"
        lines.append(f"pts_time={pts:.6f}|flags={flags}")
    lines.append("pts_time=N/A|flags=___")
    return subprocess.CompletedProcess(command, 0, stdout="\n".join(lines) + "\n", stderr="")


def test_slide_detection_uses_keyframe_skipping_when_keyframes_are_dense() -> None:
    commands: list[list[str]] = []
    frames = [bytes([10]) * FRAME_BYTES, bytes([40]) * FRAME_BYTES]

    def probe_runner(command: list[str]) -> subprocess.CompletedProcess[str]:
        assert "-skip_frame" not in command
        assert command[command.index("-show_entries") + 1] == "packet=pts_time,flags"
        return probe_result(command, keyframes=[0.0, 2.0, 4.0], last_packet=5.0)

    def factory(command: list[str]) -> SuccessFfmpeg:
        commands.append(command)
        return SuccessFfmpeg(list(frames))

    events = detect_slide_changes(
        Path("slides.mp4"), process_factory=factory, probe_runner=probe_runner
    )

    assert len(events) == 1
    assert events[0]["timestamp"] == 2.0
    assert events[0]["score"] == 30.0
    cmd = commands[0]
    assert cmd[cmd.index("-skip_frame") + 1] == "nokey"
    assert cmd.index("-skip_frame") < cmd.index("-i")
    assert cmd[cmd.index("-threads") + 1] == "1"
    assert {"-an", "-sn", "-dn"}.issubset(cmd)


def test_slide_detection_falls_back_to_nonref_when_keyframes_are_sparse() -> None:
    commands: list[list[str]] = []

    def probe_runner(command: list[str]) -> subprocess.CompletedProcess[str]:
        return probe_result(command, keyframes=[0.0, 45.0], last_packet=50.0)

    def factory(command: list[str]) -> SuccessFfmpeg:
        commands.append(command)
        return SuccessFfmpeg([])

    detect_slide_changes(
        Path("sparse.mp4"),
        sample_interval_seconds=2.0,
        process_factory=factory,
        probe_runner=probe_runner,
    )

    assert commands[0][commands[0].index("-skip_frame") + 1] == "nonref"
    assert "-threads" not in commands[0]


def test_should_use_keyframe_only_handles_errors_and_single_keyframe() -> None:
    assert not _should_use_keyframe_only(
        Path("one.mp4"),
        2.0,
        probe_runner=lambda cmd: probe_result(cmd, keyframes=[0.0], last_packet=1.0),
    )
    assert not _should_use_keyframe_only(
        Path("err.mp4"),
        2.0,
        probe_runner=lambda _cmd: (_ for _ in ()).throw(subprocess.TimeoutExpired("ffprobe", 10)),
    )


def test_keyframe_probe_ignores_non_key_packets() -> None:
    # Packets arrive every 0.1 s, but keyframes are 60 s apart: full decoding is required.
    assert not _should_use_keyframe_only(
        Path("screen.mp4"),
        2.0,
        probe_runner=lambda cmd: probe_result(cmd, keyframes=[0.0, 60.0], last_packet=61.0),
    )


def test_keyframe_probe_requires_gaps_close_to_the_sampling_interval() -> None:
    assert _should_use_keyframe_only(
        Path("phone.mp4"),
        2.0,
        probe_runner=lambda cmd: probe_result(cmd, keyframes=[0.0, 3.0, 6.0], last_packet=8.0),
    )
    assert not _should_use_keyframe_only(
        Path("gop4.mp4"),
        2.0,
        probe_runner=lambda cmd: probe_result(cmd, keyframes=[0.0, 4.0, 8.0], last_packet=10.0),
    )


def test_keyframe_probe_counts_the_gap_after_the_last_keyframe() -> None:
    assert not _should_use_keyframe_only(
        Path("tail.mp4"),
        2.0,
        probe_runner=lambda cmd: probe_result(cmd, keyframes=[0.0, 2.0, 4.0], last_packet=30.0),
    )


def test_frame_difference_matches_exact_mean_abs_diff() -> None:
    assert frame_difference(b"", b"") == 0.0
    assert frame_difference(b"\x00\xff", b"\x0a\xfa\x11") == 7.5


def test_extract_thumbnail_disables_audio_subtitle_and_data_streams(tmp_path: Path) -> None:
    recorded: list[list[str]] = []

    extract_thumbnail(
        tmp_path / "clip.mp4",
        tmp_path / "out" / "thumb.jpg",
        12.5,
        runner=lambda cmd: (
            recorded.append(cmd),
            subprocess.CompletedProcess(cmd, 0),
        )[1],
    )

    cmd = recorded[0]
    assert {"-an", "-sn", "-dn"}.issubset(cmd)
    assert cmd.index("-i") < cmd.index("-an")


def test_write_visual_event_thumbnails_uses_injected_extractor(tmp_path: Path) -> None:
    calls: list[tuple[Path, Path, float]] = []

    write_visual_event_thumbnails(
        tmp_path / "clip.mp4",
        tmp_path / "exports",
        "asset-1",
        [{"timestamp": 2.5, "score": 20.0, "kind": "slide_change"}],
        extractor=lambda media_path, output_path, timestamp, _runner: (
            calls.append((media_path, output_path, timestamp)),
            output_path,
        )[1],
    )

    assert calls == [
        (
            tmp_path / "clip.mp4",
            tmp_path / "exports" / "asset-1" / "visual-thumbnails" / "event-0000.jpg",
            2.5,
        )
    ]
