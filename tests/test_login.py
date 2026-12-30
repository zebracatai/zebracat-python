"""Signing in, the stored sign-in and its refresh, against a local server with the real one's rules."""

from __future__ import annotations

import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
import time
import webbrowser

import httpx
import pytest

import zebracat
from fake_oauth import API_KEY, FakeZebracat
from zebracat import APIConnectionError, AuthenticationError, InternalServerError, SignInError, Zebracat, ZebracatError
from zebracat import _credentials as credentials
from zebracat import _login
from zebracat.__main__ import main

PAST, FUTURE = "2020-01-01T00:00:00.123456789Z", "2999-01-01T00:00:00Z"


@pytest.fixture
def fake(monkeypatch):
    with FakeZebracat() as server:
        monkeypatch.setenv("ZEBRACAT_BASE_URL", server.url)
        yield server


@pytest.fixture
def browser(monkeypatch):
    """A browser whose person presses Allow at once. Holds the pages it ended on."""
    pages = []

    def visit(link):
        thread = threading.Thread(target=lambda: pages.append(httpx.get(link, follow_redirects=True)))
        thread.start()
        pages.append(thread)
        return True

    monkeypatch.setattr(webbrowser, "open", visit)
    monkeypatch.setattr(_login, "_headless", lambda: False)
    return pages


@pytest.fixture
def terminal(monkeypatch):
    """A terminal; set ``answers`` to what the person types."""

    class Terminal:
        answers = []

    def answer(prompt=""):
        value = Terminal.answers.pop(0)
        return value() if callable(value) else value

    Terminal.answers = []
    monkeypatch.setattr(_login, "can_ask", lambda: True)
    monkeypatch.setattr("zebracat.__main__.can_ask", lambda: True)
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("getpass.getpass", answer)
    return Terminal


def stored():
    return json.loads(credentials.credentials_path().read_text())


def sign_in(fake, expires_at=FUTURE, **changes):
    """Store a sign-in the way the CLI writes it."""
    tokens = fake.tokens()
    fields = {
        "access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"], "token_type": "Bearer",
        "expires_at": expires_at, "client_id": "cid_test", "scope": "video:read",
        "token_endpoint": fake.url + "/api/oauth/token", "revocation_endpoint": fake.url + "/api/oauth/revoke",
        "base_url": fake.url, **changes,
    }
    credentials.save(fields)
    return fields


# ---------------------------------------------------------------------- which credentials a client uses


def test_a_program_never_picks_up_the_stored_sign_in_by_itself(fake):
    sign_in(fake)
    with pytest.raises(ZebracatError) as info:
        Zebracat()
    for way in ("api_key=", "ZEBRACAT_API_KEY", 'auth="account"', "access_token=", "python -m zebracat login"):
        assert way in str(info.value)


def test_auth_account_wins_over_the_environment_key(fake, monkeypatch):
    fields = sign_in(fake)
    monkeypatch.setenv("ZEBRACAT_API_KEY", "sk-env")
    client = Zebracat(auth="account")
    assert client.get_account()["email"] == "a@b.c"
    assert client.auth_kind == "account"
    assert fake.sent[0]["authorization"] == f"Bearer {fields['access_token']}"
    assert "x-api-key" not in fake.sent[0]


@pytest.mark.parametrize("extra", [{"api_key": "sk"}, {"access_token": "zoa"}, {"access_token": lambda: "zoa"}])
def test_auth_with_a_key_or_a_token_is_an_error(fake, extra):
    sign_in(fake)
    with pytest.raises(ZebracatError, match="without api_key or a token"):
        Zebracat(auth="account", **extra)


def test_auth_account_uses_a_stored_api_key(fake):
    credentials.save({"api_key": API_KEY, "expires_at": "0001-01-01T00:00:00Z"})
    client = Zebracat(auth="account")
    client.get_account()
    assert client.auth_kind == "api_key"
    assert fake.sent[0]["x-api-key"] == API_KEY


def test_auth_account_when_nobody_is_signed_in(fake):
    with pytest.raises(SignInError, match="not signed in on this computer.*python -m zebracat login"):
        Zebracat(auth="account")
    with pytest.raises(ZebracatError, match="only value"):
        Zebracat(auth="browser")


def test_tokens_go_only_to_the_server_they_were_made_for(fake, stub):
    sign_in(fake)
    with pytest.raises(SignInError, match="You are signed in to"):
        Zebracat(auth="account", base_url=stub.url)
    sign_in(fake, token_endpoint=stub.url + "/api/oauth/token")
    with pytest.raises(SignInError):
        Zebracat(auth="account")
    assert stub.requests == []


