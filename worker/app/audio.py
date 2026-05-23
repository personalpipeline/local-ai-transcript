import os
import shlex
import subprocess
from pathlib import Path
from typing import Tuple

from .logger import setup_logging
from .utils import safe_mkdir

logger = setup_logging()


def build_audio_path(data_dir: str, recording_id: str) -> str:
    safe_mkdir(data_dir)
    return os.path.join(data_dir, f"{recording_id}.wav")


def extract_audio(input_path: str, output_path: str) -> Tuple[str, float]:
    safe_mkdir(os.path.dirname(output_path))
    command = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-sample_fmt",
        "s16",
        output_path,
    ]

    logger.info("audio.extract.start", input_path=input_path, output_path=output_path)
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error(
            "audio.extract.failed",
            input_path=input_path,
            output_path=output_path,
            stderr=result.stderr,
        )
        raise RuntimeError("FFmpeg audio extraction failed")

    duration_seconds = get_audio_duration(output_path)
    logger.info("audio.extract.complete", output_path=output_path, duration_seconds=duration_seconds)
    return output_path, duration_seconds


def get_audio_duration(audio_path: str) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        audio_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Unable to read audio duration from {audio_path}")
    return float(result.stdout.strip())


def cleanup_audio_file(audio_path: str) -> None:
    if Path(audio_path).exists():
        Path(audio_path).unlink()
        logger.info("audio.cleanup", audio_path=audio_path)
