# Local AI Worker Architecture

## 1. Local Architecture Diagram

```mermaid
flowchart TD
  A[EC2 Orchestration Layer] -->|Redis/Postgres over Tailscale| B[Local Worker Node]
  B --> C[Redis Queue Poller]
  C --> D[Download Recording]
  D --> E[FFmpeg Audio Extraction]
  E --> F[Faster-Whisper Transcription]
  F --> G[PostgreSQL Transcript Persistence]
  F --> H[Redis Job Status Update]
  B --> I[Tailscale Private Network]
  B --> J[Optional Ollama Local Model Runtime]
```

## 2. docker-compose.yml

The local Compose stack is intentionally minimal and private:
- `worker-transcribe`: CPU-based transcription worker
- `tailscale`: secure private networking to EC2-managed Redis/Postgres

The worker does not expose public ports.

## 3. Worker Container Design

### Image base
- `python:3.12-slim`
- `ffmpeg` installed for audio extraction
- `faster-whisper` installed for local CPU transcription
- `psycopg[binary]` for PostgreSQL persistence
- `redis` for queue polling
- `python-dotenv` for environment-driven configuration
- Optional `ollama` CLI support if local model runtime is required later

### Container responsibilities
- Poll Redis for queued jobs
- Download remote media to `./worker/data`
- Extract audio with FFmpeg into a normalized WAV file
- Transcribe via Faster-Whisper using a CPU model
- Persist transcript metadata and text to PostgreSQL
- Update Redis job queue status
- Emit health and retry behavior through environment-configurable settings

### Worker runtime behavior
- Loop with blocking Redis queue read (`BRPOP`) or short poll
- Mark job `processing` immediately before heavy work
- Persist records atomically where possible
- Keep audio extraction separate from transcription logic
- Use a local temp path under `/app/data` for media and audio

## 4. Queue Processing Flow

1. Worker polls Redis `job_queue` (or configured `JOB_QUEUE_NAME`).
2. On job arrival, the worker parses job payload:
   - `job_id`
   - `recording_url`
   - `metadata`
3. Worker updates job status to `processing`.
4. Media is downloaded from the recording URL.
5. FFmpeg extracts a normalized audio track from the media.
6. Faster-Whisper transcribes the extracted audio.
7. Transcript is saved into PostgreSQL `transcripts` table.
8. `job_queue` row is updated to `completed`, or `failed` if errors occur.

## 5. DB Integration Plan

### Environment variables
- `DATABASE_URL`
- `REDIS_URL`
- `JOB_QUEUE_NAME`
- `RECORDINGS_TABLE`
- `TRANSCRIPTS_TABLE`
- `MAX_RETRIES`
- `RETRY_BACKOFF_SECONDS`

### Tables
- `recordings`
  - `recording_id`
  - `job_id`
  - `source_url`
  - `local_path`
  - `duration_seconds`
  - `mime_type`
  - `created_at`

- `transcripts`
  - `transcript_id`
  - `job_id`
  - `recording_id`
  - `transcript_text`
  - `language`
  - `model_name`
  - `segments`
  - `duration_seconds`
  - `created_at`

- `job_queue`
  - `job_id`
  - `status` (`pending`, `processing`, `completed`, `failed`)
  - `retry_count`
  - `last_error`
  - `updated_at`
  - `payload`

### Persistence strategy
- Use PostgreSQL for durable metadata and transcripts.
- Keep raw media files off database and on local disk only.
- Use Redis strictly for queue state and transient worker coordination.
- Update status in the database after each major step.

## 6. Failure / Retry Strategy

- Use `MAX_RETRIES` and `RETRY_BACKOFF_SECONDS`.
- On transient failures, increment `retry_count` and re-queue or delay retry.
- On permanent failures, set job status to `failed` and write `last_error`.
- Do not persist partial transcripts unless the full transcription completes.
- Keep a safe cleanup path for temporary audio files.
- Use Redis queue semantics to avoid duplicate processing.

## 7. Resource Usage Expectations

- CPU-bound transcription only; no GPU drivers installed.
- Recommended container limits: `1 CPU` and `2GB` RAM for baseline.
- Memory usage depends on model size:
  - `small`: ~2–4 GB RAM
  - `medium`: ~4–8 GB RAM
  - `large`: 8+ GB RAM
- Disk usage: temporary media + extracted audio, typically `50–200 MB` per recording.
- FFmpeg and faster-whisper operate locally with low external bandwidth usage.

## 8. Future Scaling Recommendations

- Add additional local worker instances for parallel queue throughput.
- Split `download` / `extract` / `transcribe` into dedicated service layers if needed.
- Use Redis streams or a worker coordination layer for higher concurrency.
- If local machines gain GPUs later, add a GPU worker pool separate from CPU workers.
- Keep metadata persistence centralized in PostgreSQL while scaling compute horizontally.
- Maintain Tailscale or private networking for all cross-host service connectivity.
