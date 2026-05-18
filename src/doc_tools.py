from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Tuple, Union


@dataclass
class DocChunk:
    file_path: str
    chunk_id: int
    text: str


class DocumentTools:
    def __init__(self, root_dir: Union[str, List[str]], chunk_size: int = 1200) -> None:
        self.root_dirs = [root_dir] if isinstance(root_dir, str) else root_dir
        self.chunk_size = chunk_size
        self._chunks: List[DocChunk] = []
        self._build_index()

    def _build_index(self) -> None:
        supported = {".txt", ".md", ".json", ".csv"}
        for root_dir in self.root_dirs:
            if not os.path.isdir(root_dir):
                continue
            for current_root, _, files in os.walk(root_dir):
                for name in sorted(files):
                    path = os.path.join(current_root, name)
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in supported:
                        continue
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            content = f.read().strip()
                    except Exception:
                        continue
                    if not content:
                        continue
                    rel_name = os.path.relpath(path, root_dir).replace("\\", "/")
                    file_id = f"{os.path.basename(root_dir)}/{rel_name}"
                    chunk_id = 0
                    for start in range(0, len(content), self.chunk_size):
                        text = content[start : start + self.chunk_size]
                        self._chunks.append(DocChunk(file_path=file_id, chunk_id=chunk_id, text=text))
                        chunk_id += 1

    def list_files(self) -> List[str]:
        return sorted(set(chunk.file_path for chunk in self._chunks))

    def search(self, query: str, limit: int = 8) -> List[Tuple[str, int, str]]:
        q = query.strip().lower()
        if not q:
            return []
        tokens = [t for t in re.split(r"\s+", q) if t]
        scored: List[Tuple[int, DocChunk]] = []
        for chunk in self._chunks:
            text_low = chunk.text.lower()
            score = sum(text_low.count(tok) for tok in tokens)
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda x: x[0], reverse=True)
        out: List[Tuple[str, int, str]] = []
        for _, chunk in scored[:limit]:
            preview = chunk.text[:220].replace("\n", " ")
            out.append((chunk.file_path, chunk.chunk_id, preview))
        return out

    def read_chunk(self, file_name: str, chunk_id: int) -> str:
        for chunk in self._chunks:
            if chunk.file_path == file_name and chunk.chunk_id == chunk_id:
                return chunk.text
        return ""


def parse_tool_command(text: str) -> Dict[str, str]:
    cmd: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        cmd[key.strip().upper()] = value.strip()
    return cmd


def format_tool_result(result: str) -> str:
    return f"TOOL_RESULT:\n{result}"
