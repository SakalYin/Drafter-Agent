from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

import requests

from .settings import Settings


class LLMClient(Protocol):
    def generate(self, system_prompt: str, user_prompt: str) -> str:
        ...


@dataclass
class OllamaClient:
    base_url: str
    model: str
    temperature: float
    max_tokens: int

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        url = f"{self.base_url.rstrip('/')}/api/generate"
        prompt = f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}"
        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": self.temperature,
                "num_predict": self.max_tokens,
            },
        }
        resp = requests.post(url, json=payload, timeout=180)
        resp.raise_for_status()
        data = resp.json()
        return data.get("response", "").strip()


@dataclass
class LlamaCppOpenAIClient:
    base_url: str
    model: str
    api_key: str
    temperature: float
    max_tokens: int

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        url = f"{self.base_url.rstrip('/')}/v1/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        resp = requests.post(url, headers=headers, data=json.dumps(payload), timeout=180)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            return ""
        return choices[0].get("message", {}).get("content", "").strip()


def build_client(settings: Settings) -> LLMClient:
    if settings.provider == "ollama":
        return OllamaClient(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
        )

    if settings.provider in {"llamacpp", "llama.cpp"}:
        return LlamaCppOpenAIClient(
            base_url=settings.llamacpp_base_url,
            model=settings.llamacpp_model,
            api_key=settings.llamacpp_api_key,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
        )

    raise ValueError(f"Unsupported provider: {settings.provider}")
