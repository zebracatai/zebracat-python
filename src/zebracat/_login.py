"""``zebracat.login()``, ``logout()`` and ``whoami()``: the person's sign-in on this computer."""

from __future__ import annotations

import getpass
import hmac
import html
import os
import queue
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Literal, Optional, Tuple, cast
from urllib.parse import parse_qs, urlsplit

import httpx

from . import _credentials as credentials
from . import _oauth as oauth
from ._client import Zebracat, resolve_base_url
from ._errors import AuthenticationError, SignInError, ZebracatError

KEYS_URL = "https://studio.zebracat.ai/developers"

_MENU = """How do you want to sign in?

  1. Sign in with your Zebracat account (opens your browser)
     Videos spend your plan's credit.
  2. Enter an API key
     Videos spend your API dollar balance.
"""


def login(
    method: Optional[Literal["account", "api_key"]] = None,
    *,
    api_key: Optional[str] = None,
    browser: Optional[bool] = None,
    base_url: Optional[str] = None,
    timeout: float = 300.0,
) -> Dict[str, Any]:
    """Sign in on this computer, for ``Zebracat(auth="account")`` and the Zebracat CLI.

    With no arguments it asks how, in a terminal or a notebook. ``login("account")`` goes straight to the browser and
    ``login("api_key")`` to a hidden prompt; ``login(api_key="…")`` asks nothing. ``browser=False`` prints a link to
    open on any device and asks for the code it shows, which is also what happens over SSH or with no display.
    ``timeout`` is how many seconds the browser has to come back.

    One sign-in is stored at a time, and only once it works: a login that fails leaves the stored one as it was.
    Returns the account (``email``, ``plan_name``, …) with ``auth`` and ``billing``, as :func:`whoami` does.
    """
    base = resolve_base_url(base_url)
    if api_key is not None:
        if method == "account":
            raise ZebracatError('login("account") takes no api_key.')
        method = "api_key"
    if method is None:
        method = _ask_method()
    if method == "account":
        return _account_login(base, browser, timeout)
    if method == "api_key":
        return _key_login(base, _ask_key() if api_key is None else api_key)
    raise ZebracatError(f'Unknown login method {method!r}: use "account" or "api_key".')


def logout() -> bool:
    """Remove the sign-in stored on this computer (the CLI's too) and end an account sign-in on the server.

    True when nothing is left behind; False when the server could not confirm that an account sign-in ended.
    """
    with credentials.lock():
        fields = _stored_or_empty()
        ended = True
        if credentials.has_account(fields):
            with httpx.Client() as http:
                ended = oauth.revoke(http, fields)
        credentials.clear()
    return ended


def whoami(*, base_url: Optional[str] = None) -> Dict[str, Any]:
    """The account behind ``ZEBRACAT_API_KEY`` or, without it, behind the stored sign-in.

    The answer of ``get_account`` with ``auth`` (``"account"`` or ``"api_key"``), ``billing`` (``"plan_credit"`` or
    ``"api_dollar_balance"``) and ``source`` (``"environment"`` or ``"stored"``).
    """
    if os.environ.get("ZEBRACAT_API_KEY"):
        with Zebracat(base_url=base_url) as client:
            return _describe(client.get_account(), "api_key", "environment")
    return _stored_account(base_url)


def _stored_account(base_url: Optional[str]) -> Dict[str, Any]:
    with Zebracat(auth="account", base_url=base_url) as client:
        return _describe(client.get_account(), client.auth_kind, "stored")


def _describe(account: Any, kind: str, source: str) -> Dict[str, Any]:
    billing = "plan_credit" if kind == "account" else "api_dollar_balance"
    return {**cast(Dict[str, Any], account or {}), "auth": kind, "billing": billing, "source": source}


def _stored_or_empty() -> Dict[str, Any]:
    try:
        return credentials.load()
    except SignInError:  # a damaged file must not stop a new login or a logout
        return {}


def _store(fields: Dict[str, Any]) -> None:
    with credentials.lock():
        old = _stored_or_empty()
        credentials.save(fields)
    if credentials.has_account(old):
        with httpx.Client() as http:
            oauth.revoke(http, old)


# ---------------------------------------------------------------------- asking


def can_ask() -> bool:
    """A person can answer: stdin is a terminal, or this is a notebook (its ``input`` works without one)."""
    return "ipykernel" in sys.modules or (sys.stdin is not None and sys.stdin.isatty())


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        raise SignInError("Nothing was entered; nothing was saved.") from None


def _ask_method() -> Literal["account", "api_key"]:
    if not can_ask():
        raise SignInError(
            "There is no terminal to ask how to sign in. In a script or CI, set ZEBRACAT_API_KEY instead of logging in. "
            'To sign in from here, say how: login("account") or login(api_key=…); '
            "on the command line, --web or --with-api-key."
        )
    print(_MENU)
    while True:
        answer = _ask("Choose 1 or 2 [1]: ")
        if answer in ("", "1"):
            return "account"
        if answer == "2":
            return "api_key"


def _ask_key() -> str:
    if not can_ask():
        raise SignInError("There is no terminal to ask for the API key. Pass login(api_key=…) or set ZEBRACAT_API_KEY.")
    try:
        return getpass.getpass(f"Paste your API key, it stays hidden ({KEYS_URL}): ")
    except EOFError:
        raise SignInError("No API key was entered; nothing was saved.") from None


