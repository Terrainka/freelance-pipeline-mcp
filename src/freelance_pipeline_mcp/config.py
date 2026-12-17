"""Settings from environment variables. See .env.example."""

from __future__ import annotations

import os
from collections.abc import Mapping

from .storage import SQLiteStorage, Storage, StorageError


def storage_from_env(env: Mapping[str, str] = os.environ) -> Storage:
    kind = env.get("FPM_STORAGE", "sheets").strip().lower()
    if kind == "sqlite":
        return SQLiteStorage(env.get("FPM_SQLITE_PATH") or "pipeline.db")
    if kind != "sheets":
        raise StorageError(f"FPM_STORAGE must be 'sheets' or 'sqlite', got {kind!r}")
    if not env.get("FPM_SPREADSHEET_ID"):
        raise StorageError("Set FPM_SPREADSHEET_ID (see .env.example)")
    from .storage.sheets import SheetsStorage

    # Without a key file the server uses the identity it runs as: on Cloud Run, the service's
    # own service account, so no key ever goes into the image or the environment.
    return SheetsStorage.connect(env["FPM_SPREADSHEET_ID"], env.get("FPM_GOOGLE_CREDENTIALS") or None)
