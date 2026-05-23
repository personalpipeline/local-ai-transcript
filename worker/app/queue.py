import json
import os
import time
from typing import Any, Dict, Optional

import redis

from .db import get_db_connection, update_job_status
from .logger import setup_logging
from .models import JobPayload, JobState
from .utils import get_env, serialize_json_safe

logger = setup_logging()


def get_redis_client() -> redis.Redis:
    redis_url = get_env("REDIS_URL", required=True)
    return redis.Redis.from_url(redis_url, decode_responses=True)


def parse_job_payload(payload: str) -> JobPayload:
    payload_obj = json.loads(payload)
    return JobPayload(
        job_id=payload_obj["job_id"],
        recording_url=payload_obj["recording_url"],
        recording_id=payload_obj.get("recording_id", payload_obj["job_id"]),
        metadata=payload_obj.get("metadata", {}),
        retry_count=int(payload_obj.get("retry_count", 0)),
    )


def claim_next_job(redis_client: redis.Redis) -> Optional[JobPayload]:
    queue_name = get_env("JOB_QUEUE_NAME", "job_queue")
    item = redis_client.brpop(queue_name, timeout=10)
    if not item:
        return None

    _, payload = item
    if not payload:
        return None

    return parse_job_payload(payload)


def publish_job_again(redis_client: redis.Redis, job_payload: JobPayload) -> None:
    queue_name = get_env("JOB_QUEUE_NAME", "job_queue")
    job_payload.retry_count += 1
    redis_client.lpush(queue_name, json.dumps(serialize_json_safe(job_payload.__dict__)))


def mark_job_processing(job_id: str) -> None:
    with get_db_connection() as conn:
        update_job_status(conn, job_id, JobState.DOWNLOADING.value)


def update_job_state(job_id: str, state: JobState, error_message: Optional[str] = None, retry_count: Optional[int] = None) -> None:
    with get_db_connection() as conn:
        update_job_status(
            conn,
            job_id,
            state.value,
            error_message=error_message,
            retry_count=retry_count,
        )


def heartbeat(job_id: str) -> None:
    with get_db_connection() as conn:
        update_job_status(conn, job_id, JobState.TRANSCRIBING.value, heartbeat=True)


def should_retry(job_payload: JobPayload, max_retries: int) -> bool:
    return job_payload.retry_count < max_retries
