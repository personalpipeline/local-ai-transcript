#!/usr/bin/env python3
"""Adapted worker that polls PostgreSQL job_queue + provides HTTP upload endpoint over Tailscale."""

import argparse
import json
import mimetypes
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, Optional

import psycopg
from faster_whisper import WhisperModel

DATABASE_URL = os.environ.get("DATABASE_URL", "")
JOB_QUEUE_NAME = os.environ.get("JOB_QUEUE_NAME", "job_queue")
RECORDINGS_TABLE = os.environ.get("RECORDINGS_TABLE", "recordings")
TRANSCRIPTS_TABLE = os.environ.get("TRANSCRIPTS_TABLE", "transcripts")
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
MODEL_NAME = os.environ.get("MODEL_NAME", "small")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
UPLOAD_PORT = int(os.environ.get("UPLOAD_PORT", "8088"))
CALLBACK_URL = os.environ.get("CALLBACK_URL", "http://100.90.176.100:5050/api/transcription-callback")

shutdown_requested = False


def log(level: str, event: str, **kwargs):
    record = {"level": level, "event": event, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    record.update(kwargs)
    print(json.dumps(record), flush=True)


def signal_handler(signum, frame):
    global shutdown_requested
    shutdown_requested = True
    log("info", "worker.shutdown.requested", signal=signum)


def get_db() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, autocommit=True)


