"""SQLite storage: try the server, or run the tests, without a Google account."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..models import SheetSpec
from .base import Row, StorageError


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SQLiteStorage:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # One connection per call: tool calls run in different threads.
        connection = sqlite3.connect(self._path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                raise StorageError("The database is empty. Run: freelance-pipeline-mcp init") from exc
            raise
        finally:
            connection.close()

    def init(self, sheets: list[SheetSpec]) -> list[str]:
        done = []
        with self._connect() as db:
            for sheet in sheets:
                existing = {r["name"] for r in db.execute(f"PRAGMA table_info({_q(sheet.name)})")}
                if not existing:
                    columns = ", ".join(_q(c) + (" PRIMARY KEY" if c == sheet.key else "") for c in sheet.columns)
                    db.execute(f"CREATE TABLE {_q(sheet.name)} ({columns})")
                    done.append(f"created {sheet.name}")
                    continue
                for column in sheet.columns:
                    if column not in existing:
                        db.execute(f"ALTER TABLE {_q(sheet.name)} ADD COLUMN {_q(column)}")
                        done.append(f"added column {sheet.name}.{column}")
        return done

    def read(self, sheet: SheetSpec) -> list[Row]:
        with self._connect() as db:
            return [dict(r) for r in db.execute(f"SELECT * FROM {_q(sheet.name)} ORDER BY rowid")]

    def append(self, sheet: SheetSpec, row: Row) -> None:
        columns = ", ".join(map(_q, row))
        marks = ", ".join("?" * len(row))
        with self._connect() as db:
            try:
                db.execute(f"INSERT INTO {_q(sheet.name)} ({columns}) VALUES ({marks})", list(row.values()))
            except sqlite3.IntegrityError as exc:
                raise StorageError(f"{sheet.name}: a row with key {row.get(sheet.key)!r} already exists") from exc

    def append_many(self, sheet: SheetSpec, rows: list[Row]) -> None:
        for row in rows:  # one transaction per row is fine for local imports
            self.append(sheet, row)

    def update(self, sheet: SheetSpec, key: str, values: Row) -> None:
        assignments = ", ".join(f"{_q(c)} = ?" for c in values)
        with self._connect() as db:
            cursor = db.execute(
                f"UPDATE {_q(sheet.name)} SET {assignments} WHERE {_q(sheet.key)} = ?", [*values.values(), key]
            )
            if cursor.rowcount == 0:
                raise StorageError(f"{sheet.name}: no row with key {key!r}")
