"""Check a real setup end to end: start the server over stdio, write, update, read.

Uses the FPM_* environment variables, like Claude Desktop would.
"""

import asyncio
import json
import os
import sys

from mcp import Client, StdioServerParameters, stdio_client

JOB = {
    "title": "Agentic Workflow Expert Needed",
    "date": "2026-12-12",
    "decision": "skip",
    "skip_reason": "New account, payment not verified, vague scope",
    "budget_type": "hourly",
    "budget_min": 20,
    "budget_max": 38,
    "connects_cost": 10,
    "stack": "unknown",
    "client": {"alias": "New account, Singapore", "country": "Singapore", "payment_verified": False, "hires": 0},
}


async def call(client: Client, tool: str, **arguments) -> dict:
    result = await client.call_tool(tool, arguments)
    if result.is_error:
        raise SystemExit(f"{tool} failed: {result.content[0].text}")
    return result.structured_content


async def main() -> None:
    server = StdioServerParameters(command=sys.executable, args=["-m", "freelance_pipeline_mcp"], env=dict(os.environ))
    async with Client(stdio_client(server)) as client:
        held = await call(client, "log_job", job=JOB)
        print("1. log_job:", held["status"], [(r["sheet"], r["action"]) for r in held["rows"]])
        if held["status"] == "needs_confirmation":
            done = await call(client, "confirm_write", confirm_token=held["confirm_token"])
            print("2. confirm_write:", done["status"], done["message"])

        again = await call(client, "log_job", job=JOB)
        print("3. same job again:", again["status"])

        held = await call(client, "log_job", job=JOB | {"category": "AI agents"})
        print("4. add category:", [c["field"] for r in held["rows"] for c in r["changes"]])
        await call(client, "confirm_write", confirm_token=held["confirm_token"])

        found = await call(client, "find_similar_jobs", query="agentic workflow")
        print("5. find_similar_jobs:", [(r["title"], r["score"]) for r in found["results"]])
        stats = await call(client, "stats")
        print("6. stats:", json.dumps({k: stats[k] for k in ("jobs_evaluated", "jobs_skipped", "stack_by_month")}))


asyncio.run(main())
