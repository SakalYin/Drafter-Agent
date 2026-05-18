from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import requests


@dataclass
class TavilyResult:
    title: str
    url: str
    content: str


class TavilyClient:
    def __init__(self, api_key: str, base_url: str = "https://api.tavily.com") -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def enabled(self) -> bool:
        return bool(self.api_key)

    def search(self, query: str, max_results: int = 5) -> List[TavilyResult]:
        if not self.api_key or not query.strip():
            return []

        url = f"{self.base_url}/search"
        payload = {
            "api_key": self.api_key,
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
            "include_answer": False,
            "include_raw_content": False,
        }
        resp = requests.post(url, json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()

        out: List[TavilyResult] = []
        for item in data.get("results", []):
            out.append(
                TavilyResult(
                    title=str(item.get("title", "")),
                    url=str(item.get("url", "")),
                    content=str(item.get("content", "")),
                )
            )
        return out


def extract_web_queries(text: str) -> List[str]:
    queries: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.lower().startswith("web_query:"):
            q = line.split(":", 1)[1].strip()
            if q:
                queries.append(q)
    return queries


def format_web_results(query: str, results: List[TavilyResult]) -> str:
    if not results:
        return f"WEB_RESULTS for '{query}': no results"
    lines = [f"WEB_RESULTS for '{query}':"]
    for i, r in enumerate(results, start=1):
        snippet = " ".join(r.content.split())[:240]
        lines.append(f"{i}. {r.title} | {r.url}")
        lines.append(f"   {snippet}")
    return "\n".join(lines)