def test_access_token_function_is_called_before_each_request(stub):
    stub.on("GET", "/api/v1/public/account", zebracat_reply({}))
    tokens = iter(["zoa_1", "zoa_2\n"])
    client = Zebracat(access_token=lambda: next(tokens), base_url=stub.url)
    client.get_account()
    client.get_account()
    assert [c.headers["authorization"] for c in stub.calls()] == ["Bearer zoa_1", "Bearer zoa_2"]
    assert client.auth_kind == "account"


@pytest.mark.parametrize("answer", [None, "", "zoa_\nsecret"])
def test_access_token_function_that_returns_no_token(stub, answer):
    with pytest.raises(ZebracatError, match="must return the token as a string") as info:
        Zebracat(access_token=lambda: answer, base_url=stub.url).get_account()
    assert "secret" not in str(info.value)
    with pytest.raises(ZebracatError, match="refresh_token"):
        Zebracat(access_token=lambda: "zoa", refresh_token="zor", client_id="c")


def zebracat_reply(body):
    from stub_server import Reply

    return Reply(200, body)


# ---------------------------------------------------------------------- refresh


def test_a_token_about_to_end_is_refreshed_before_the_call(fake):
    soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 90))
    old = sign_in(fake, expires_at=soon, a_field_from_a_newer_cli="kept")
    Zebracat(auth="account").get_account()
    new = stored()
    assert fake.refreshes == 1 and len(fake.sent) == 1
    assert new["access_token"] != old["access_token"] and new["refresh_token"] != old["refresh_token"]
    assert new["expires_at"].endswith("Z") and not credentials.needs_refresh(new)
    assert new["a_field_from_a_newer_cli"] == "kept" and new["base_url"] == fake.url
    if os.name != "nt":
        assert stat.S_IMODE(credentials.credentials_path().stat().st_mode) == 0o600


def test_a_401_refreshes_once(fake):
    fields = sign_in(fake)
    fake.access.clear()
    client = Zebracat(auth="account")
    assert client.get_account()["email"] == "a@b.c"
    assert fake.refreshes == 1 and stored()["access_token"] != fields["access_token"]


def test_a_401_after_the_refresh_is_raised(fake, monkeypatch):
    sign_in(fake)
    client = Zebracat(auth="account")
    monkeypatch.setattr(fake, "access", frozenset_that_forgets())
    with pytest.raises(AuthenticationError):
        client.get_account()
    assert fake.refreshes == 1


def frozenset_that_forgets():
    class Forgets(set):
        def __contains__(self, item):
            return False

    return Forgets()


def test_a_token_another_process_stored_is_used_without_a_refresh(fake):
    first = sign_in(fake)
    client = Zebracat(auth="account")
    fake.access.discard(first["access_token"])
    second = sign_in(fake)
    client.get_account()
    assert fake.refreshes == 0
    assert fake.sent[-1]["authorization"] == f"Bearer {second['access_token']}"


def test_an_ended_sign_in_says_to_sign_in_again_and_keeps_the_file(fake):
    fields = sign_in(fake, expires_at=PAST)
    fake.refresh.clear()
    with pytest.raises(AuthenticationError, match="has ended.*python -m zebracat login") as info:
        Zebracat(auth="account").get_account()
    assert fields["refresh_token"] not in str(info.value)
    assert stored() == fields


def test_a_failing_sign_in_server_is_not_an_ended_sign_in(fake):
    fields = sign_in(fake, expires_at=PAST)
    fake.token_status = 503
    with pytest.raises(InternalServerError):
        Zebracat(auth="account").get_account()
    assert stored() == fields
    fake.token_status = 200
    assert Zebracat(auth="account").get_account()


def test_signing_out_or_elsewhere_stops_a_running_client(fake, stub):
    sign_in(fake, expires_at=PAST)
    client = Zebracat(auth="account")
    sign_in(fake, base_url=stub.url, token_endpoint=stub.url + "/api/oauth/token")
    with pytest.raises(SignInError, match="You are signed in to"):
        client.get_account()
    credentials.clear()
    with pytest.raises(SignInError, match="no longer stored"):
        client.get_account()
    assert fake.sent == [] and stub.requests == []


READ_ACCOUNT = """
import sys
from zebracat import Zebracat
client = Zebracat(auth="account")
print("ready", flush=True)
sys.stdin.readline()
print(client.get_account()["email"])
"""


