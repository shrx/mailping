#!/usr/bin/env python3
"""One-time FindMy login for mailping.

Logs into the FindMy account, completes 2FA interactively, and saves the
session to account.json so poll.py can run unattended afterwards.

Run:  python receiver/login.py
"""
from __future__ import annotations

import getpass
import sys
from pathlib import Path

from findmy.reports import AppleAccount, LocalAnisetteProvider, LoginState

HERE = Path(__file__).resolve().parent
ACCOUNT_JSON = HERE / "account.json"  # SECRET: holds FindMy session tokens


def main() -> int:
    if ACCOUNT_JSON.exists():
        print(f"{ACCOUNT_JSON} already exists. Delete it to re-login.")
        return 0

    email = input("FindMy account email: ").strip()
    password = getpass.getpass("Password: ")

    acc = AppleAccount(LocalAnisetteProvider())
    state = acc.login(email, password)
    print("login state:", state)

    if state == LoginState.REQUIRE_2FA:
        methods = acc.get_2fa_methods()
        for i, m in enumerate(methods):
            print(f"  [{i}] {m}")
        choice = int(input("Pick a 2FA method #: "))
        method = methods[choice]
        method.request()
        code = input("Enter the 2FA code you received: ").strip()
        state = method.submit(code)
        print("login state:", state)

    if state not in (LoginState.LOGGED_IN, LoginState.AUTHENTICATED):
        print("Login did not complete. Final state:", state)
        return 1

    acc.to_json(ACCOUNT_JSON)
    print(f"Saved session to {ACCOUNT_JSON} (account: {acc.account_name})")
    print("You can now run receiver/poll.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
