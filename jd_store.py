# =============================================================================
# jd_store.py
# Simple JSON-file-backed Job Description store.
# Persists JDs keyed by role_id so the hiring pipeline can load them
# independently of when HR created them.
# =============================================================================

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("jd_store")

_STORE_PATH = Path(os.getenv("JD_STORE_PATH", "./jd_store.json"))


class JDStore:
    """
    Thread-safe (single-process) JSON file store for Job Descriptions.

    Each entry is a dict produced by the Job Role Creation Agent and
    keyed by its `role_id` field.
    """

    def __init__(self, path: Path = _STORE_PATH) -> None:
        self._path = path
        self._data: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ── Internal I/O ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        if self._path.exists():
            try:
                self._data = json.loads(self._path.read_text(encoding="utf-8"))
                logger.info("JDStore: loaded %d JDs from %s", len(self._data), self._path)
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("JDStore: failed to load %s – %s; starting empty", self._path, exc)
                self._data = {}
        else:
            logger.info("JDStore: no store file at %s — starting empty", self._path)

    def _save(self) -> None:
        try:
            self._path.write_text(
                json.dumps(self._data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.error("JDStore: failed to save to %s – %s", self._path, exc)

    # ── Public API ────────────────────────────────────────────────────────────

    def save(self, jd: Dict[str, Any]) -> str:
        """
        Persist a JD dict.  The `role_id` field is used as the key.
        Returns the role_id.
        """
        role_id: str = jd.get("role_id", "")
        if not role_id:
            raise ValueError("JD must have a non-empty 'role_id' field")
        self._data[role_id] = jd
        self._save()
        logger.info("JDStore: saved role_id=%s", role_id)
        return role_id

    def get(self, role_id: str) -> Optional[Dict[str, Any]]:
        """Return the JD for role_id, or None if not found."""
        return self._data.get(role_id)

    def list_all(self) -> List[Dict[str, Any]]:
        """Return all stored JDs as a list."""
        return list(self._data.values())

    def delete(self, role_id: str) -> bool:
        """Remove a JD by role_id.  Returns True if it existed."""
        existed = role_id in self._data
        if existed:
            del self._data[role_id]
            self._save()
            logger.info("JDStore: deleted role_id=%s", role_id)
        return existed

    def exists(self, role_id: str) -> bool:
        return role_id in self._data

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"JDStore(path={self._path}, entries={len(self._data)})"


# Module-level singleton used by all services
jd_store = JDStore()