def test_processes_that_refresh_at_once_all_succeed(fake):
    sign_in(fake, expires_at=PAST)
    fake.refresh_delay = 0.3
    processes = [
        subprocess.Popen([sys.executable, "-c", READ_ACCOUNT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    for process in processes:  # each has read the same expired token before any of them refreshes
        assert process.stdout.readline() == "ready\n"
    for process in processes:
        process.stdin.write("\n")
        process.stdin.flush()
    results = [process.communicate(timeout=30) for process in processes]
    assert [out for out, _ in results] == ["a@b.c\n"] * 4, results
    assert (fake.refreshes, fake.reuses) == (1, 0)


def test_the_lock_waits_and_a_dead_ones_is_taken_over(tmp_path):
    credentials.save({})
    path = tmp_path / ".zebracat" / "credentials.lock"
    path.touch()
    threading.Timer(0.3, path.unlink).start()
    started = time.monotonic()
    with credentials.lock():
        assert time.monotonic() - started > 0.2
        assert path.exists()
    assert not path.exists()

    path.touch()
    os.utime(path, (time.time() - 31, time.time() - 31))
    with credentials.lock():
        assert time.time() - path.stat().st_mtime < 5


def test_a_lock_taken_over_is_not_released_by_its_old_holder(tmp_path):
    path = tmp_path / ".zebracat" / "credentials.lock"
    with credentials.lock():
        path.unlink()
        path.touch()
        os.utime(path, (1, 1))
    assert path.exists()


def test_a_lock_held_too_long_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials, "LOCK_WAIT_S", 0.1)
    credentials.save({})
    (tmp_path / ".zebracat" / "credentials.lock").touch()
    with pytest.raises(SignInError, match="credentials.lock"):
        with credentials.lock():
            pass


@pytest.mark.parametrize("text, ended", [
    (PAST, True), (FUTURE, False), ("2020-01-01T02:00:00+02:00", True), ("2020-01-01T02:00:00.5-02:00", True),
    ("0001-01-01T00:00:00Z", False), (None, False), ("soon", False),
])
def test_the_clis_times_are_read(text, ended):
    assert credentials.needs_refresh({"expires_at": text}) is ended


# ---------------------------------------------------------------------- login


def test_login_with_the_browser(fake, browser, capfd):
    account = zebracat.login("account")
    assert (account["email"], account["auth"], account["billing"]) == ("a@b.c", "account", "plan_credit")
    browser[0].join()
    assert browser[1].status_code == 200 and "close this tab" in browser[1].text
    fields = stored()
    assert credentials.has_account(fields) and fields["base_url"] == fake.url
    assert fake.clients[fields["client_id"]][0].startswith("http://127.0.0.1:")
    out, err = capfd.readouterr()
    assert fake.url + "/api/oauth/authorize?" in err
    assert not any(secret in out + err for secret in (fields["access_token"], fields["refresh_token"], "zac_"))
    assert Zebracat(auth="account").get_account()


def test_the_menu_offers_the_account_first(fake, browser, terminal, capsys):
    terminal.answers = [""]
    assert zebracat.login()["auth"] == "account"
    menu = capsys.readouterr().out
    assert menu.index("Sign in with your Zebracat account (opens your browser)") < menu.index("Enter an API key")

    terminal.answers = ["key", "2", f" {API_KEY}\n"]
    assert zebracat.login()["billing"] == "api_dollar_balance"
    assert stored() == {"api_key": API_KEY}


def test_login_without_a_browser_takes_the_pasted_code(fake, terminal, monkeypatch, capsys):
    monkeypatch.setattr(_login, "_headless", lambda: True)

    def read_the_page():
        link = next(line.strip() for line in capsys.readouterr().err.splitlines() if "authorize?" in line)
        return httpx.get(link).json()["code"]

    terminal.answers = [read_the_page]
    assert zebracat.login("account")["email"] == "a@b.c"
    assert fake.clients[stored()["client_id"]] == ["http://127.0.0.1/callback"]


def test_a_pasted_address_must_be_from_this_sign_in():
    assert _login._pasted_code("http://127.0.0.1:1/callback?code=c1&state=mine", "mine") == "c1"
    with pytest.raises(SignInError, match="another sign-in"):
        _login._pasted_code("http://127.0.0.1:1/callback?code=c1&state=theirs", "mine")
    with pytest.raises(SignInError, match="No code"):
        _login._pasted_code("", "mine")


def test_the_callback_ignores_another_state_and_listens_only_here():
    with _login._Callback("mine") as callback:
        assert callback._server.server_address[0] == "127.0.0.1"
        assert httpx.get(callback.redirect_uri, params={"code": "evil", "state": "theirs"}).status_code == 400
        assert httpx.get(callback.redirect_uri.replace("callback", "other")).status_code == 404
        with pytest.raises(SignInError, match="did not come back in time"):
            callback.wait(0.3)
        httpx.get(callback.redirect_uri, params={"code": "c1", "state": "mine"})
        assert callback.wait(5) == "c1"
    with pytest.raises(httpx.ConnectError):
        httpx.get(callback.redirect_uri)


def test_a_failed_login_keeps_the_sign_in_that_works(fake, browser, monkeypatch):
    fields = sign_in(fake)
    fake.deny = True
    with pytest.raises(SignInError, match="you chose Deny"):
        zebracat.login("account")
    fake.deny, fake.token_status = False, 500
    with pytest.raises(SignInError, match="code was not accepted"):
        zebracat.login("account")
    with pytest.raises(SignInError, match="API key was refused"):
        zebracat.login(api_key="sk-bad")
    with pytest.raises(SignInError, match="not an API key") as info:
        zebracat.login(api_key="sk-good\u2026")
    assert "sk-good" not in str(info.value)
    monkeypatch.setattr(webbrowser, "open", lambda link: False)
    with pytest.raises(SignInError, match="did not come back in time"):
        zebracat.login("account", timeout=0.3)
    assert stored() == fields and fake.revoked == []


def test_a_new_login_ends_the_one_it_replaces(fake, browser):
    old = sign_in(fake)
    zebracat.login("account")
    assert fake.revoked == [old["refresh_token"], old["access_token"]]


def test_an_endpoint_on_another_host_is_refused(fake, browser):
    fake.endpoint_base = "https://example.com"
    with pytest.raises(SignInError, match="not on http://127.0.0.1"):
        zebracat.login("account")
    assert fake.clients == {} and browser == []


def test_no_terminal_means_no_menu_and_no_prompt(fake, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(_login, "_headless", lambda: True)
    with pytest.raises(SignInError, match="no terminal.*ZEBRACAT_API_KEY"):
        zebracat.login()
    with pytest.raises(SignInError, match="no terminal"):
        zebracat.login("api_key")
    with pytest.raises(SignInError, match="no terminal to paste"):
        zebracat.login("account")
    assert fake.clients == {}


def test_login_arguments_that_do_not_go_together(fake):
    with pytest.raises(ZebracatError, match="takes no api_key"):
        zebracat.login("account", api_key="sk")
    with pytest.raises(ZebracatError, match="Unknown login method"):
        zebracat.login("password")


def test_the_server_cannot_be_reached(monkeypatch):
    with FakeZebracat() as gone:
        pass
    monkeypatch.setenv("ZEBRACAT_BASE_URL", gone.url)
    with pytest.raises(APIConnectionError, match="Could not reach the Zebracat sign-in server"):
        zebracat.login("account", browser=True)


# ---------------------------------------------------------------------- logout, whoami, the command


def test_logout_ends_the_sign_in_and_removes_the_file(fake):
    fields = sign_in(fake)
    assert zebracat.logout() is True
    assert fake.revoked == [fields["refresh_token"], fields["access_token"]]
    assert not credentials.credentials_path().exists()
    assert zebracat.logout() is True


def test_logout_without_the_server_or_with_a_damaged_file(fake, capsys):
    with FakeZebracat() as gone:
        pass
    sign_in(fake, base_url=gone.url, revocation_endpoint=gone.url + "/api/oauth/revoke")
    assert main(["logout"]) == 0
    assert "did not confirm" in capsys.readouterr().out
    assert not credentials.credentials_path().exists()

    credentials.credentials_path().write_text("{half")
    with pytest.raises(SignInError, match="Could not read"):
        Zebracat(auth="account")
    assert zebracat.logout() is True


def test_whoami_says_what_is_used(fake, monkeypatch):
    sign_in(fake)
    assert zebracat.whoami()["source"] == "stored" and zebracat.whoami()["billing"] == "plan_credit"
    monkeypatch.setenv("ZEBRACAT_API_KEY", API_KEY)
    who = zebracat.whoami()
    assert (who["source"], who["auth"], who["billing"]) == ("environment", "api_key", "api_dollar_balance")


def test_the_command(fake, browser, capsys, monkeypatch):
    assert main(["login", "--web"]) == 0
    out = capsys.readouterr().out
    assert "Signed in as a@b.c." in out and "plan's credit (480 of 600 credits left)" in out
    assert main(["whoami"]) == 0
    assert "Signed in with: your Zebracat account" in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.StringIO(API_KEY + "\n"))
    assert main(["login", "--with-api-key"]) == 0
    assert "API dollar balance ($12.50 left)" in capsys.readouterr().out
    assert main(["logout"]) == 0
    assert main(["whoami"]) == 1
    assert "not signed in" in capsys.readouterr().err


def test_ctrl_c_at_the_menu_changes_nothing(fake, terminal, capsys):
    fields = sign_in(fake)

    def ctrl_c():
        raise KeyboardInterrupt

    terminal.answers = [ctrl_c]
    assert main(["login"]) == 130
    assert stored() == fields


def test_the_command_in_a_script_ends_at_once():
    done = subprocess.run([sys.executable, "-m", "zebracat", "login"], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=20)
    assert done.returncode == 1 and "There is no terminal" in done.stderr and "Traceback" not in done.stderr
    assert not (pathlib.Path(os.environ["HOME"]) / ".zebracat").exists()
