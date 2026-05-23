import hashlib
import os
from pathlib import Path
from typing import Any, Dict, Optional


def get_env(key: str, default: Optional[str] = None, required: bool = False) -> str:
    value = os.getenv(key, default)
    if required and not value:
        raise EnvironmentError(f"Missing required environment variable: {key}")
    return value or ""


def safe_mkdir(path: str) -> str:
    Path(path).mkdir(parents=True, exist_ok=True)
    return path


def calculate_sha256(file_path: str) -> str:
    hash_obj = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(8192), b""):
            hash_obj.update(chunk)
    return hash_obj.hexdigest()


def normalize_path(*path_segments: str) -> str:
    return os.path.abspath(os.path.join(*path_segments))


def serialize_json_safe(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {k: (v if isinstance(v, (str, int, float, bool, type(None))) else str(v)) for k, v in payload.items()}
