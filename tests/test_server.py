"""End-to-end through a real MCP client, on both the current and the previous protocol generation."""

import json
import os
import subprocess
import sys

import pytest
from conftest import JOB, JOB_ID, PROPOSAL
from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import ElicitResult

from freelance_pipeline_mcp.models import JOBS, LOG, PROPOSALS
from freelance_pipeline_mcp.server import build_server

MODES = ["auto", "legacy"]


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def error(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def save(client, tool, **arguments):
    held = await call(client, tool, **arguments)
    assert held["status"] == "needs_confirmation"
    return await call(client, "confirm_write", confirm_token=held["confirm_token"])


@pytest.fixture(params=MODES)
def mode(request):
    return request.param


async def test_lists_tools_resources_and_prompts(pipeline, mode):
    async with Client(build_server(pipeline), mode=mode) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {
            "log_job",
            "log_proposal",
            "update_status",
            "confirm_write",
            "find_similar_jobs",
            "get_job",
            "list_proposals",
            "stats",
        }
        assert tools["stats"].annotations.read_only_hint is True
        assert tools["confirm_write"].annotations.read_only_hint is False
        # The approval parameter is filled by the server, so the model must not see it.
        assert list(tools["log_job"].input_schema["properties"]) == ["job"]
        assert {p.name for p in (await client.list_prompts()).prompts} == {"review_job", "weekly_review"}
        assert len((await client.list_resource_templates()).resource_templates) == 2


async def test_nothing_is_saved_until_confirmed(pipeline, mode):
    async with Client(build_server(pipeline), mode=mode) as client:
        held = await call(client, "log_job", job=JOB)
        assert held["status"] == "needs_confirmation"
        assert [r["sheet"] for r in held["rows"]] == ["Clients", "Jobs"]
        assert pipeline.storage.read(JOBS) == []

        done = await call(client, "confirm_write", confirm_token=held["confirm_token"])
        assert done["status"] == "written"
        assert pipeline.storage.read(JOBS)[0]["job_id"] == JOB_ID
        assert pipeline.storage.read(LOG)[0]["result"] == "written"

        # A token works once.
        assert "already used" in await error(client, "confirm_write", confirm_token=held["confirm_token"])


@pytest.mark.parametrize(
    ("answer", "status", "rows"),
    [
        (ElicitResult(action="accept", content={"save": True}), "written", 1),
        (ElicitResult(action="accept", content={"save": False}), "declined", 0),
        (ElicitResult(action="decline"), "declined", 0),
        (ElicitResult(action="cancel"), "declined", 0),
    ],
)
async def test_client_with_forms_asks_the_user_directly(pipeline, mode, answer, status, rows):
    questions = []

    async def user(context, params):
        questions.append(params.message)
        return answer

    async with Client(build_server(pipeline), mode=mode, elicitation_callback=user) as client:
        result = await call(client, "log_job", job=JOB)
    assert result["status"] == status
    assert len(questions) == 1
    assert "Create in Jobs" in questions[0] and "n8n automation for lead intake" in questions[0]
    assert len(pipeline.storage.read(JOBS)) == rows
    assert len(pipeline.storage.read(LOG)) == 1


async def test_full_story_job_proposal_status_stats(pipeline, mode):
    async with Client(build_server(pipeline), mode=mode) as client:
        await save(client, "log_job", job=JOB)
        await save(client, "log_proposal", proposal=PROPOSAL)
        await save(client, "update_status", update={"job_id": JOB_ID, "status": "viewed", "status_date": "2026-11-22"})

        details = await call(client, "get_job", job_id=JOB_ID)
        assert details["proposal"]["status"] == "viewed"
        assert details["proposal"]["opened"] is True
        assert details["client"]["alias"] == "Example Plumbing"

        stats = await call(client, "stats")
        assert stats["by_hook"][0]["open_rate"] == 100
        assert stats["connects_by_month"] == [
            {"month": "2026-11", "proposals": 1, "spent": 12, "refunded": 0, "net": 12}
        ]
        assert any("Too few to compare" in w for w in stats["warnings"])

        listed = await call(client, "list_proposals", status="viewed")
        assert listed["results"][0]["title"] == JOB["title"]

        resource = await client.read_resource(f"job://{JOB_ID}")
        assert json.loads(resource.contents[0].text)["job"]["title"] == JOB["title"]
        month = await client.read_resource("pipeline://stats/2026-11")
        assert json.loads(month.contents[0].text)["proposals_sent"] == 1


async def test_logging_twice_updates_instead_of_duplicating(pipeline, mode):
    async with Client(build_server(pipeline), mode=mode) as client:
        await save(client, "log_job", job=JOB)
        assert (await call(client, "log_job", job=JOB))["status"] == "nothing_to_change"

        # A field left out keeps its saved value.
        changed = {k: v for k, v in JOB.items() if k not in ("tools", "client")} | {"budget_max": 50}
        held = await call(client, "log_job", job=changed)
        assert held["rows"][0]["changes"] == [{"field": "budget_max", "before": 40, "after": 50}]
        await call(client, "confirm_write", confirm_token=held["confirm_token"])
        rows = pipeline.storage.read(JOBS)
        assert len(rows) == 1
        assert rows[0]["tools"] == "n8n, HubSpot"


async def test_bad_input_comes_back_as_a_readable_error(pipeline, mode):
    async with Client(build_server(pipeline), mode=mode) as client:
        assert "skip_reason is required" in await error(client, "log_job", job=JOB | {"decision": "skip"})
        assert "not an Upwork job link" in await error(client, "log_job", job=JOB | {"url": "https://example.com"})
        assert "in the future" in await error(client, "log_job", job=JOB | {"date": "2099-01-01"})
        assert "hook_type" in await error(client, "log_proposal", proposal=PROPOSAL | {"hook_type": "joke"})
        assert "Log the job first" in await error(client, "log_proposal", proposal=PROPOSAL)
        assert "No proposal for job_id" in await error(
            client, "update_status", update={"job_id": "x", "status": "viewed", "status_date": "2026-11-22"}
        )
        assert pipeline.storage.read(PROPOSALS) == []


async def test_runs_as_a_real_stdio_process(tmp_path):
    """The way Claude Desktop starts it. Also proves that logs do not leak into stdout."""
    env = os.environ | {"FPM_STORAGE": "sqlite", "FPM_SQLITE_PATH": str(tmp_path / "stdio.db")}
    module = ["-m", "freelance_pipeline_mcp"]
    subprocess.run([sys.executable, *module, "init"], env=env, check=True, capture_output=True)
    server = StdioServerParameters(command=sys.executable, args=module, env=env)
    async with Client(stdio_client(server)) as client:
        await save(client, "log_job", job=JOB)
        assert (await call(client, "stats"))["jobs_evaluated"] == 1
