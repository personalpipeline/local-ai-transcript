from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class JobState(str, Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    EXTRACTING_AUDIO = "extracting_audio"
    TRANSCRIBING = "transcribing"
    SAVING_TRANSCRIPT = "saving_transcript"
    COMPLETED = "completed"
    FAILED = "failed"
    RETRYING = "retrying"


@dataclass(frozen=True)
class JobPayload:
    job_id: str
    recording_url: str
    recording_id: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    retry_count: int = 0


@dataclass
class RecordingRecord:
    job_id: str
    recording_id: str
    source_url: str
    local_path: str
    content_hash: str
    duration_seconds: Optional[float] = None


@dataclass
class TranscriptRecord:
    job_id: str
    recording_id: str
    transcript_text: str
    language: str
    model_name: str
    segments: Dict[str, Any]
    duration_seconds: float
