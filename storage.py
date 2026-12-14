"""Persistent storage for per-session (UMO) model group bindings."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Dict, Optional


class SessionGroupStore:
    """Stores mapping from unified_msg_origin (UMO) to selected group_name."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._file_path = self._data_dir / "session_groups.json"
        self._lock = asyncio.Lock()
        self._bindings: Dict[str, str] = {}
        self._load_sync()

    def _load_sync(self) -> None:
        if not self._file_path.exists():
            self._bindings = {}
            return
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._bindings = {
                    str(k): str(v).strip().lower()
                    for k, v in raw.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()
                }
            else:
                self._bindings = {}
        except Exception:
            self._bindings = {}

    def _save_sync(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self._file_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self._bindings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._file_path)

    def get(self, umo: str) -> Optional[str]:
        if not umo:
            return None
        return self._bindings.get(umo)

    async def set(self, umo: str, group_name: str) -> None:
        if not umo:
            return
        normalized = group_name.strip().lower()
        async with self._lock:
            self._bindings[umo] = normalized
            await asyncio.to_thread(self._save_sync)

    async def remove(self, umo: str) -> bool:
        if not umo:
            return False
        async with self._lock:
            existed = umo in self._bindings
            if existed:
                del self._bindings[umo]
                await asyncio.to_thread(self._save_sync)
            return existed

    async def remove_group_references(self, group_name: str) -> int:
        target = group_name.strip().lower()
        async with self._lock:
            to_delete = [k for k, v in self._bindings.items() if v == target]
            for k in to_delete:
                del self._bindings[k]
            if to_delete:
                await asyncio.to_thread(self._save_sync)
            return len(to_delete)

    def count_by_group(self, group_name: str) -> int:
        target = group_name.strip().lower()
        return sum(1 for v in self._bindings.values() if v == target)

    def snapshot(self) -> Dict[str, str]:
        return dict(self._bindings)
