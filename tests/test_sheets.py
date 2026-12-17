"""Google Sheets storage against an in-memory spreadsheet that can fail on demand."""

import json

import gspread
import pytest
import requests
from gspread.utils import a1_to_rowcol

from freelance_pipeline_mcp.models import JOBS, SHEETS
from freelance_pipeline_mcp.storage import StorageError
from freelance_pipeline_mcp.storage.sheets import SheetsStorage


def api_error(code):
    response = requests.Response()
    response.status_code = code
    response._content = json.dumps({"error": {"code": code, "message": "boom", "status": "X"}}).encode()
    return gspread.exceptions.APIError(response)


class FakeWorksheet:
    def __init__(self, book, title, cols):
        self.book, self.title, self.col_count, self.grid = book, title, cols, []
        self.append_options = []

    def get(self, **_):
        self.book.maybe_fail("get")
        return [list(row) for row in self.grid]

    def row_values(self, number):
        return list(self.grid[number - 1]) if len(self.grid) >= number else []

    def _put(self, a1, values):
        row, col = a1_to_rowcol(a1)
        while len(self.grid) < row:
            self.grid.append([])
        line = self.grid[row - 1]
        line.extend([""] * (col - 1 + len(values) - len(line)))
        line[col - 1 : col - 1 + len(values)] = values

    def update(self, values, start, raw):
        self._put(start, values[0])

    def batch_update(self, data, raw):
        assert raw is True
        self.book.maybe_fail("batch_update")
        for item in data:
            self._put(item["range"], item["values"][0])

    def append_rows(self, values, value_input_option, table_range):
        self.append_options.append(value_input_option)
        if self.book.saves_then_fails:
            self.book.saves_then_fails = False
            self.grid.extend(list(v) for v in values)
            raise api_error(503)
        self.book.maybe_fail("append_rows")
        self.grid.extend(list(v) for v in values)

    def resize(self, cols):
        self.col_count = cols

    def freeze(self, rows): ...

    def format(self, ranges, style): ...


class FakeBook:
    def __init__(self):
        self.sheets, self.failures, self.saves_then_fails, self.calls = {}, {}, False, 0

    def maybe_fail(self, operation):
        self.calls += 1
        if self.failures.get(operation):
            raise self.failures[operation].pop(0)

    def worksheets(self):
        return list(self.sheets.values())

    def worksheet(self, title):
        if title not in self.sheets:
            raise gspread.exceptions.WorksheetNotFound(title)
        return self.sheets[title]

    def add_worksheet(self, title, rows, cols):
        self.sheets[title] = FakeWorksheet(self, title, cols)
        return self.sheets[title]


@pytest.fixture
def book():
    return FakeBook()


@pytest.fixture
def storage(book):
    storage = SheetsStorage(lambda: book, attempts=3, max_wait=0)
    storage.init(SHEETS)
    return storage


def test_init_twice_changes_nothing(storage):
    assert storage.init(SHEETS) == []


def test_init_adds_missing_columns_and_keeps_the_users_own(storage, book):
    sheet = book.sheets["Jobs"]
    sheet.grid = [["my column", "job_id"], ["mine", "j1"]]
    storage.init(SHEETS)
    assert sheet.grid[0][:2] == ["my column", "job_id"]
    assert storage.read(JOBS)[0]["my column"] == "mine"
    storage.update(JOBS, "j1", {"title": "New"})
    assert storage.read(JOBS)[0] | {"title": "New", "my column": "mine"} == storage.read(JOBS)[0]


def test_text_that_looks_like_a_formula_is_written_raw(storage, book):
    storage.append(JOBS, {"job_id": "j1", "title": '=IMPORTXML("https://evil.example")'})
    assert str(book.sheets["Jobs"].append_options[0]) == "RAW"


def test_rate_limit_is_retried(storage, book, caplog):
    storage.append(JOBS, {"job_id": "j1"})
    book.failures["get"] = [api_error(429), requests.ConnectionError("down")]
    assert storage.read(JOBS)[0]["job_id"] == "j1"
    assert caplog.text.count("retrying") == 2


def test_append_saved_by_a_failed_attempt_is_not_duplicated(storage, book):
    book.saves_then_fails = True
    storage.append(JOBS, {"job_id": "j1"})
    assert [row["job_id"] for row in storage.read(JOBS)] == ["j1"]


def test_lasting_outage_gives_up_with_a_clear_message(storage, book):
    book.failures["append_rows"] = [api_error(503)] * 3
    with pytest.raises(StorageError, match="kept failing with 503"):
        storage.append(JOBS, {"job_id": "j1"})


def test_no_access_is_not_retried_and_says_what_to_do(storage, book):
    book.failures["get"] = [api_error(403)]
    book.calls = 0
    with pytest.raises(StorageError, match="share the spreadsheet"):
        storage.read(JOBS)
    assert book.calls == 1


def test_renamed_column_is_explained(storage, book):
    book.sheets["Jobs"].grid[0][0] = "id"
    with pytest.raises(StorageError, match="missing columns: job_id"):
        storage.read(JOBS)


def test_bulk_append_retry_saves_only_the_missing_rows(storage, book):
    book.saves_then_fails = True
    storage.append_many(JOBS, [{"job_id": "j1"}, {"job_id": "j2"}])
    assert [row["job_id"] for row in storage.read(JOBS)] == ["j1", "j2"]
