"""Past chat conversations, kept so they can be read again later.

Each conversation is one JSON file in `chats/` next to config.yaml (mode 600, kept out
of git and left alone by deploy/push.sh). Only what the screen shows is stored: the
messages and the draft changes they made, not the model's internal context. A past
conversation can be read again but not continued.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

KEEP = 100  # conversations kept; older ones are removed
TITLE_CHARS = 40
_ID = re.compile(r"^[0-9a-f]{32}$")


def new_id() -> str:
    return uuid.uuid4().hex


def _title(transcript: list[dict]) -> str:
    for m in transcript:
        if m.get("role") == "user" and m.get("text"):
            text = " ".join(str(m["text"]).split())
            return text if len(text) <= TITLE_CHARS else text[: TITLE_CHARS - 1] + "…"
    return "(내용 없음)"


class ChatLog:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    def _path(self, chat_id: str) -> Optional[Path]:
        return self.folder / f"{chat_id}.json" if _ID.match(chat_id or "") else None

    def save(self, chat_id: str, started_at: str, transcript: list[dict]) -> None:
        path = self._path(chat_id)
        if path is None or not transcript:
            return
        data = {
            "id": chat_id,
            "started_at": started_at,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "title": _title(transcript),
            "transcript": transcript,
        }
        with self._lock:
            self.folder.mkdir(mode=0o700, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
            self._prune()

    def _read(self, path: Path) -> Optional[dict]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("transcript"), list) else None

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        files = [p for p in self.folder.glob("*.json") if _ID.match(p.stem)]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

    def _prune(self) -> None:
        for old in self._files()[KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass

    def summaries(self) -> list[dict]:
        out = []
        for p in self._files():
            data = self._read(p)
            if data is None:
                continue
            out.append(
                {
                    "id": p.stem,
                    "title": data.get("title") or _title(data["transcript"]),
                    "started_at": data.get("started_at"),
                    "updated_at": data.get("updated_at"),
                    "messages": sum(1 for m in data["transcript"] if m.get("role") == "user"),
                }
            )
        return out

    def get(self, chat_id: str) -> Optional[dict]:
        path = self._path(chat_id)
        return self._read(path) if path is not None and path.is_file() else None

    def delete(self, chat_id: str) -> bool:
        path = self._path(chat_id)
        if path is None or not path.is_file():
            return False
        with self._lock:
            path.unlink()
        return True
