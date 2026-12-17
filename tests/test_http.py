"""Remote mode: a real uvicorn server on a free port, called over Streamable HTTP."""

import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from conftest import JOB
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from freelance_pipeline_mcp.http import build_http_app
from freelance_pipeline_mcp.models import JOBS
from freelance_pipeline_mcp.server import build_server

TOKEN = "t" * 40


@pytest.fixture
def url(pipeline):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(build_http_app(build_server(pipeline), TOKEN), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


async def test_works_with_the_token(url, pipeline):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
        async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
            held = (await client.call_tool("log_job", {"job": JOB})).structured_content
            assert held["status"] == "needs_confirmation"
            # Stateless HTTP: the token is kept by the process, so a separate request can confirm it.
            done = await client.call_tool("confirm_write", {"confirm_token": held["confirm_token"]})
            assert done.structured_content["status"] == "written"
    assert len(pipeline.storage.read(JOBS)) == 1


@pytest.mark.parametrize("header", [None, "Bearer wrong-token", f"Basic {TOKEN}", f"Bearer {TOKEN}x"])
async def test_refuses_without_the_right_token(url, header):
    headers = {"Authorization": header} if header else {}
    async with httpx2.AsyncClient() as http:
        response = await http.post(f"{url}/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


async def test_health_needs_no_token(url):
    async with httpx2.AsyncClient() as http:
        response = await http.get(f"{url}/health")
    assert response.json() == {"status": "ok"}


def test_short_token_is_refused(pipeline):
    with pytest.raises(ValueError, match="at least 32"):
        build_http_app(build_server(pipeline), "short")
