"""Google Sheets storage.

- Columns are matched by header name, so the user may reorder them or add their own.
- Values are written RAW: text like "=IMPORTXML(...)" from a job post stays text and never runs as a formula.
- Rate limits, 5xx and network errors are retried with exponential backoff. An append is not
  idempotent, so before repeating one we check whether the first attempt reached the sheet.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

import gspread
import requests
import google.auth
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError, RefreshError, TransportError
from gspread.utils import DateTimeOption, ValueInputOption, ValueRenderOption, rowcol_to_a1
from tenacity import RetryCallState, Retrying, retry_if_exception, stop_after_attempt, wait_random_exponential

from ..models import SheetSpec
from .base import Cell, Row, StorageError

logger = logging.getLogger(__name__)
T = TypeVar("T")

RETRY_CODES = {429, 500, 502, 503, 504}
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def _is_temporary(exc: BaseException) -> bool:
    if isinstance(exc, gspread.exceptions.APIError):
        return exc.code in RETRY_CODES
    return isinstance(exc, (requests.ConnectionError, requests.Timeout, TransportError))


def _log_retry(state: RetryCallState) -> None:
    exc = state.outcome.exception() if state.outcome else None
    wait = state.next_action.sleep if state.next_action else 0
    logger.warning("Google Sheets attempt %d failed (%s), retrying in %.1fs", state.attempt_number, exc, wait)


class SheetsStorage:
    def __init__(
        self, open_book: Callable[[], gspread.Spreadsheet], *, attempts: int = 5, max_wait: float = 20
    ) -> None:
        # Opened on first use, so a network problem fails one tool call instead of the server start.
        self._open_book = open_book
        self._opened: gspread.Spreadsheet | None = None
        self._attempts = attempts
        self._max_wait = max_wait
        self._worksheets: dict[str, gspread.Worksheet] = {}

    @classmethod
    def connect(cls, spreadsheet_id: str, credentials_path: str | None) -> SheetsStorage:
        """With a key file path, use that key. Without one, use Application Default Credentials."""
        try:
            if credentials_path:
                client = gspread.service_account(filename=credentials_path, scopes=SCOPES)
            else:
                credentials, _ = google.auth.default(scopes=SCOPES)
                client = gspread.Client(auth=credentials)
        except FileNotFoundError as exc:
            raise StorageError(f"Service account key not found: {credentials_path}") from exc
        except DefaultCredentialsError as exc:
            raise StorageError("No Google credentials: set FPM_GOOGLE_CREDENTIALS to a key file") from exc
        except (ValueError, GoogleAuthError) as exc:
            raise StorageError(f"The service account key is not valid: {exc}") from exc
        client.set_timeout(30)
        return cls(lambda: client.open_by_key(spreadsheet_id))

    # --- plumbing ---

    @property
    def _book(self) -> gspread.Spreadsheet:
        if self._opened is None:
            self._opened = self._call(self._open_book)
        return self._opened

    def _call(self, action: Callable[[], T]) -> T:
        try:
            for attempt in Retrying(
                retry=retry_if_exception(_is_temporary),
                stop=stop_after_attempt(self._attempts),
                wait=wait_random_exponential(multiplier=1, max=self._max_wait),
                before_sleep=_log_retry,
                reraise=True,
            ):
                with attempt:
                    return action()
        except gspread.exceptions.APIError as exc:
            raise StorageError(self._explain(exc)) from exc
        except PermissionError as exc:
            raise StorageError("No access: share the spreadsheet with the service account email as Editor") from exc
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise StorageError("Spreadsheet not found: check FPM_SPREADSHEET_ID") from exc
        except RefreshError as exc:
            raise StorageError("Google rejected the service account key: it may be deleted or disabled") from exc
        except (requests.RequestException, GoogleAuthError) as exc:
            raise StorageError(f"Google Sheets is unreachable: {type(exc).__name__}") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _explain(exc: gspread.exceptions.APIError) -> str:
        if exc.code == 403:
            return "No access: share the spreadsheet with the service account email as Editor, and enable the Sheets API"
        if exc.code == 404:
            return "Spreadsheet not found: check FPM_SPREADSHEET_ID"
        if exc.code in RETRY_CODES:
            return f"Google Sheets kept failing with {exc.code}. Nothing more was written; try again in a minute"
        return f"Google Sheets refused the request ({exc.code}): {exc.error.get('message', '')}"

    def _sheet(self, sheet: SheetSpec) -> gspread.Worksheet:
        if sheet.name not in self._worksheets:
            try:
                self._worksheets[sheet.name] = self._call(lambda: self._book.worksheet(sheet.name))
            except gspread.exceptions.WorksheetNotFound as exc:
                raise StorageError(f"No sheet named {sheet.name}. Run: freelance-pipeline-mcp init") from exc
        return self._worksheets[sheet.name]

    def _grid(self, sheet: SheetSpec) -> list[list[Any]]:
        worksheet = self._sheet(sheet)
        return self._call(
            lambda: worksheet.get(
                value_render_option=ValueRenderOption.unformatted,
                date_time_render_option=DateTimeOption.formatted_string,
            )
        )

    def _header(self, sheet: SheetSpec, grid: list[list[Any]]) -> list[str]:
        header = [str(c).strip() for c in grid[0]] if grid else []
        missing = [c for c in sheet.columns if c not in header]
        if missing:
            raise StorageError(
                f"{sheet.name} is missing columns: {', '.join(missing)}. Run: freelance-pipeline-mcp init"
            )
        return header

    @staticmethod
    def _clean(value: Any) -> Cell:
        return None if value == "" else value

    # --- contract ---

    def init(self, sheets: list[SheetSpec]) -> list[str]:
        done = []
        existing = {w.title: w for w in self._call(self._book.worksheets)}
        for sheet in sheets:
            worksheet = existing.get(sheet.name)
            if worksheet is None:
                worksheet = self._call(
                    lambda: self._book.add_worksheet(sheet.name, rows=1000, cols=len(sheet.columns))
                )
                done.append(f"created {sheet.name}")
            header = self._call(lambda: worksheet.row_values(1))
            missing = [c for c in sheet.columns if c not in header]
            if missing:
                width = len(header) + len(missing)
                if width > worksheet.col_count:
                    self._call(lambda: worksheet.resize(cols=width))
                start = rowcol_to_a1(1, len(header) + 1)
                self._call(lambda: worksheet.update([missing], start, raw=True))
                self._call(lambda: worksheet.freeze(rows=1))
                self._call(lambda: worksheet.format("1:1", {"textFormat": {"bold": True}}))
                if header:
                    done.append(f"added columns to {sheet.name}: {', '.join(missing)}")
        self._worksheets.clear()
        return done

    def read(self, sheet: SheetSpec) -> list[Row]:
        grid = self._grid(sheet)
        header = self._header(sheet, grid)
        rows = []
        for values in grid[1:]:
            padded = values + [""] * (len(header) - len(values))
            row = {name: self._clean(value) for name, value in zip(header, padded) if name}
            if row.get(sheet.key) is not None:
                rows.append(row)
        return rows

    def _find(self, sheet: SheetSpec, grid: list[list[Any]], header: list[str], key: str) -> int | None:
        index = header.index(sheet.key)
        for number, values in enumerate(grid[1:], start=2):
            if index < len(values) and str(values[index]) == key:
                return number
        return None

    def append(self, sheet: SheetSpec, row: Row) -> None:
        self.append_many(sheet, [row])

    def append_many(self, sheet: SheetSpec, rows: list[Row]) -> None:
        """One request for all rows. A retry first drops the rows the failed attempt already saved."""
        if not rows:
            return
        worksheet = self._sheet(sheet)
        header = self._header(sheet, self._grid(sheet))
        pending = list(rows)
        tried = False

        def once() -> None:
            nonlocal tried, pending
            if tried:
                index = header.index(sheet.key)
                saved = {str(values[index]) for values in self._grid(sheet)[1:] if index < len(values)}
                pending = [row for row in pending if str(row[sheet.key]) not in saved]
                if len(pending) < len(rows):
                    logger.info("%s: %d rows were saved by the failed attempt", sheet.name, len(rows) - len(pending))
                if not pending:
                    return
            tried = True
            values = [["" if row.get(name) is None else row[name] for name in header] for row in pending]
            worksheet.append_rows(values, value_input_option=ValueInputOption.raw, table_range="A1")

        self._call(once)

    def update(self, sheet: SheetSpec, key: str, values: Row) -> None:
        worksheet = self._sheet(sheet)
        grid = self._grid(sheet)
        header = self._header(sheet, grid)
        number = self._find(sheet, grid, header, key)
        if number is None:
            raise StorageError(f"{sheet.name}: no row with key {key!r}")
        data = [
            {"range": rowcol_to_a1(number, header.index(name) + 1), "values": [["" if value is None else value]]}
            for name, value in values.items()
        ]
        self._call(lambda: worksheet.batch_update(data, raw=True))
