#!/usr/bin/env python3
"""Contract check: does this Python have a tr-trade-api that fetch_wrapper.py can use?

The app no longer installs the library itself. It runs on the runtime shared by
the Trade Republic apps (`apps/tr_common/python`), which the tr_trade deploy
writes. This script is the guard between the two: it imports the library and
checks every name, parameter and field the app's Python code touches. No
network, no profile, no session.

Run it with the interpreter the app will use:

    <runtime>/.venv/bin/python python/check_runtime.py

Exit 0 and one `OK` line when everything is there; exit 1 with one line per
missing piece otherwise. `scripts/deploy.sh` runs it against the server's
runtime BEFORE it touches the app, and `tests/test_runtime_contract.py` runs it
against a local checkout of the library.

Why it exists: the first port of fetch_wrapper.py (16.12.2026) passed its unit
tests while calling five things the library does not have, because no test
imported the library.
"""
from __future__ import annotations

import dataclasses
import inspect
import sys

MIN_VERSION = (0, 1, 1)


def _params(fn) -> set[str]:
    return set(inspect.signature(fn).parameters)


def _fields(cls) -> set[str]:
    return {f.name for f in dataclasses.fields(cls)}


def check() -> list[str]:
    """Return the list of problems; empty means the runtime is usable."""
    problems: list[str] = []

    def need(cond: bool, what: str) -> None:
        if not cond:
            problems.append(what)

    try:
        import tr_trade
    except ImportError as e:
        return [f"tr_trade is not importable in {sys.executable}: {e}"]

    version = getattr(tr_trade, "__version__", "0")
    try:
        parsed = tuple(int(x) for x in version.split(".")[:3])
    except ValueError:
        parsed = (0,)
    need(parsed >= MIN_VERSION, f"tr_trade {version} is older than {'.'.join(map(str, MIN_VERSION))}")

    try:
        from tr_trade import (  # noqa: F401
            Profile, TrClient, account, accounts, auth, cookies, portfolio,
            profiles, protocol, savings_plans, transactions, transport,
        )
        from tr_trade import cli as tr_cli
        from tr_trade import exceptions as exc
    except ImportError as e:
        return problems + [f"import failed: {e}"]

    # exceptions the wrapper catches
    for name in ("ApiError", "MissingSessionCookies", "ProfileNotFound",
                 "SessionBusy", "SessionExpired", "TrApiError"):
        need(hasattr(exc, name), f"exceptions.{name} missing")
    for name in ("InvalidCredentials", "LoginError", "RateLimited", "LoginApprovalTimeout"):
        need(hasattr(auth, name), f"auth.{name} missing")

    # profiles
    for name in ("load", "create", "set_active"):
        need(callable(getattr(profiles, name, None)), f"profiles.{name} missing")
    if hasattr(profiles, "create"):
        need({"jurisdiction", "name"} <= _params(profiles.create), "profiles.create lacks jurisdiction/name")
    need("cookies_file" in dir(Profile), "Profile.cookies_file missing")

    # session
    need(callable(getattr(auth, "refresh_session", None)), "auth.refresh_session missing")
    if hasattr(auth, "RefreshResult"):
        need({"ok", "status_code", "error"} <= _fields(auth.RefreshResult), "auth.RefreshResult lacks ok/status_code/error")
    else:
        problems.append("auth.RefreshResult missing")
    if callable(getattr(auth, "web_login_v2", None)):
        need({"timeout", "interval", "log"} <= _params(auth.web_login_v2), "auth.web_login_v2 lacks timeout/interval/log")
    else:
        problems.append("auth.web_login_v2 missing")
    need(hasattr(auth, "SESSION_REFRESH_INTERVAL_SEC"), "auth.SESSION_REFRESH_INTERVAL_SEC missing")
    need(callable(getattr(cookies, "save_to_file", None)), "cookies.save_to_file missing")

    # portfolio
    need(callable(getattr(portfolio, "snapshot_full", None)), "portfolio.snapshot_full missing")
    if callable(getattr(portfolio, "compact_portfolio_by_type", None)):
        need("sec_acc_no" in _params(portfolio.compact_portfolio_by_type),
             "portfolio.compact_portfolio_by_type lacks sec_acc_no")
    else:
        problems.append("portfolio.compact_portfolio_by_type missing")

    # account pairs: plain dataclasses, no default_pair()
    need(callable(getattr(accounts, "account_pairs", None)), "accounts.account_pairs missing")
    if hasattr(accounts, "AccountsResponse") and hasattr(accounts, "AccountPair"):
        need("pairs" in _fields(accounts.AccountsResponse), "accounts.AccountsResponse.pairs missing")
        need({"account_type", "securities_account_id"} <= _fields(accounts.AccountPair),
             "accounts.AccountPair lacks account_type/securities_account_id")
    else:
        problems.append("accounts.AccountsResponse / AccountPair missing")

    # timeline on one WebSocket
    need(callable(getattr(protocol, "fetch_one", None)), "protocol.fetch_one missing")
    if callable(getattr(protocol, "fetch_one", None)):
        need(list(inspect.signature(protocol.fetch_one).parameters)[:2] == ["ws", "payload"],
             "protocol.fetch_one is not fetch_one(ws, payload, ...)")
    need(hasattr(transport, "TrWebSocket"), "transport.TrWebSocket missing")
    need(callable(getattr(transport, "load_cookies", None)), "transport.load_cookies missing")

    # savings plans: SavingsPlan dataclasses
    need(callable(getattr(savings_plans, "list_plans", None)), "savings_plans.list_plans missing")
    if hasattr(savings_plans, "SavingsPlan"):
        wanted = {"instrument_id", "amount", "interval", "currency", "paused",
                  "next_execution_date", "previous_execution_date", "instrument_type"}
        missing = wanted - _fields(savings_plans.SavingsPlan)
        need(not missing, f"savings_plans.SavingsPlan lacks {sorted(missing)}")
    else:
        problems.append("savings_plans.SavingsPlan missing")

    # CLI subcommands TrService.php shells out to
    src = inspect.getsource(tr_cli)
    for sub in ("ping", "refresh", "docs-download"):
        need(f'"{sub}"' in src, f"CLI subcommand {sub} missing")

    return problems


def main() -> int:
    problems = check()
    if problems:
        for p in problems:
            print(f"MISSING: {p}")
        return 1
    import tr_trade
    print(f"OK: tr_trade {tr_trade.__version__} has everything fetch_wrapper.py uses ({sys.executable})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
