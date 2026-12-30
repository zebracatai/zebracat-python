"""Account sign-in: OAuth 2.1 with PKCE against the API's own authorization server, and the stored sign-in a client
uses with ``auth="account"``."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import secrets
from typing import Any, Dict, Literal, Optional
from urllib.parse import urlencode, urlsplit

import httpx

from . import _credentials as credentials
from ._errors import APIConnectionError, AuthenticationError, SignInError, error_class, message_of
from ._version import __version__

SCOPE = "video:read video:write publish:write account:read"
#: The server's copy-and-paste redirect: after Allow, the page shows the code.
PASTE_REDIRECT = "urn:ietf:wg:oauth:2.0:oob"
#: Below ``credentials.LOCK_STALE_S``: a refresh must end before another process may take its lock over.
_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
_HEADERS = {"User-Agent": f"zebracat-python/{__version__}", "Accept": "application/json"}
# RFC 8414 puts the document at the root; behind some proxies only the second path reaches the API.
_METADATA_PATHS = ("/.well-known/oauth-authorization-server", "/api/oauth/.well-known/oauth-authorization-server")


def same_base(a: str, b: str) -> bool:
    return a.rstrip("/").lower() == b.rstrip("/").lower()


def on_host_of(url: str, base_url: str) -> bool:
    """True when ``url`` is on the API's own host, over https (http only on this computer)."""
    parts = urlsplit(url)
    secure = parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(parts.hostname or ""))
    return secure and parts.netloc.lower() == urlsplit(base_url).netloc.lower()


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _send(http: httpx.Client, method: str, url: str, **content: Any) -> httpx.Response:
    try:
        # Never follow a redirect: the body can hold a refresh token or a code.
        return http.request(method, url, headers=_HEADERS, timeout=_TIMEOUT, follow_redirects=False, **content)
    except httpx.TransportError as exc:
        raise APIConnectionError(f"Could not reach the Zebracat sign-in server: {exc}") from exc


def _json(response: httpx.Response) -> Dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------- the sign-in


def discover(http: httpx.Client, base_url: str) -> Dict[str, Any]:
    """The authorization server's endpoints. Every one must be on the API's own host: a token goes nowhere else."""
    for path in _METADATA_PATHS:
        response = _send(http, "GET", base_url + path)
        server = _json(response) if response.status_code == 200 else {}
        if server.get("authorization_endpoint") and server.get("token_endpoint") and server.get("registration_endpoint"):
            break
    else:
        raise SignInError(f"{base_url} has no account sign-in. Use an API key instead.")
    for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
        if server.get(name) and not on_host_of(server[name], base_url):
            raise SignInError(f"The sign-in server named a {name} that is not on {base_url}. Not signing in.")
    return server


def register(http: httpx.Client, server: Dict[str, Any], redirect_uri: str) -> str:
    """Register this sign-in as a public client (RFC 7591) and return its ``client_id``."""
    response = _send(http, "POST", server["registration_endpoint"], json={
        "client_name": "Zebracat Python SDK",
        "client_uri": "https://github.com/zebracatai/zebracat-python",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    })
    if response.status_code == 429:
        raise SignInError("Too many sign-ins from this network in the last hour. Try again in an hour, or use an API key.")
    client_id = _json(response).get("client_id")
    if response.status_code not in (200, 201) or not client_id:
        raise SignInError(f"The sign-in server refused to start a sign-in (HTTP {response.status_code}).")
    return str(client_id)


def new_verifier() -> str:
    return secrets.token_urlsafe(48)


def authorize_link(server: Dict[str, Any], *, client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    query = urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
        "state": state,
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
    })
    endpoint = server["authorization_endpoint"]
    return endpoint + ("&" if "?" in endpoint else "?") + query


def exchange(
    http: httpx.Client, server: Dict[str, Any], base_url: str, *, client_id: str, redirect_uri: str, code: str, verifier: str
) -> Dict[str, Any]:
    """Trade the code for tokens and return the fields to store."""
    response = _send(http, "POST", server["token_endpoint"], data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "client_id": client_id,
    })
    tokens = _json(response)
    if response.status_code != 200 or not tokens.get("access_token") or not tokens.get("refresh_token"):
        reason = tokens.get("error_description") or tokens.get("error") or f"HTTP {response.status_code}"
        raise SignInError(
            f"The code was not accepted ({reason}); nothing was saved. A code works once, for 5 minutes: sign in again."
        )
    fields = _token_fields(tokens)
    fields.update(client_id=client_id, token_endpoint=server["token_endpoint"], base_url=base_url)
    if server.get("revocation_endpoint"):
        fields["revocation_endpoint"] = server["revocation_endpoint"]
    return fields


