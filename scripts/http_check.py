"""Check a running remote server: health, refusal without a token, and read tools with it.

Usage: FPM_URL=https://.../mcp FPM_API_TOKEN=... python scripts/http_check.py
"""

import asyncio
import os

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main() -> None:
    url, token = os.environ["FPM_URL"], os.environ["FPM_API_TOKEN"]
    base = url.rsplit("/mcp", 1)[0]
    async with httpx2.AsyncClient(timeout=60) as http:
        print("1. /health:", (await http.get(f"{base}/health")).json())
        refused = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        print("2. no token:", refused.status_code)
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            tools = [t.name for t in (await client.list_tools()).tools]
            print("3. tools:", len(tools))
            stats = (await client.call_tool("stats", {})).structured_content
            print("4. stats:", stats["jobs_evaluated"], "jobs,", stats["proposals_sent"], "proposals")
            found = (await client.call_tool("find_similar_jobs", {"query": "WhatsApp chatbot", "limit": 3})).structured_content
            print("5. similar:", [(r["date"], r["title"][:45], r["proposal_status"]) for r in found["results"]])


asyncio.run(main())
