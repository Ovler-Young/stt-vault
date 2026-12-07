"""Exercise a built image's FFmpeg, ONNX Runtime and LAPACK with the app's own media code paths.

The image's FFmpeg is built with an explicit allow-list of formats, codecs and filters, so this
runs the real probe, transcode, chunking, playback, slide-detection and thumbnail commands on a
small generated video instead of only checking that the binaries start.
"""

import os
import struct
import subprocess
import tempfile
import traceback
import wave
import zlib
from pathlib import Path

import numpy as np
import onnxruntime

import stt_vault.core.app  # noqa: F401  # the whole web application must import
from stt_vault.core.diagnostics.logging import configure_logging
from stt_vault.processing.diarization.embeddings import CamPlusPlusEmbedder
from stt_vault.processing.diarization.models import (
    CAMPPLUS_MODEL,
    SILERO_VAD_MODEL,
    resolve_model_path,
)
from stt_vault.processing.diarization.spectral import _load_lapack_syevr
from stt_vault.processing.diarization.vad import SileroOnnxVad
from stt_vault.processing.media_playback import playback_media_stream_command
from stt_vault.processing.media_probe import (
    ffprobe_audio_streams,
    ffprobe_duration,
    ffprobe_media_type,
)
from stt_vault.processing.media_transcoding import extract_audio_chunk, to_wav_16k_mono
from stt_vault.processing.visual import (
    _should_use_keyframe_only,
    detect_slide_changes,
    extract_thumbnail,
)


def write_tone_wav(path: Path, *, seconds: float = 4.0, rate: int = 44100) -> None:
    t = np.arange(int(seconds * rate)) / rate
    tone = (0.3 * np.sin(2 * np.pi * 440.0 * t) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(2)
        wav_file.setsampwidth(2)
        wav_file.setframerate(rate)
        wav_file.writeframes(np.repeat(tone[:, None], 2, axis=1).tobytes())


def write_gray_png(path: Path, value: int, *, width: int = 64, height: int = 36) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(tag + data))
        return struct.pack(">I", len(data)) + tag + data + crc

    rows = b"".join(b"\x00" + bytes([value]) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def build_sample_video(workdir: Path) -> Path:
    """Four 1 s frames (dark, dark, bright, bright) with two AAC audio tracks in a MOV file."""
    for index, value in enumerate((20, 20, 220, 220)):
        write_gray_png(workdir / f"frame-{index:02d}.png", value)
    write_tone_wav(workdir / "tone.wav")
    video = workdir / "sample.mov"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-framerate",
            "1",
            "-i",
            str(workdir / "frame-%02d.png"),
            "-i",
            str(workdir / "tone.wav"),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "1:a",
            "-c:v",
            "mjpeg",
            "-q:v",
            "4",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
    )
    return video


def check_transcoding(video: Path, workdir: Path) -> None:
    assert ffprobe_media_type(video) == "video"
    assert len(ffprobe_audio_streams(video)) == 2

    wav_path = to_wav_16k_mono(video, workdir / "audio.wav")
    with wave.open(str(wav_path), "rb") as wav_file:
        assert (wav_file.getnchannels(), wav_file.getframerate(), wav_file.getsampwidth()) == (
            1,
            16000,
            2,
        )
        assert abs(wav_file.getnframes() / 16000 - 4.0) < 0.2

    chunk = extract_audio_chunk(wav_path, workdir / "chunk.m4a", 0.5, 2.5)
    assert abs(ffprobe_duration(chunk) - 2.0) < 0.2


def check_playback(video: Path, workdir: Path) -> None:
    del video
    tracks = workdir / "tracks.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(workdir / "tone.wav"),
            "-map",
            "0:a",
            "-map",
            "0:a",
            "-c:a",
            "aac",
            str(tracks),
        ],
        check=True,
    )
    for track in ("all", "1"):
        stream = subprocess.run(
            playback_media_stream_command(tracks, track), check=True, capture_output=True
        )
        assert b"ftyp" in stream.stdout[:64]


def check_keyframe_probe(video: Path, workdir: Path) -> None:
    del workdir
    # MJPEG is intra-only, so the probe must read real ffprobe output as all keyframes.
    assert _should_use_keyframe_only(video, 1.0)


def check_slide_detection(video: Path, workdir: Path) -> None:
    del workdir
    for keyframe_only in (True, False):
        events = detect_slide_changes(
            video, sample_interval_seconds=1.0, min_gap_seconds=0.5, keyframe_only=keyframe_only
        )
        assert [event["timestamp"] for event in events] == [2.0], (keyframe_only, events)


def check_thumbnail(video: Path, workdir: Path) -> None:
    thumbnail = extract_thumbnail(video, workdir / "thumb.jpg", 2.0)
    assert thumbnail.read_bytes()[:2] == b"\xff\xd8"


MEDIA_CHECKS = (
    check_transcoding,
    check_playback,
    check_keyframe_probe,
    check_slide_detection,
    check_thumbnail,
)


def check_media_pipeline(workdir: Path) -> list[str]:
    """Run every media check, returning the names of those that failed."""
    video = build_sample_video(workdir)
    failed: list[str] = []
    for check in MEDIA_CHECKS:
        try:
            check(video, workdir)
        except Exception:
            traceback.print_exc()
            failed.append(check.__name__)
    return failed


def check_models() -> None:
    assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
    models_dir = Path(os.environ["DIARIZATION_MODELS_DIR"])
    vad = SileroOnnxVad(resolve_model_path(SILERO_VAD_MODEL, models_dir=models_dir), workers=1)
    assert isinstance(vad.detect(np.zeros(16000, dtype=np.float32)), list)
    embedder = CamPlusPlusEmbedder(
        resolve_model_path(CAMPPLUS_MODEL, models_dir=models_dir), device="cpu"
    )
    embeddings = embedder.extract([np.zeros((148, 80), dtype=np.float32)])
    assert embeddings.shape == (1, 192)


def main() -> None:
    # The app's structured logs carry the ffmpeg stderr of any failed command.
    configure_logging()

    # Without NumPy's bundled LAPACK the clustering eigensolver silently runs ~3x slower.
    assert _load_lapack_syevr() is not None, "LAPACK syevr not found next to NumPy"
    check_models()
    with tempfile.TemporaryDirectory() as tmp:
        failed = check_media_pipeline(Path(tmp))
    if failed:
        raise SystemExit(f"image smoke test failed: {', '.join(failed)}")
    print("image smoke test ok")


if __name__ == "__main__":
    main()