def _token_fields(tokens: Dict[str, Any]) -> Dict[str, Any]:
    fields = {name: tokens[name] for name in ("access_token", "refresh_token", "token_type", "scope") if tokens.get(name)}
    expires_at = credentials.expiry_text(tokens.get("expires_in"))
    if expires_at:
        fields["expires_at"] = expires_at
    return fields


def revoke(http: httpx.Client, fields: Dict[str, Any]) -> bool:
    """End a stored account sign-in on the server. False when the server did not confirm it."""
    endpoint = fields.get("revocation_endpoint") or ""
    if not on_host_of(endpoint, fields["base_url"]):
        return False
    try:
        # The refresh token first: it is the one that lasts.
        answers = [_send(http, "POST", endpoint, data={"token": fields[name]}) for name in ("refresh_token", "access_token")]
    except APIConnectionError:
        return False
    return all(answer.status_code == 200 for answer in answers)


# ---------------------------------------------------------------------- the stored sign-in


class StoredSignIn:
    """What ``Zebracat(auth="account")`` sends: the stored account sign-in, kept fresh, or the stored API key."""

    def __init__(self, base_url: str, http: httpx.Client) -> None:
        self._base_url = base_url
        self._http = http
        fields = credentials.load()
        if not fields.get("api_key"):
            if not credentials.has_account(fields):
                raise SignInError(
                    "You are not signed in on this computer. Run `python -m zebracat login` (or zebracat.login()) first."
                )
            self._check_base(fields)
        self._fields = fields

    @property
    def kind(self) -> Literal["api_key", "account"]:
        """``"api_key"`` or ``"account"``."""
        return "api_key" if self._fields.get("api_key") else "account"

    def headers(self) -> Dict[str, str]:
        if self.kind == "api_key":
            return {"X-API-KEY": self._fields["api_key"]}
        if credentials.needs_refresh(self._fields):
            self.refresh()
        return {"Authorization": f"Bearer {self._fields['access_token']}"}

    def refresh(self, refused_token: Optional[str] = None) -> None:
        """Get a new access token, or take the one another process has stored meanwhile.

        The API replaces the refresh token on every use and ends the sign-in when one is used twice, so the file is
        read again, and written, under the lock. ``refused_token`` is a token the API answered 401 to: it is renewed
        even when its time is not up.
        """
        with credentials.lock():
            fields = credentials.load()
            if fields.get("api_key") or not credentials.has_account(fields):
                raise SignInError(
                    "The account sign-in this client used is no longer stored on this computer. "
                    "Run `python -m zebracat login`, then create a new client."
                )
            self._check_base(fields)
            if credentials.needs_refresh(fields) or fields["access_token"] == refused_token:
                fields.update(self._renew(fields))
                # Kept in memory first: if the disk is full, this client still has the only working tokens.
                self._fields = fields
                credentials.save(fields)
        self._fields = fields

    def _renew(self, fields: Dict[str, Any]) -> Dict[str, Any]:
        response = _send(self._http, "POST", fields["token_endpoint"], data={
            "grant_type": "refresh_token",
            "refresh_token": fields["refresh_token"],
            "client_id": fields["client_id"],
        })
        tokens = _json(response)
        if response.status_code == 200 and tokens.get("access_token"):
            return _token_fields(tokens)
        if response.status_code == 200:
            raise SignInError("The sign-in server's answer has no access token. Try again.")
        details: Dict[str, Any] = dict(
            status_code=response.status_code, body=tokens, headers=response.headers,
            request_id=response.headers.get("X-Request-ID"),
        )
        if tokens.get("error") in ("invalid_grant", "invalid_client"):
            reason = tokens.get("error_description") or tokens["error"]
            raise AuthenticationError(
                f"Your Zebracat sign-in has ended ({reason}). Run `python -m zebracat login` to sign in again.", **details
            )
        raise error_class(response.status_code)(
            f"Could not refresh the sign-in: {message_of(tokens, response.status_code)}", **details
        )

    def _check_base(self, fields: Dict[str, Any]) -> None:
        if not same_base(fields["base_url"], self._base_url) or not on_host_of(fields["token_endpoint"], self._base_url):
            raise SignInError(
                f"You are signed in to {fields['base_url']}, not to {self._base_url}. "
                f"Sign in to this server, or set base_url (or ZEBRACAT_BASE_URL) to the one you signed in to."
            )
