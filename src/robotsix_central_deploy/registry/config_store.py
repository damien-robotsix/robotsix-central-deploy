"""Persistent store for dynamically-onboarded ComponentConfig entries.

Provides a JSON-backed store with async serialisation safety.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from robotsix_central_deploy.registry.models import ComponentConfig

logger = logging.getLogger(__name__)


class ComponentConfigStore:
    """Persists ``ComponentConfig`` entries to a JSON file on disk.

    Designed for concurrent access from async handlers — writes are
    serialised via an ``asyncio.Lock``.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()

    def _load(self) -> dict[str, ComponentConfig]:
        if not self._path.exists():
            return {}
        try:
            raw: dict[str, Any] = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.error(
                "ComponentConfigStore: failed to read %s — %s; treating store as empty",
                self._path,
                exc,
            )
            return {}
        configs: dict[str, ComponentConfig] = {}
        for k, v in raw.items():
            try:
                configs[k] = ComponentConfig.model_validate(v)
            except ValidationError as exc:
                logger.warning(
                    "ComponentConfigStore: skipping entry %r — validation error: %s",
                    k,
                    exc,
                )
        return configs

    def _save(self, configs: dict[str, ComponentConfig]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps({k: v.model_dump() for k, v in configs.items()}, indent=2),
            encoding="utf-8",
        )

    def get(self, id: str) -> ComponentConfig | None:
        return self._load().get(id)

    async def put(self, config: ComponentConfig) -> None:
        async with self._lock:
            configs = self._load()
            configs[config.id] = config
            self._save(configs)

    def register(self, config: ComponentConfig) -> None:
        """Synchronous register — for test fixtures and bootstrap before the event loop.

        Skips the asyncio lock because it's only safe before the loop starts.
        For normal async context use ``put`` instead.
        """
        configs = self._load()
        configs[config.id] = config
        self._save(configs)

    async def delete(self, id: str) -> bool:
        """Delete the stored ComponentConfig for *id* under the store lock; return True if an entry was removed, False if none existed.

        Returns:
            bool: ``True`` if the entry existed and was removed, ``False`` if
                *id* was absent (a silent no-op, not an error). Writes are
                serialised under the lock shared with ``put``.
        """
        async with self._lock:
            configs = self._load()
            if id not in configs:
                return False
            del configs[id]
            self._save(configs)
            return True

    def all(self) -> list[ComponentConfig]:
        return list(self._load().values())
