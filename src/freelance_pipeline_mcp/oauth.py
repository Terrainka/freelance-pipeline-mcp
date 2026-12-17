"""OAuth 2.1 for remote mode, so claude.ai can connect as a custom connector.

The server is its own authorization server. A client (claude.ai) registers itself, sends the owner
to a login page, and the owner unlocks access with the server's access key (FPM_API_TOKEN).

Everything is stateless: client ids, codes and tokens are signed JWTs, so a Cloud Run instance that
scaled to zero and started again still accepts the tokens it issued. Changing FPM_API_TOKEN revokes
every client and token at once.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import secrets
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import anyio
import jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

ACCESS_TTL = 60 * 60  # 1 hour
REFRESH_TTL = 60 * 60 * 24 * 30  # 30 days
CODE_TTL = 5 * 60
LOGIN_TTL = 10 * 60
FAILED_LOGIN_DELAY = 1.0

# Where a registered client may send the owner back to. Claude's web and desktop apps use the
# first two; Claude Code and other local clients listen on a loopback port.
DEFAULT_REDIRECT_HOSTS = ("claude.ai", "claude.com", "localhost", "127.0.0.1")
CLAUDE_CALLBACK_PATH = "/api/mcp/auth_callback"


class OwnerKeyProvider:
    """OAuthAuthorizationServerProvider for a single owner who holds the access key."""

    def __init__(
        self,
        access_key: str,
        public_url: str,
        redirect_hosts: tuple[str, ...] = DEFAULT_REDIRECT_HOSTS,
        clock=time.time,
    ) -> None:
        self._access_key = access_key.encode()
        self._signing_key = hmac.new(self._access_key, b"fpm-oauth-v1", hashlib.sha256).digest()
        self.issuer = public_url.rstrip("/")
        self.resource = f"{self.issuer}/mcp"
        self._redirect_hosts = redirect_hosts
        self._clock = clock
        # Codes are single-use. Remembered for their short life only; a restart forgets them, but a
        # stolen code is still useless without the PKCE verifier.
        self._used_codes: OrderedDict[str, float] = OrderedDict()

    # --- signing ---

    def _sign(self, kind: str, ttl: int | None, **claims: Any) -> str:
        now = int(self._clock())
        body = {"kind": kind, "iss": self.issuer, "iat": now, **claims}
        if ttl is not None:
            body["exp"] = now + ttl
        return jwt.encode(body, self._signing_key, algorithm="HS256")

    def _read(self, token: str, kind: str) -> dict[str, Any] | None:
        try:
            body = jwt.decode(
                token,
                self._signing_key,
                algorithms=["HS256"],
                issuer=self.issuer,
                options={"require": ["kind", "iat"], "verify_exp": False, "verify_aud": False},
            )
        except jwt.InvalidTokenError:
            return None
        if body.get("kind") != kind:
            return None
        if "exp" in body and body["exp"] < self._clock():
            return None
        return body

    def _client_secret(self, client_id: str) -> str:
        return hmac.new(self._signing_key, client_id.encode(), hashlib.sha256).hexdigest()

    # --- clients ---

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            parts = urlsplit(str(uri))
            local = parts.hostname in ("localhost", "127.0.0.1")
            claude = parts.hostname in ("claude.ai", "claude.com")
            if (
                parts.hostname not in self._redirect_hosts
                or (parts.scheme != "https" and not local)
                or (claude and parts.path != CLAUDE_CALLBACK_PATH)
            ):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"Redirects to {parts.hostname} are not allowed on this server",
                )
        # The SDK hands this object back as the registration response, so the stateless id and the
        # secret derived from it are what the client receives.
        record = client_info.model_dump(mode="json", exclude={"client_id", "client_secret"}, exclude_none=True)
        client_info.client_id = self._sign("client", None, client=record)
        if client_info.token_endpoint_auth_method != "none":
            client_info.client_secret = self._client_secret(client_info.client_id)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        body = self._read(client_id, "client")
        if body is None:
            return None
        info = OAuthClientInformationFull.model_validate({**body["client"], "client_id": client_id})
        if info.token_endpoint_auth_method != "none":
            info.client_secret = self._client_secret(client_id)
        return info

    # --- authorization ---

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError(error="invalid_request", error_description="Unknown resource")
        request = self._sign(
            "login",
            LOGIN_TTL,
            cid=client.client_id,
            name=client.client_name or "",
            state=params.state,
            scopes=params.scopes or [],
            ch=params.code_challenge,
            ru=str(params.redirect_uri),
            rux=params.redirect_uri_provided_explicitly,
        )
        return f"{self.issuer}/oauth/login?request={request}"

    def check_key(self, key: str) -> bool:
        return hmac.compare_digest(key.strip().encode(), self._access_key)

    def approve(self, request_token: str) -> str | None:
        """After the owner entered the key: the URL to send them back to the client, with a code."""
        login = self._read(request_token, "login")
        if login is None:
            return None
        code = self._sign(
            "code",
            CODE_TTL,
            jti=secrets.token_hex(8),
            cid=login["cid"],
            scopes=login["scopes"],
            ch=login["ch"],
            ru=login["ru"],
            rux=login["rux"],
        )
        return construct_redirect_uri(login["ru"], code=code, state=login["state"], iss=self.issuer)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        body = self._read(authorization_code, "code")
        if body is None or body["cid"] != client.client_id or body["jti"] in self._used_codes:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=body["scopes"],
            expires_at=body["exp"],
            client_id=body["cid"],
            code_challenge=body["ch"],
            redirect_uri=AnyUrl(body["ru"]),
            redirect_uri_provided_explicitly=body["rux"],
            resource=self.resource,
            subject="owner",
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        jti = jwt.decode(authorization_code.code, options={"verify_signature": False})["jti"]
        if jti in self._used_codes:
            raise TokenError(error="invalid_grant", error_description="Authorization code was already used")
        now = self._clock()
        self._used_codes[jti] = now + CODE_TTL
        while self._used_codes and next(iter(self._used_codes.values())) < now:
            self._used_codes.popitem(last=False)
        return self._tokens(client.client_id, authorization_code.scopes)

    # --- tokens ---

    def _tokens(self, client_id: str, scopes: list[str]) -> OAuthToken:
        claims = {"cid": client_id, "scopes": scopes, "aud": self.resource, "sub": "owner"}
        return OAuthToken(
            access_token=self._sign("access", ACCESS_TTL, **claims),
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=self._sign("refresh", REFRESH_TTL, **claims),
            scope=" ".join(scopes) or None,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        body = self._read(refresh_token, "refresh")
        if body is None or body["cid"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=body["cid"],
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=self.resource,
            subject="owner",
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return self._tokens(client.client_id, scopes or refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        # The plain access key still works as a bearer token, for Claude Code and scripts.
        if self.check_key(token):
            return AccessToken(token=token, client_id="access-key", scopes=[], subject="owner")
        body = self._read(token, "access")
        if body is None or body.get("aud") != self.resource:
            return None
        return AccessToken(
            token=token,
            client_id=body["cid"],
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=self.resource,
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Stateless tokens cannot be revoked one by one; change FPM_API_TOKEN to revoke them all.
        return None

    async def exchange_identity_assertion(self, *args: Any, **kwargs: Any) -> OAuthToken:
        raise TokenError(error="unsupported_grant_type", error_description="Not supported")


# --- the login page ---

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Freelance Pipeline</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;background:#f6f6f4;color:#1f1f1f;display:grid;place-items:center;min-height:100vh;margin:0}}
main{{background:#fff;border:1px solid #e3e3df;border-radius:12px;padding:28px;max-width:420px;width:calc(100% - 32px)}}
h1{{font-size:20px;margin:0 0 8px}} p{{margin:0 0 16px;color:#555}} .err{{color:#b42318}}
input{{width:100%;box-sizing:border-box;padding:10px;font:inherit;border:1px solid #ccc;border-radius:8px;margin-bottom:12px}}
button{{width:100%;padding:10px;font:inherit;border:0;border-radius:8px;background:#1f1f1f;color:#fff;cursor:pointer}}
</style></head><body><main>
<h1>Connect to Freelance Pipeline</h1>
<p><b>{client}</b> asks for access to your job pipeline. It will be sent back to <b>{host}</b>.</p>
{error}
<form method="post"><input type="hidden" name="request" value="{request}">
<input type="password" name="key" placeholder="Access key" autocomplete="current-password" required autofocus>
<button type="submit">Allow access</button></form>
</main></body></html>"""


def login_routes(provider: OwnerKeyProvider):
    async def login(request: Request) -> Response:
        if request.method == "GET":
            token = request.query_params.get("request", "")
            key = None
        else:
            form = await request.form()
            token, key = str(form.get("request", "")), str(form.get("key", ""))
        details = provider._read(token, "login")
        if details is None:
            return HTMLResponse("<p>This sign-in link has expired. Start connecting again.</p>", status_code=400)
        error = ""
        if key is not None:
            if provider.check_key(key):
                target = provider.approve(token)
                if target:
                    return RedirectResponse(target, status_code=302)
            await anyio.sleep(FAILED_LOGIN_DELAY)  # slows down guessing
            error = '<p class="err">That key is not right.</p>'
        page = PAGE.format(
            client=html.escape(details["name"] or "An app"),
            host=html.escape(urlsplit(details["ru"]).hostname or ""),
            request=html.escape(token),
            error=error,
        )
        return HTMLResponse(page, headers={"X-Frame-Options": "DENY", "Cache-Control": "no-store"})

    return login
