import logging
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from faster_whisper import WhisperModel

from .logger import setup_logging
from .utils import safe_mkdir

logger = setup_logging()

MODEL_CACHE: Dict[str, WhisperModel] = {}


def load_model(model_name: str) -> WhisperModel:
    if model_name in MODEL_CACHE:
        return MODEL_CACHE[model_name]

    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    MODEL_CACHE[model_name] = model
    logger.info("transcribe.model.loaded", model_name=model_name)
    return model


def split_audio_file(audio_path: str, destination_dir: str, segment_seconds: int = 600) -> List[str]:
    safe_mkdir(destination_dir)
    output_pattern = os.path.join(destination_dir, "%03d.wav")
    command = [
        "ffmpeg",
        "-y",
        "-i",
        audio_path,
        "-f",
        "segment",
        "-segment_time",
        str(segment_seconds),
        "-c",
        "copy",
        output_pattern,
    ]

    logger.info("transcribe.audio.split.start", input_path=audio_path, destination=destination_dir, segment_seconds=segment_seconds)
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error(
            "transcribe.audio.split.failed",
            stderr=result.stderr,
            stdout=result.stdout,
        )
        raise RuntimeError("Failed to split audio for transcription")

    segment_files = sorted(Path(destination_dir).glob("*.wav"))
    if not segment_files:
        raise RuntimeError("No audio segments created for transcription")

    return [str(path) for path in segment_files]


def transcribe_segment(model: WhisperModel, segment_path: str) -> Tuple[str, List[Dict[str, Any]]]:
    logger.info("transcribe.segment.start", segment_path=segment_path)
    segments, info = model.transcribe(
        segment_path,
        beam_size=5,
        temperature=0.0,
    )
    text = "\n".join(segment.text for segment in segments)
    segment_data = [
        {
            "id": idx,
            "start": float(seg.start),
            "end": float(seg.end),
            "text": seg.text,
        }
        for idx, seg in enumerate(segments)
    ]
    logger.info("transcribe.segment.complete", segment_path=segment_path, language=info.language)
    return text, segment_data


def transcribe_audio(
    audio_path: str,
    model_name: str,
    segment_seconds: int = 600,
    max_duration_for_single_pass: int = 900,
) -> Dict[str, Any]:
    model = load_model(model_name)
    output_segments_dir = os.path.join(os.path.dirname(audio_path), "chunks")
    duration = get_audio_duration(audio_path)

    if duration > max_duration_for_single_pass:
        chunk_files = split_audio_file(audio_path, output_segments_dir, segment_seconds)
    else:
        chunk_files = [audio_path]

    all_text_parts: List[str] = []
    all_segments: List[Dict[str, Any]] = []
    language: Optional[str] = None
    total_duration = 0.0

    for chunk_path in chunk_files:
        chunk_text, chunk_segments = transcribe_segment(model, chunk_path)
        all_text_parts.append(chunk_text)
        all_segments.extend(chunk_segments)
        total_duration += get_audio_duration(chunk_path)
        if language is None and chunk_segments:
            language = "unknown"

    transcript_text = "\n".join(part for part in all_text_parts if part)
    return {
        "text": transcript_text,
        "segments": all_segments,
        "language": language or "unknown",
        "duration": total_duration,
    }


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
    if result.returncode != 0 or not result.stdout:
        logger.error("transcribe.audio.duration.failed", stderr=result.stderr)
        raise RuntimeError("Unable to determine audio duration")
    return float(result.stdout.strip())