def fetch_queued_job(conn) -> Optional[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {JOB_QUEUE_NAME}
                SET status = 'running', started_at = NOW()
                WHERE id = (
                    SELECT id FROM {JOB_QUEUE_NAME}
                    WHERE status = 'queued' AND job_type = 'transcribe'
                    ORDER BY priority DESC, created_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, recording_id, job_type, retry_count"""
        )
        row = cur.fetchone()
        if row:
            return {"id": row[0], "recording_id": row[1], "job_type": row[2], "retry_count": row[3]}
    return None


def get_recording_source(conn, recording_id: int) -> Optional[Dict[str, str]]:
    """Fetch file_path, file_name, and source from the recordings table."""
    with conn.cursor() as cur:
        cur.execute("SELECT file_path, file_name, source FROM recordings WHERE id = %s", (recording_id,))
        row = cur.fetchone()
        if row:
            return {"file_path": row[0] or "", "file_name": row[1] or "unknown.m4a", "source": row[2] or ""}
        return None


def download_audio(remote_path: str, local_dir: str, filename: str) -> str:
    """Download audio from EC2 via Tailscale over HTTP (served by a simple server on EC2)."""
    os.makedirs(local_dir, exist_ok=True)
    local_path = os.path.join(local_dir, filename)

    # Try HTTP first (port 8089 serves ~/recordings/ on EC2)
    url = f"http://100.90.176.100:8089/{os.path.basename(remote_path)}"
    try:
        urllib.request.urlretrieve(url, local_path)
        log("info", "worker.audio.downloaded", url=url, size=os.path.getsize(local_path))
        return local_path
    except Exception as e:
        log("warning", "worker.audio.http_fallback", error=str(e))
        # Fallback: try SCP via host
        host_local_path = f"/home/lenovo/recordings/{filename}"
        subprocess.run(
            ["scp", "-i", "/home/lenovo/.ssh/hermes-key.pem",
             f"ubuntu@100.90.176.100:{remote_path}", host_local_path],
            capture_output=True, text=True, timeout=60
        )
        if os.path.exists(host_local_path):
            log("info", "worker.audio.scp_downloaded", path=host_local_path)
            return host_local_path
        raise RuntimeError(f"Failed to download {remote_path}")


def transcribe(audio_path: str) -> Dict[str, Any]:
    log("info", "transcribe.start", path=audio_path, model=MODEL_NAME)
    model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
    segments, info = model.transcribe(audio_path, beam_size=5, temperature=0.0)

    text_parts = []
    all_segments = []
    for seg in segments:
        text_parts.append(seg.text)
        all_segments.append({"id": all_segments.__len__(), "start": seg.start, "end": seg.end, "text": seg.text})

    full_text = " ".join(text_parts)
    duration = get_audio_duration(audio_path)
    log("info", "transcribe.complete", text_len=len(full_text), segments=len(all_segments), language=info.language)
    return {"text": full_text, "segments": all_segments, "language": info.language or "en", "duration": duration}


def get_audio_duration(path: str) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
         "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=30
    )
    return float(result.stdout.strip())


def save_transcript(conn, recording_id: int, result: Dict[str, Any], job_id: int):
    """POST transcription result to EC2 callback endpoint instead of writing to DB directly."""
    payload = {
        "recording_id": recording_id,
        "text": result["text"],
        "language": result.get("language", "en"),
        "model_used": f"faster-whisper-{MODEL_NAME}",
    }
    log("info", "worker.callback.sending", url=CALLBACK_URL, recording_id=recording_id)
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(CALLBACK_URL, data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            log("info", "worker.callback.success", recording_id=recording_id, status=resp.status, response=body)
        # Mark job completed in queue
        with conn.cursor() as cur:
            cur.execute(f"""UPDATE {JOB_QUEUE_NAME} SET status = 'completed', completed_at = NOW() WHERE id = %s""", (job_id,))
    except Exception as e:
        log("error", "worker.callback.failed", recording_id=recording_id, error=str(e))
        raise


def healthcheck() -> int:
    if not DATABASE_URL:
        log("error", "healthcheck.missing_env", var="DATABASE_URL")
        return 1
    try:
        conn = get_db()
        conn.close()
    except Exception as e:
        log("error", "healthcheck.db_failed", error=str(e))
        return 1
    return 0


# ─── HTTP Upload Server ──────────────────────────────────────────────────────

def parse_multipart(body: bytes, boundary: bytes) -> Dict[str, Any]:
    """Simple multipart/form-data parser without cgi module."""
    parts = {}
    # Split by boundary
    for chunk in body.split(b"--" + boundary):
        if not chunk or chunk in (b"\r\n", b"\r\n--\r\n", b"--\r\n"):
            continue
        # Headers end at \r\n\r\n
        if b"\r\n\r\n" not in chunk:
            continue
        header_bytes, content = chunk.split(b"\r\n\r\n", 1)
        # Strip trailing \r\n
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers = header_bytes.decode("utf-8", errors="replace")
        # Extract name and filename from Content-Disposition
        name_match = re.search(r'name="([^"]*)"', headers)
        filename_match = re.search(r'filename="([^"]*)"', headers)
        field_name = name_match.group(1) if name_match else None
        if field_name:
            if filename_match:
                parts[field_name] = {"filename": filename_match.group(1), "data": content}
            else:
                parts[field_name] = content.decode("utf-8", errors="replace")
    return parts


class UploadHandler(BaseHTTPRequestHandler):
    """Handles POST /upload from EC2 to push audio files over Tailscale."""

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok"}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/upload":
            self._handle_upload()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_upload(self):
        content_type = self.headers.get("Content-Type", "")
        content_length = int(self.headers.get("Content-Length", 0))

        if "multipart/form-data" not in content_type:
            log("warning", "upload.invalid_content_type", content_type=content_type)
            self._json_response(400, {"error": "Expected multipart/form-data"})
            return

        # Extract boundary
        boundary_match = re.search(r'boundary="?([^";\s]+)"?', content_type)
        if not boundary_match:
            # Try without quotes
            boundary_match = re.search(r'boundary=([^\s;]+)', content_type)
        if not boundary_match:
            self._json_response(400, {"error": "Missing boundary"})
            return

        try:
            body = self.rfile.read(content_length)
        except Exception as e:
            log("error", "upload.read_failed", error=str(e))
            self._json_response(500, {"error": f"Read failed: {e}"})
            return

        parts = parse_multipart(body, boundary_match.group(1).encode())
        file_part = parts.get("file")
        if not file_part or "data" not in file_part:
            self._json_response(400, {"error": "Missing 'file' field"})
            return

        filename = file_part["filename"] or f"upload_{int(time.time())}.m4a"
        audio_data = file_part["data"]

        # Pick up optional metadata
        source = parts.get("source", {}).get("data", b"").decode("utf-8", errors="replace") if isinstance(parts.get("source"), dict) else parts.get("source", "phone")
        google_drive_id = parts.get("google_drive_id", {}).get("data", b"").decode("utf-8", errors="replace") if isinstance(parts.get("google_drive_id"), dict) else parts.get("google_drive_id", None)

        # Save to recordings dir (organized by date)
        today = time.strftime("%Y-%m-%d")
        date_dir = os.path.join(DATA_DIR, "uploads", today)
        os.makedirs(date_dir, exist_ok=True)

        # Sanitize filename
        safe_name = re.sub(r'[^\w\-\.\(\) ]', '_', filename)
        local_path = os.path.join(date_dir, safe_name)

        # Avoid overwrite
        counter = 1
        while os.path.exists(local_path):
            name, ext = os.path.splitext(safe_name)
            local_path = os.path.join(date_dir, f"{name}_{counter}{ext}")
            counter += 1

        with open(local_path, "wb") as f:
            f.write(audio_data)

        file_size = os.path.getsize(local_path)
        log("info", "upload.saved", path=local_path, size=file_size, filename=safe_name)

        # Register in DB and queue job
        try:
            conn = get_db()
            with conn.cursor() as cur:
                # Insert into recordings table
                cur.execute(
                    f"""INSERT INTO {RECORDINGS_TABLE}
                        (file_name, file_path, google_drive_id, file_size_bytes, source, status)
                        VALUES (%s, %s, %s, %s, %s, 'pending')
                        RETURNING id""",
                    (
                        safe_name, local_path,
                        google_drive_id if google_drive_id and google_drive_id.strip() else None,
                        file_size, source
                    )
                )
                row = cur.fetchone()
                recording_id = row[0] if row else None

                if recording_id:
                    # Queue a transcribe job
                    cur.execute(
                        f"""INSERT INTO {JOB_QUEUE_NAME}
                            (recording_id, job_type, status)
                            VALUES (%s, 'transcribe', 'queued')""",
                        (recording_id,)
                    )
                    log("info", "upload.queued", recording_id=recording_id)
                    self._json_response(200, {
                        "status": "accepted",
                        "recording_id": recording_id,
                        "path": local_path,
                        "size": file_size
                    })
                else:
                    self._json_response(500, {"error": "Failed to create recording record"})
            conn.close()
        except Exception as e:
            log("error", "upload.db_error", error=str(e))
            self._json_response(500, {"error": f"DB error: {e}"})

    def _json_response(self, status: int, data: dict):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, format, *args):
        log("access", "http.access", path=self.path, method=self.command, addr=self.client_address[0])


def run_upload_server():
    """Run the HTTP upload server in a background thread."""
    # Bind to 0.0.0.0 so docker networking + tailscale can reach it
    server = HTTPServer(("0.0.0.0", UPLOAD_PORT), UploadHandler)
    server.timeout = 1.0  # check shutdown_requested periodically
    log("info", "upload.server.start", port=UPLOAD_PORT)
    while not shutdown_requested:
        server.handle_request()
    server.server_close()
    log("info", "upload.server.stopped")


# ─── Worker ───────────────────────────────────────────────────────────────────

def run_worker():
    log("info", "worker.start", data_dir=DATA_DIR)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    os.makedirs(DATA_DIR, exist_ok=True)

    # Start HTTP upload server in background thread
    upload_thread = threading.Thread(target=run_upload_server, daemon=True)
    upload_thread.start()

    while not shutdown_requested:
        try:
            conn = get_db()
            job = fetch_queued_job(conn)
            if not job:
                conn.close()
                time.sleep(POLL_INTERVAL)
                continue

            job_id = job["id"]
            recording_id = job["recording_id"]
            log("info", "worker.job.claimed", job_id=job_id, recording_id=recording_id)

            rec_info = get_recording_source(conn, recording_id)
            if not rec_info or not rec_info.get("file_path"):
                log("error", "worker.job.no_file", job_id=job_id, recording_id=recording_id)
                with conn.cursor() as cur:
                    cur.execute(
                        f"""UPDATE {JOB_QUEUE_NAME} SET status = 'failed', error_message = 'No file path' WHERE id = %s""",
                        (job_id,))
                conn.close()
                continue

            local_audio = rec_info["file_path"]
            # If file is on EC2 (source=google_drive or not already local), download it
            if not os.path.exists(local_audio):
                local_audio = download_audio(
                    rec_info["file_path"],
                    os.path.join(DATA_DIR, "incoming"),
                    rec_info["file_name"]
                )

            # Transcribe
            result = transcribe(local_audio)

            # Save results
            save_transcript(conn, recording_id, result, job_id)

            # Cleanup
            os.remove(local_audio)
            conn.close()

        except Exception as e:
            log("error", "worker.loop.error", error=str(e))
            time.sleep(5)

    log("info", "worker.stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()

    if args.healthcheck:
        sys.exit(healthcheck())

    run_worker()
