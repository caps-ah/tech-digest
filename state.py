"""State management for seen.json (deduplication across runs)."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from models import DigestItem, Item


class SeenState:
    """Tracks previously processed item links with UTC ISO-8601 timestamps."""

    def __init__(self, entries: dict[str, str] | None = None) -> None:
        self._entries: dict[str, str] = dict(entries or {})

    @classmethod
    def load(cls, path: Path) -> SeenState:
        """Load seen.json if it exists; otherwise return an empty state."""
        if not path.exists():
            return cls()
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid seen state format in {path}: expected JSON object")
        entries = {str(k): str(v) for k, v in raw.items()}
        return cls(entries)

    def __len__(self) -> int:
        return len(self._entries)

    def filter_unseen(self, items: list[Item]) -> list[Item]:
        """Return only items whose link has not been seen before."""
        return [item for item in items if item.link not in self._entries]

    def mark_seen(
        self,
        items: Iterable[Item | DigestItem | str],
        now: datetime | None = None,
    ) -> int:
        """Record item links with a UTC timestamp. Returns count of newly added links."""
        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        added = 0
        for item in items:
            link = item if isinstance(item, str) else item.link
            if not link:
                continue
            if link not in self._entries:
                added += 1
            self._entries[link] = ts
        return added

    def prune(self, days: int = 30, now: datetime | None = None) -> int:
        """Remove entries older than `days` days. Returns count removed."""
        cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=days)
        to_remove: list[str] = []
        for link, raw_ts in self._entries.items():
            try:
                parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed < cutoff:
                    to_remove.append(link)
            except ValueError:
                to_remove.append(link)

        for link in to_remove:
            del self._entries[link]
        return len(to_remove)

    def save(self, path: Path) -> None:
        """Atomically persist seen.json (creating parent directories if needed)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".seen_", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._entries, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
