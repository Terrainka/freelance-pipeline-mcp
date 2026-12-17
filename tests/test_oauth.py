"""OAuth for claude.ai: the whole flow against a real uvicorn server.

The end-to-end test uses the SDK's own OAuth client (the one MCP clients build on): it discovers the
server, registers itself, sends the owner to the login page and trades the code for tokens.
"""

import base64
import hashlib
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from freelance_pipeline_mcp.http import build_http_app
from freelance_pipeline_mcp.oauth import OwnerKeyProvider
from freelance_pipeline_mcp.server import build_server

KEY = "k" * 48
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def base(pipeline):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    oauth = OwnerKeyProvider(KEY, url)
    app = build_http_app(build_server(pipeline, oauth), KEY, oauth=oauth)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield url
    server.should_exit = True
    thread.join(5)


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def register(http, base, redirect=CALLBACK):
    return await http.post(
        f"{base}/register",
        json={"redirect_uris": [redirect], "client_name": "Claude", "grant_types": ["authorization_code", "refresh_token"]},
    )


async def sign_in(http, base, client, key=KEY, state="s1"):
    """Authorize, then answer the login page. Returns the final response and the PKCE verifier."""
    verifier, challenge = pkce()
    start = await http.get(
        f"{base}/authorize",
        params={
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": f"{base}/mcp",
        },
    )
    assert start.status_code == 302
    login = start.headers["location"]
    assert login.startswith(f"{base}/oauth/login?request=")
    page = await http.get(login)
    assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text
    request = parse_qs(urlsplit(login).query)["request"][0]
    answer = await http.post(f"{base}/oauth/login", data={"request": request, "key": key})
    return answer, verifier


async def trade(http, base, client, code, verifier):
    return await http.post(
        f"{base}/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code_verifier": verifier,
            "resource": f"{base}/mcp",
        },
    )


async def test_discovery_points_claude_to_this_server(base):
    async with httpx2.AsyncClient() as http:
        refused = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert refused.status_code == 401
        assert "resource_metadata" in refused.headers["www-authenticate"]
        resource = (await http.get(f"{base}/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{base}/mcp"
        meta = (await http.get(f"{base}/.well-known/oauth-authorization-server")).json()
        assert meta["registration_endpoint"] == f"{base}/register"
        assert "S256" in meta["code_challenge_methods_supported"]


async def test_full_flow_by_hand(base):
    async with httpx2.AsyncClient() as http:
        client = (await register(http, base)).json()
        answer, verifier = await sign_in(http, base, client)
        assert answer.status_code == 302
        back = urlsplit(answer.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CALLBACK
        query = parse_qs(back.query)
        assert query["state"] == ["s1"]

        tokens = await trade(http, base, client, query["code"][0], verifier)
        assert tokens.status_code == 200, tokens.text
        tokens = tokens.json()
        # A code works once.
        again = await trade(http, base, client, query["code"][0], verifier)
        assert again.status_code == 400

        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {tokens['access_token']}"}) as authed:
            async with Client(streamable_http_client(f"{base}/mcp", http_client=authed)) as mcp:
                stats = (await mcp.call_tool("stats", {})).structured_content
        assert stats["jobs_evaluated"] == 0

        refreshed = await http.post(
            f"{base}/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["access_token"]


async def test_wrong_key_shows_the_form_again(base):
    async with httpx2.AsyncClient() as http:
        client = (await register(http, base)).json()
        answer, _ = await sign_in(http, base, client, key="not-the-key")
    assert answer.status_code == 200
    assert "not right" in answer.text


async def test_wrong_verifier_gets_no_tokens(base):
    async with httpx2.AsyncClient() as http:
        client = (await register(http, base)).json()
        answer, _ = await sign_in(http, base, client)
        code = parse_qs(urlsplit(answer.headers["location"]).query)["code"][0]
        tokens = await trade(http, base, client, code, "x" * 50)
    assert tokens.status_code == 400


@pytest.mark.parametrize(
    "redirect",
    ["https://evil.example/callback", "http://claude.ai/api/mcp/auth_callback", "https://claude.ai/some/other/page"],
)
async def test_foreign_redirects_cannot_register(base, redirect):
    async with httpx2.AsyncClient() as http:
        response = await register(http, base, redirect)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


async def test_bad_tokens_are_refused(base):
    async with httpx2.AsyncClient() as http:
        client = (await register(http, base)).json()
        answer, verifier = await sign_in(http, base, client)
        code = parse_qs(urlsplit(answer.headers["location"]).query)["code"][0]
        token = (await trade(http, base, client, code, verifier)).json()["access_token"]
        # Same claims, signed with another key: refused.
        forged = OwnerKeyProvider("z" * 48, base)._sign("access", 3600, cid=client["client_id"], scopes=[], aud=f"{base}/mcp")
        for bad in (forged, token[:-2] + "xx", client["client_id"]):
            response = await http.post(
                f"{base}/mcp", headers={"Authorization": f"Bearer {bad}"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
            )
            assert response.status_code == 401, bad[:20]


async def test_the_access_key_still_works_as_a_bearer_token(base):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as http:
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as mcp:
            assert len((await mcp.list_tools()).tools) == 8


async def test_tokens_survive_a_restart():
    """Cloud Run stops idle instances: a new process with the same key accepts old clients and tokens."""
    before, after = OwnerKeyProvider(KEY, "https://x.run.app"), OwnerKeyProvider(KEY, "https://x.run.app")
    info = OAuthClientInformationFull(client_id="tmp", redirect_uris=[CALLBACK], token_endpoint_auth_method="client_secret_post")
    await before.register_client(info)
    restored = await after.get_client(info.client_id)
    assert restored is not None and restored.client_secret == info.client_secret
    tokens = before._tokens(info.client_id, [])
    assert await after.load_access_token(tokens.access_token) is not None
    assert await after.load_refresh_token(restored, tokens.refresh_token) is not None
    # A new key revokes everything.
    other = OwnerKeyProvider("n" * 48, "https://x.run.app")
    assert await other.get_client(info.client_id) is None
    assert await other.load_access_token(tokens.access_token) is None


async def test_expired_access_token_is_refused():
    now = [1000.0]
    provider = OwnerKeyProvider(KEY, "https://x.run.app", clock=lambda: now[0])
    token = provider._tokens("c", []).access_token
    assert await provider.load_access_token(token) is not None
    now[0] += 3601
    assert await provider.load_access_token(token) is None


class Memory:
    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


async def test_sdk_oauth_client_connects_end_to_end(base):
    """What an MCP client does: 401 → discovery → registration → browser login → code → tokens."""
    result = {}

    async def open_browser(url: str) -> None:
        async with httpx2.AsyncClient() as browser:
            login = (await browser.get(url)).headers["location"]
            request = parse_qs(urlsplit(login).query)["request"][0]
            back = (await browser.post(f"{base}/oauth/login", data={"request": request, "key": KEY})).headers["location"]
        query = parse_qs(urlsplit(back).query)
        result.update(code=query["code"][0], state=query["state"][0])

    async def wait_for_callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(**result)

    auth = OAuthClientProvider(
        f"{base}/mcp",
        OAuthClientMetadata(redirect_uris=[CALLBACK], client_name="Claude", grant_types=["authorization_code", "refresh_token"]),
        Memory(),
        redirect_handler=open_browser,
        callback_handler=wait_for_callback,
    )
    async with httpx2.AsyncClient(auth=auth, follow_redirects=False) as http:
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as mcp:
            tools = (await mcp.list_tools()).tools
    assert len(tools) == 8
