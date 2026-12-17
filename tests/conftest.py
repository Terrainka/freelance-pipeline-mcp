import pytest

from freelance_pipeline_mcp.models import SHEETS
from freelance_pipeline_mcp.service import Pipeline
from freelance_pipeline_mcp.storage import SQLiteStorage

JOB = {
    "title": "n8n automation for lead intake",
    "date": "2026-11-20",
    "url": "https://www.upwork.com/jobs/n8n-automation_~021234567890123456/?source=rss",
    "decision": "apply",
    "budget_type": "hourly",
    "budget_min": 25,
    "budget_max": 40,
    "stack": "no-code",
    "tools": ["n8n", "HubSpot"],
    "client": {"alias": "Example Plumbing", "country": "US", "payment_verified": True, "hire_rate": 80},
}
JOB_ID = "~021234567890123456"
PROPOSAL = {
    "job_id": JOB_ID,
    "date_sent": "2026-11-20",
    "connects": 12,
    "hook_type": "answer",
    "hook_text": "Yes: every lead is checked against HubSpot first, so no duplicates.",
}


@pytest.fixture
def pipeline(tmp_path):
    storage = SQLiteStorage(tmp_path / "test.db")
    storage.init(SHEETS)
    return Pipeline(storage)
