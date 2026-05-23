import os
from pathlib import Path
from typing import Tuple

import requests

from .logger import setup_logging
from .utils import calculate_sha256, safe_mkdir

logger = setup_logging()


def download_media(source_url: str, destination_dir: str, recording_id: str) -> Tuple[str, str]:
    safe_mkdir(destination_dir)
    output_path = os.path.join(destination_dir, f"{recording_id}.media")

    with requests.get(source_url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(output_path, "wb") as media_file:
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                media_file.write(chunk)

    content_hash = calculate_sha256(output_path)
    logger.info("download.complete", recording_id=recording_id, path=output_path, hash=content_hash)
    return output_path, content_hash


def get_local_media_path(data_dir: str, recording_id: str) -> str:
    return os.path.join(safe_mkdir(data_dir), f"{recording_id}.media")


def cleanup_media_file(media_path: str) -> None:
    if Path(media_path).exists():
        Path(media_path).unlink()
        logger.info("download.cleanup", path=media_path)
