"""``python -m zebracat``: sign in, sign out and see who is signed in."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Dict, List, Optional

from ._errors import ZebracatError
from ._login import can_ask, login, logout, whoami

_KEY_IN_ENVIRONMENT = (
    'Note: ZEBRACAT_API_KEY is set. Zebracat() uses that key; Zebracat(auth="account") uses the stored sign-in.'
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m zebracat", description="Sign in to Zebracat on this computer, for Python and the Zebracat CLI."
    )
    commands = parser.add_subparsers(dest="command", metavar="command", required=True)
    sign_in = commands.add_parser("login", help="sign in with your account or an API key")
    how = sign_in.add_mutually_exclusive_group()
    how.add_argument("--web", action="store_true", help="sign in with your account, without asking how")
    how.add_argument(
        "--no-browser", action="store_true", help="sign in with your account: print the link and paste the code it shows"
    )
    how.add_argument("--with-api-key", action="store_true", help="enter an API key (hidden), or pipe it in")
    commands.add_parser("logout", help="sign out and remove the stored sign-in")
    commands.add_parser("whoami", help="show the account, its credit and what pays")
    return parser


def _login(args: argparse.Namespace) -> None:
    if args.with_api_key:
        account = login("api_key") if can_ask() else login(api_key=sys.stdin.readline())
    elif args.web or args.no_browser:
        account = login("account", browser=False if args.no_browser else None)
    else:
        account = login()
    print(f"Signed in as {account.get('email') or 'your account'}.")
    _print_billing(account)
    print('Use it in Python: Zebracat(auth="account")')
    if os.environ.get("ZEBRACAT_API_KEY"):
        print(_KEY_IN_ENVIRONMENT)


def _logout() -> None:
    if logout():
        print("Signed out.")
    else:
        print("Signed out on this computer. The server did not confirm it: remove it under Developers → Connected apps "
              "on studio.zebracat.ai.")
    if os.environ.get("ZEBRACAT_API_KEY"):
        print("Note: ZEBRACAT_API_KEY is still set, and Zebracat() uses it.")


def _whoami() -> None:
    account = whoami()
    print(f"Email: {account.get('email')}")
    print(f"Plan: {account.get('plan_name') or account.get('plan') or 'none'}")
    ways = {
        ("account", "stored"): "your Zebracat account",
        ("api_key", "stored"): "a stored API key",
        ("api_key", "environment"): "the API key in ZEBRACAT_API_KEY",
    }
    print(f"Signed in with: {ways[account['auth'], account['source']]}")
    _print_billing(account)


def _print_billing(account: Dict[str, Any]) -> None:
    if account["billing"] == "plan_credit":
        credit = account.get("account_credit") or {}
        left = f" ({credit['remaining']:g} of {credit['limit']:g} credits left)" if credit.get("limit") else ""
        print(f"Videos spend your plan's credit{left}.")
    else:
        balance = account.get("api_dollar_balance")
        print("Videos spend your API dollar balance" + (f" (${balance} left)." if balance is not None else "."))


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "login":
            _login(args)
        elif args.command == "logout":
            _logout()
        else:
            _whoami()
    except KeyboardInterrupt:
        print("\nCancelled; nothing was changed.", file=sys.stderr)
        return 130
    except ZebracatError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
