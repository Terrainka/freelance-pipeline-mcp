"""The storage contract. Swap Google Sheets for a CRM or a database by implementing it."""

from __future__ import annotations

from typing import Protocol

from ..models import SheetSpec

Cell = str | int | float | bool | None
Row = dict[str, Cell]


class StorageError(Exception):
    """A storage failure with a message that is safe and useful to show the user."""


class Storage(Protocol):
    def init(self, sheets: list[SheetSpec]) -> list[str]:
        """Create missing sheets and columns. Never touches existing data. Returns what was done."""
        ...

    def read(self, sheet: SheetSpec) -> list[Row]:
        """All rows, with empty cells as None."""
        ...

    def append(self, sheet: SheetSpec, row: Row) -> None: ...

    def append_many(self, sheet: SheetSpec, rows: list[Row]) -> None:
        """Add many rows in one request, for imports."""
        ...

    def update(self, sheet: SheetSpec, key: str, values: Row) -> None:
        """Change only the given columns of the row with this key."""
        ...