# ---------------------------------------------------------------------- the two ways


def _key_login(base: str, key: str) -> Dict[str, Any]:
    key = key.strip()
    if not key:
        raise SignInError("No API key was entered; nothing was saved.")
    # The HTTP library quotes a header it cannot send in its error, and that would print the key.
    if not (key.isascii() and key.isprintable()):
        raise SignInError("That is not an API key: it has characters a key never has. Nothing was saved.")
    try:
        with Zebracat(api_key=key, base_url=base) as client:
            account = client.get_account()
    except AuthenticationError as exc:
        raise SignInError(f"That API key was refused; nothing was saved. Your keys are at {KEYS_URL}") from exc
    _store({"api_key": key})
    return _describe(account, "api_key", "stored")


def _account_login(base: str, browser: Optional[bool], timeout: float) -> Dict[str, Any]:
    if browser is None:
        browser = not _headless()
    if not browser and not can_ask():
        raise SignInError(
            "There is no browser here and no terminal to paste a code into. Set ZEBRACAT_API_KEY, or log in from a terminal."
        )
    verifier, state = oauth.new_verifier(), secrets.token_urlsafe(24)
    with httpx.Client() as http:
        server = oauth.discover(http, base)
        if browser:
            with _Callback(state) as callback:
                redirect_uri = callback.redirect_uri
                client_id = oauth.register(http, server, redirect_uri)
                link = oauth.authorize_link(
                    server, client_id=client_id, redirect_uri=redirect_uri, state=state, verifier=verifier
                )
                _say(f"Opening your browser to sign in to Zebracat. If it does not open, go to:\n\n  {link}\n")
                webbrowser.open(link)
                _say("Waiting for you to press Allow (Ctrl-C to stop)…")
                code = callback.wait(timeout)
        else:
            redirect_uri = oauth.PASTE_REDIRECT
            # The server takes the paste redirect from every client but registers only real addresses.
            client_id = oauth.register(http, server, "http://127.0.0.1/callback")
            link = oauth.authorize_link(
                server, client_id=client_id, redirect_uri=redirect_uri, state=state, verifier=verifier
            )
            _say(f"Open this link on any device, sign in to Zebracat and press Allow:\n\n  {link}\n")
            code = _pasted_code(_ask("Then paste the code it shows here: "), state)
        fields = oauth.exchange(
            http, server, base, client_id=client_id, redirect_uri=redirect_uri, code=code, verifier=verifier
        )
    _store(fields)
    try:
        return _stored_account(base)
    except ZebracatError:
        # The sign-in is stored and good; only reading the account failed.
        return _describe({}, "account", "stored")


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _headless() -> bool:
    """No browser can open here: an SSH session, or Linux and BSD with no display."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return True
    if sys.platform in ("darwin", "win32", "cygwin"):
        return False
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _pasted_code(text: str, state: str) -> str:
    """The code, also out of a whole address when that was copied instead."""
    query = parse_qs(urlsplit(text).query)
    if "code" in query:
        if "state" in query and not _same(query["state"][0], state):
            raise SignInError("That address is from another sign-in; nothing was saved. Sign in again.")
        return query["code"][0]
    if not text:
        raise SignInError("No code was pasted; nothing was saved.")
    return text


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class _Callback:
    """Listens on 127.0.0.1 for the browser to come back with the code."""

    def __init__(self, state: str) -> None:
        answers: "queue.Queue[Tuple[Optional[str], Optional[str]]]" = queue.Queue()

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                query = {name: values[0] for name, values in parse_qs(parts.query).items()}
                if parts.path != "/callback":
                    self.send_error(404)
                elif not _same(query.get("state", ""), state):
                    # A stale tab or another page: keep waiting for ours.
                    self._page(400, "This sign-in link is out of date", "Go back to your terminal and sign in again.")
                elif query.get("code"):
                    self._page(200, "Back to your terminal", "Zebracat finishes the sign-in there. You can close this tab.")
                    answers.put((query["code"], None))
                else:
                    self._page(200, "Not signed in", "Nothing was saved. You can close this tab.")
                    denied = query.get("error") == "access_denied"
                    reason = query.get("error_description") or query.get("error") or "no code came back"
                    answers.put((None, "you chose Deny" if denied else reason))

            def _page(self, status: int, title: str, text: str) -> None:
                page = _PAGE.format(title=html.escape(title), text=html.escape(text)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *args: Any) -> None:  # the default prints the code to stderr
                pass

        self._answers = answers
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_address[1]}/callback"

    def __enter__(self) -> "_Callback":
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    def wait(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                # Short waits: on Windows, Ctrl-C does not interrupt a long one.
                code, problem = self._answers.get(timeout=0.2)
            except queue.Empty:
                continue
            if code:
                return code
            raise SignInError(f"The sign-in was refused ({problem}); nothing was saved.")
        raise SignInError(
            "The browser did not come back in time; nothing was saved. Sign in again, or paste a code instead: "
            "login(browser=False), or --no-browser on the command line."
        )


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Zebracat</title>
<style>body{{font-family:system-ui,sans-serif;line-height:1.5;max-width:26rem;margin:20vh auto;padding:0 1.5rem;color:#1d1b26}}
h1{{font-size:1.4rem}}</style></head>
<body><h1>{title}</h1><p>{text}</p></body></html>"""
