"""The sign-in stored on this computer: ``~/.zebracat/credentials.json``, one file shared with the Zebracat CLI.

It holds either ``api_key`` or an account sign-in's tokens. The format and the lock belong to the CLI: a change here
that the CLI does not know breaks the sign-in of both.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from ._errors import SignInError

#: A lock older than this was left by a process that died.
LOCK_STALE_S = 30.0
#: Longer than ``LOCK_STALE_S``, so a dead process's lock is taken over instead of reported.
LOCK_WAIT_S = 45.0
#: A token this close to its end is refreshed before it is used.
REFRESH_EARLY = timedelta(minutes=2)

_TOKEN_FIELDS = ("access_token", "refresh_token", "client_id", "token_endpoint", "base_url")


def credentials_path() -> Path:
    return Path.home() / ".zebracat" / "credentials.json"


def _make_folder() -> Path:
    folder = credentials_path().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def load() -> Dict[str, Any]:
    """The stored fields, or ``{}`` when nothing is stored."""
    path = credentials_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SignInError(f"Could not read {path} ({type(exc).__name__}). Sign in again: python -m zebracat login") from exc
    if not isinstance(data, dict):
        raise SignInError(f"{path} does not hold a sign-in. Sign in again: python -m zebracat login")
    return data


def save(fields: Dict[str, Any]) -> None:
    """Replace the file in one step, readable only by its owner."""
    folder = _make_folder()
    # mkstemp creates the file 0600, before anything is in it.
    handle, temporary = tempfile.mkstemp(prefix=".credentials.json.", dir=str(folder))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(fields, out, indent=2)
        os.replace(temporary, credentials_path())
    except BaseException:
        os.unlink(temporary)
        raise


def clear() -> None:
    try:
        credentials_path().unlink()
    except FileNotFoundError:
        pass


@contextmanager
def lock() -> Iterator[None]:
    """Hold ``credentials.lock``, the file the CLI also creates while it changes the credentials."""
    path = _make_folder() / "credentials.lock"
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            handle = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            pass
        except PermissionError:
            # Windows answers this for a moment while the last holder's file is being deleted.
            if os.name != "nt":
                raise
        try:
            if time.time() - path.stat().st_mtime > LOCK_STALE_S:
                path.unlink()
                continue
        except FileNotFoundError:
            continue
        if time.monotonic() > deadline:
            raise SignInError(f"Another program has held {path} for too long. If none is running, delete that file.")
        time.sleep(0.05)
    mine = os.fstat(handle)
    os.close(handle)
    try:
        yield
    finally:
        try:
            now = path.stat()
            # After LOCK_STALE_S somebody else may hold it: leave their lock alone.
            if (now.st_ino, now.st_mtime_ns) == (mine.st_ino, mine.st_mtime_ns):
                path.unlink()
        except FileNotFoundError:
            pass


def has_account(fields: Dict[str, Any]) -> bool:
    return all(fields.get(name) for name in _TOKEN_FIELDS)


def expiry_text(expires_in: Any) -> Optional[str]:
    """``expires_at`` for a token that lasts ``expires_in`` seconds, as the CLI writes it."""
    if not expires_in:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))).strftime("%Y-%m-%dT%H:%M:%SZ")


def needs_refresh(fields: Dict[str, Any]) -> bool:
    expires_at = _parse_time(fields.get("expires_at"))
    return expires_at is not None and datetime.now(timezone.utc) + REFRESH_EARLY > expires_at


def _parse_time(text: Any) -> Optional[datetime]:
    """The CLI's RFC 3339 time: up to nine decimals, and year 1 for "not known"."""
    if not text:
        return None
    # fromisoformat before Python 3.11 takes neither "Z" nor nine decimals; whole seconds are enough here.
    offset = str(text)[19:].lstrip(".0123456789")
    try:
        when = datetime.fromisoformat(str(text)[:19] + ("+00:00" if offset in ("", "Z") else offset))
    except ValueError:
        return None  # then a 401 says when the token has ended
    return None if when.year == 1 else when
