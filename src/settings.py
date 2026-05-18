import os
from dataclasses import dataclass


@dataclass
class Settings:
    provider: str
    ollama_base_url: str
    ollama_model: str
    llamacpp_base_url: str
    llamacpp_model: str
    llamacpp_api_key: str
    temperature: float
    max_tokens: int
    tavily_api_key: str
    tavily_base_url: str
    enable_web_search: bool


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key and key not in os.environ:
                os.environ[key] = value


def load_settings() -> Settings:
    _load_dotenv()
    return Settings(
        provider=os.getenv("LLM_PROVIDER", "ollama").strip().lower(),
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
        ollama_model=os.getenv("OLLAMA_MODEL", "llama3.1:8b"),
        llamacpp_base_url=os.getenv("LLAMACPP_BASE_URL", "http://localhost:8080"),
        llamacpp_model=os.getenv("LLAMACPP_MODEL", "local-model"),
        llamacpp_api_key=os.getenv("LLAMACPP_API_KEY", "not-required"),
        temperature=float(os.getenv("TEMPERATURE", "0.2")),
        max_tokens=int(os.getenv("MAX_TOKENS", "2000")),
        tavily_api_key=os.getenv("TAVILY_API_KEY", ""),
        tavily_base_url=os.getenv("TAVILY_BASE_URL", "https://api.tavily.com"),
        enable_web_search=os.getenv("ENABLE_WEB_SEARCH", "false").strip().lower() in {"1", "true", "yes"},
    )
