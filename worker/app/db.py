import os
from datetime import datetime
from typing import Any, Dict, Optional

import psycopg
from psycopg.rows import class_row

from .models import RecordingRecord, TranscriptRecord
from .utils import get_env


def get_db_connection() -> psycopg.Connection:
    database_url = get_env("DATABASE_URL", required=True)
    return psycopg.connect(database_url, autocommit=True)


def persist_recording(
    conn: psycopg.Connection,
    recording: RecordingRecord,
) -> None:
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO recordings (job_id, recording_id, source_url, local_path, content_hash, duration_seconds, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)"
            "ON CONFLICT (recording_id) DO NOTHING",
            (
                recording.job_id,
                recording.recording_id,
                recording.source_url,
                recording.local_path,
                recording.content_hash,
                recording.duration_seconds,
                datetime.utcnow(),
            ),
        )


def persist_transcript(
    conn: psycopg.Connection,
    transcript: TranscriptRecord,
) -> None:
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO transcripts (job_id, recording_id, transcript_text, language, model_name, segments, duration_seconds, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                transcript.job_id,
                transcript.recording_id,
                transcript.transcript_text,
                transcript.language,
                transcript.model_name,
                transcript.segments,
                transcript.duration_seconds,
                datetime.utcnow(),
            ),
        )


def update_job_status(
    conn: psycopg.Connection,
    job_id: str,
    status: str,
    error_message: Optional[str] = None,
    retry_count: Optional[int] = None,
    heartbeat: bool = False,
) -> None:
    update_columns = ["status", "updated_at"]
    values: list[Any] = [status, datetime.utcnow()]

    if error_message is not None:
        update_columns.append("last_error")
        values.append(error_message)

    if retry_count is not None:
        update_columns.append("retry_count")
        values.append(retry_count)

    if heartbeat:
        update_columns.append("heartbeat_at")
        values.append(datetime.utcnow())

    assignments = ", ".join(f"{col} = %s" for col in update_columns)
    with conn.cursor() as cursor:
        cursor.execute(
            f"UPDATE job_queue SET {assignments} WHERE job_id = %s",
            (*values, job_id),
        )


def get_recording_by_hash(conn: psycopg.Connection, content_hash: str) -> Optional[RecordingRecord]:
    with conn.cursor(row_factory=class_row(RecordingRecord)) as cursor:
        cursor.execute(
            "SELECT job_id, recording_id, source_url, local_path, content_hash, duration_seconds FROM recordings WHERE content_hash = %s LIMIT 1",
            (content_hash,),
        )
        return cursor.fetchone()
