import argparse
import json
import os
import signal
import sys
import tempfile
import time
from datetime import datetime

import psycopg
import redis
import requests
from faster_whisper import WhisperModel
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential


REDIS_URL = os.getenv("REDIS_URL")
DATABASE_URL = os.getenv("DATABASE_URL")
JOB_QUEUE_NAME = os.getenv("JOB_QUEUE_NAME", "job_queue")
RECORDINGS_TABLE = os.getenv("RECORDINGS_TABLE", "recordings")
TRANSCRIPTS_TABLE = os.getenv("TRANSCRIPTS_TABLE", "transcripts")
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
RETRY_BACKOFF_SECONDS = int(os.getenv("RETRY_BACKOFF_SECONDS", "30"))
MODEL_NAME = os.getenv("MODEL_NAME", "small")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
DATA_DIR = os.getenv("DATA_DIR", "/app/data")

shutdown_requested = False


def signal_handler(signum, frame):
    global shutdown_requested
    shutdown_requested = True


def healthcheck() -> int:
    return 0 if REDIS_URL and DATABASE_URL else 1


def get_redis_client() -> redis.Redis:
    return redis.Redis.from_url(REDIS_URL, decode_responses=True)


def get_db_connection():
    return psycopg.connect(DATABASE_URL, autocommit=True)


def ensure_directories():
    os.makedirs(DATA_DIR, exist_ok=True)


def download_recording(url: str, target_path: str) -> None:
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(target_path, "wb") as fd:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    fd.write(chunk)


def extract_audio(input_path: str, output_path: str) -> None:
    command = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-ac",
        "1",
        "-ar",
        "16000",
        output_path,
    ]
    result = os.system(" ".join(command))
    if result != 0:
        raise RuntimeError("FFmpeg audio extraction failed")


@retry(retry=retry_if_exception_type(Exception), stop=stop_after_attempt(2), wait=wait_exponential(multiplier=5, min=5, max=30))
def transcribe_audio(audio_path: str) -> dict:
    model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
    segments, info = model.transcribe(audio_path, beam_size=5, temperature=0.0)
    text = "\n".join(segment.text for segment in segments)
    return {
        "text": text,
        "segments": [
            {"id": idx, "start": float(seg.start), "end": float(seg.end), "text": seg.text}
            for idx, seg in enumerate(segments)
        ],
        "language": info.language,
        "duration": info.duration,
    }


def update_job_status(cursor, job_id: str, status: str, error: str | None = None, retry_count: int | None = None):
    now = datetime.utcnow()
    columns = ["status", "updated_at"]
    values = [status, now]
    if error is not None:
        columns.append("last_error")
        values.append(error)
    if retry_count is not None:
        columns.append("retry_count")
        values.append(retry_count)

    assignment = ", ".join(f"{col} = %s" for col in columns)
    cursor.execute(
        f"UPDATE job_queue SET {assignment} WHERE job_id = %s",
        (*values, job_id),
    )


def persist_transcript(cursor, job_id: str, recording_id: str, transcript: dict):
    cursor.execute(
        f"INSERT INTO {TRANSCRIPTS_TABLE} (job_id, recording_id, transcript_text, language, model_name, segments, duration_seconds, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            job_id,
            recording_id,
            transcript["text"],
            transcript["language"],
            MODEL_NAME,
            json.dumps(transcript["segments"]),
            transcript["duration"],
            datetime.utcnow(),
        ),
    )


def persist_recording(cursor, job_id: str, recording_id: str, source_url: str, local_path: str, duration: float | None = None):
    cursor.execute(
        f"INSERT INTO {RECORDINGS_TABLE} (recording_id, job_id, source_url, local_path, duration_seconds, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            recording_id,
            job_id,
            source_url,
            local_path,
            duration,
            datetime.utcnow(),
        ),
    )


def process_job(job_payload: dict, redis_client: redis.Redis, db_conn) -> None:
    job_id = job_payload.get("job_id")
    recording_url = job_payload.get("recording_url")
    if not job_id or not recording_url:
        raise ValueError("job payload missing job_id or recording_url")

    recording_id = job_payload.get("recording_id", job_id)
    download_path = os.path.join(DATA_DIR, f"{recording_id}.recording")
    audio_path = os.path.join(DATA_DIR, f"{recording_id}.wav")

    with db_conn.cursor() as cursor:
        update_job_status(cursor, job_id, "processing")

    download_recording(recording_url, download_path)
    extract_audio(download_path, audio_path)
    transcript = transcribe_audio(audio_path)

    with db_conn.cursor() as cursor:
        persist_recording(cursor, job_id, recording_id, recording_url, download_path, transcript.get("duration"))
        persist_transcript(cursor, job_id, recording_id, transcript)
        update_job_status(cursor, job_id, "completed", error=None, retry_count=job_payload.get("retry_count", 0))


def dispatch_loop():
    redis_client = get_redis_client()
    db_conn = get_db_connection()
    ensure_directories()

    while not shutdown_requested:
        try:
            item = redis_client.brpop(JOB_QUEUE_NAME, timeout=10)
            if not item:
                continue

            _, payload = item
            if not payload:
                continue

            job_payload = json.loads(payload)
            job_id = job_payload.get("job_id")
            if not job_id:
                continue

            retry_count = int(job_payload.get("retry_count", 0))
            try:
                process_job(job_payload, redis_client, db_conn)
            except Exception as exc:
                with db_conn.cursor() as cursor:
                    update_job_status(cursor, job_id, "failed", error=str(exc), retry_count=retry_count + 1)
                if retry_count + 1 < MAX_RETRIES:
                    job_payload["retry_count"] = retry_count + 1
                    time.sleep(RETRY_BACKOFF_SECONDS)
                    redis_client.lpush(JOB_QUEUE_NAME, json.dumps(job_payload))
                else:
                    print(f"Job {job_id} failed after {retry_count + 1} attempts: {exc}")

        except redis.exceptions.RedisError as exc:
            print(f"Redis connection error: {exc}")
            time.sleep(5)
        except psycopg.Error as exc:
            print(f"Postgres error: {exc}")
            time.sleep(5)
        except Exception as exc:
            print(f"Unexpected error: {exc}")
            time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()

    if args.healthcheck:
        sys.exit(healthcheck())

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    if not REDIS_URL or not DATABASE_URL:
        print("REDIS_URL and DATABASE_URL must be configured.")
        sys.exit(1)

    dispatch_loop()
