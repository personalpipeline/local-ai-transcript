import os
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional

import requests

from .utils import get_env


class OllamaError(Exception):
    pass


class LLMClient(ABC):
    @abstractmethod
    def generate(self, prompt: str, model: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def metadata_extract(self, text: str, model: Optional[str] = None) -> Dict[str, Any]:
        raise NotImplementedError


class OllamaClient(LLMClient):
    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = base_url or get_env("OLLAMA_URL", required=True).rstrip("/")
        self.session = requests.Session()

    def _model_endpoint(self, model: str) -> str:
        return f"{self.base_url}/api/models/{model}/predict"

    def generate(self, prompt: str, model: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        model_name = model or "llama2"
        url = self._model_endpoint(model_name)
        payload = {"prompt": prompt, **kwargs}
        response = self.session.post(url, json=payload, timeout=120)
        if response.status_code != 200:
            raise OllamaError(f"Ollama generate failed: {response.status_code} {response.text}")
        return response.json()

    def metadata_extract(self, text: str, model: Optional[str] = None) -> Dict[str, Any]:
        model_name = model or "llama2"
        prompt = f"Extract structured metadata from the following text:\n{text}"
        return self.generate(prompt, model=model_name, max_tokens=512)


def create_ollama_client() -> LLMClient:
    return OllamaClient()
