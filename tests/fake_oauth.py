"""A local Zebracat API with its sign-in server's rules: PKCE S256, one-use codes, and refresh tokens that change on
every use and end the sign-in when one is used twice. Run it (``python tests/fake_oauth.py``) to try the login by hand."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set
from urllib.parse import parse_qs, urlencode, urlsplit

PASTE = "urn:ietf:wg:oauth:2.0:oob"
API_KEY = "sk-good"
ACCOUNT = {"email": "a@b.c", "plan_name": "Pro", "account_credit": {"limit": 600, "used": 120, "remaining": 480},
           "api_dollar_balance": "12.50"}


class FakeZebracat:
    def __init__(self, port: int = 0) -> None:
        self.clients: Dict[str, List[str]] = {}
        self.codes: Dict[str, Dict[str, str]] = {}
        self.access: Set[str] = set()
        self.refresh: Dict[str, str] = {}
        self.used: Set[str] = set()
        self.revoked: List[str] = []
        self.refreshes = 0
        self.reuses = 0
        self.expires_in = 86400
        self.deny = False
        self.endpoint_base: Optional[str] = None
        self.token_status = 200
        #: Seconds a refresh takes: long enough for a second process to run into it.
        self.refresh_delay = 0.0
        self.sent: List[Dict[str, str]] = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                if parts.path == "/api/oauth/.well-known/oauth-authorization-server":
                    base = (fake.endpoint_base or fake.url) + "/api/oauth"
                    self._json(200, {f"{name}_endpoint": f"{base}/{path}" for name, path in (
                        ("authorization", "authorize"), ("token", "token"), ("registration", "register"),
                        ("revocation", "revoke"))})
                elif parts.path == "/api/oauth/authorize":
                    self._authorize(query)
                elif parts.path == "/api/v1/public/account":
                    fake.sent.append({k.lower(): v for k, v in self.headers.items()})
                    token = self.headers.get("Authorization", "")[len("Bearer "):]
                    good = token in fake.access or self.headers.get("X-API-KEY") == API_KEY
                    self._json(200, ACCOUNT) if good else self._json(401, {"detail": "Authentication failed."})
                else:
                    self._json(404, {"error": "no such page"})

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if self.path == "/api/oauth/register":
                    client_id = "cid_" + secrets.token_hex(6)
                    fake.clients[client_id] = json.loads(body)["redirect_uris"]
                    self._json(201, {"client_id": client_id})
                    return
                form = {k: v[0] for k, v in parse_qs(body).items()}
                if self.path == "/api/oauth/token":
                    status, answer = fake._token(form)
                    self._json(status, answer)
                elif self.path == "/api/oauth/revoke":
                    fake.revoked.append(form["token"])
                    fake.access.discard(form["token"])
                    fake.refresh.pop(form["token"], None)
                    self._json(200, None)

            def _authorize(self, query: Dict[str, str]) -> None:
                redirect = query["redirect_uri"]
                if redirect != PASTE and redirect not in fake.clients[query["client_id"]]:
                    self._json(400, {"error": "invalid_redirect_uri"})
                elif query["code_challenge_method"] != "S256":
                    self._json(400, {"error": "only S256 supported"})
                elif fake.deny:
                    self._redirect(redirect, {"error": "access_denied", "state": query["state"]})
                else:
                    code = "zac_" + secrets.token_hex(6)
                    fake.codes[code] = query
                    if redirect == PASTE:
                        self._json(200, {"code": code})
                    else:
                        self._redirect(redirect, {"code": code, "state": query["state"]})

            def _redirect(self, to: str, query: Dict[str, str]) -> None:
                self.send_response(302)
                self.send_header("Location", f"{to}?{urlencode(query)}")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _json(self, status: int, body: Any) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def tokens(self, client_id: str = "cid_test") -> Dict[str, Any]:
        """A new live token pair, as the token endpoint answers it."""
        access, refresh = "zoa_" + secrets.token_hex(8), "zor_" + secrets.token_hex(8)
        self.access.add(access)
        self.refresh[refresh] = client_id
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer",
                "expires_in": self.expires_in, "scope": "video:read"}

    def _token(self, form: Dict[str, str]) -> Any:
        if self.token_status != 200:
            return self.token_status, {"error": "temporarily_unavailable"}
        if form["grant_type"] == "authorization_code":
            asked = self.codes.pop(form["code"], None)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=")
            if (not asked or asked["client_id"] != form["client_id"] or asked["redirect_uri"] != form["redirect_uri"]
                    or asked["code_challenge"] != challenge.decode()):
                return 400, {"error": "invalid_grant", "error_description": "authorization code invalid"}
            return 200, self.tokens(form["client_id"])
        with self._lock:
            self.refreshes += 1
            token = form["refresh_token"]
            if token in self.used:
                self.reuses += 1
                self.access.clear()
                self.refresh.clear()
                return 400, {"error": "invalid_grant", "error_description": "refresh token already used"}
            if self.refresh.pop(token, None) != form["client_id"]:
                return 400, {"error": "invalid_grant", "error_description": "refresh token expired or revoked"}
            self.used.add(token)
        time.sleep(self.refresh_delay)
        return 200, self.tokens(form["client_id"])

    def __enter__(self) -> "FakeZebracat":
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


if __name__ == "__main__":
    server = FakeZebracat()
    print(f"export ZEBRACAT_BASE_URL={server.url}", flush=True)
    server._server.serve_forever()
