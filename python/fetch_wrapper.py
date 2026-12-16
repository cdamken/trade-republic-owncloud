#!/usr/bin/env python3
"""Per-user Trade Republic fetch wrapper, invoked by OCA\\TradeRepublic\\Service\\TrService.

Diffs vs. Trade-Republic-Dashboard/app/tr_fetch.py:

  * Profile dir is supplied via --profile-dir (per ownCloud user) instead of
    the global ``~/.tr-api/``. We do this by re-pointing HOME to that dir, so
    tr-api's ``~/.tr-api/profiles/<phone>/`` lands inside it.
  * Output dir is supplied via --data-dir (per-user data dir under ownCloud's
    datadirectory).
  * Credentials come from env (TR_PHONE / TR_PIN) injected by the PHP layer
    after decrypting the per-user prefs — there's no ~/.pytr/credentials file.
  * Analytics is computed inline (no subprocess) so this script is the single
    point of entry from PHP.

Exit codes (kept identical to TR-Dashboard's so the PHP layer's mapping is
the same as in server.py):

  0   success
  10  session expired AND no --mfa-code provided     → browser shows MFA modal
  11  --mfa-code rejected by TR (or PIN_INVALID)
  12  Bad credentials in env (TR_PHONE / TR_PIN)
  20  Network / TR API error (transient)
  21  Rate-limited by Trade Republic
  30  Local processing / configuration error
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
import traceback
import urllib.request
import urllib.error
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# EventType / EventSubType: raw TR strings captured for debugging.
# Mirrors gbm-dashboard tr_fetch.py — see comment there.
CSV_COLUMNS = ["Date", "Type", "Value", "Note", "ISIN", "Shares",
               "Fees", "Taxes", "ISIN2", "Shares2",
               "EventType", "EventSubType"]


# ============================================================================
# Portfolio analytics helpers (XIRR, forward dividends, yield on cost,
# top contributors, benchmark fetch). Mirror of Dashboard's analyze_analytics.
# Added 2026-06-01.
# ============================================================================

def _xirr_npv(rate, days, amounts):
    return sum(a / (1 + rate) ** (d / 365.0) for a, d in zip(amounts, days))


def xirr(cash_flows, tol=1e-7):
    """Annualized money-weighted return (Newton + bisection fallback). %."""
    if not cash_flows or len(cash_flows) < 2:
        return None
    cash_flows = sorted(cash_flows, key=lambda x: x[0])
    t0 = cash_flows[0][0]
    days = [(d - t0).days for d, _ in cash_flows]
    amounts = [float(a) for _, a in cash_flows]
    if all(a >= 0 for a in amounts) or all(a <= 0 for a in amounts):
        return None
    for guess in (0.10, 0.0, -0.10, 0.30, -0.30, 0.50):
        rate = guess
        for _ in range(80):
            try:
                npv  = _xirr_npv(rate, days, amounts)
                dnpv = sum(-d / 365.0 * a / (1 + rate) ** (d / 365.0 + 1)
                           for a, d in zip(amounts, days))
            except (OverflowError, ZeroDivisionError):
                break
            if abs(dnpv) < 1e-12:
                break
            new_rate = rate - npv / dnpv
            if new_rate <= -0.999:
                new_rate = -0.99
            if abs(new_rate - rate) < tol:
                return round(new_rate * 100, 2)
            rate = new_rate
    lo, hi = -0.95, 10.0
    try:
        f_lo = _xirr_npv(lo, days, amounts)
        f_hi = _xirr_npv(hi, days, amounts)
    except (OverflowError, ZeroDivisionError):
        return None
    if f_lo * f_hi > 0:
        return None
    for _ in range(120):
        mid = (lo + hi) / 2
        try:
            f_mid = _xirr_npv(mid, days, amounts)
        except (OverflowError, ZeroDivisionError):
            return None
        if abs(f_mid) < tol or abs(hi - lo) < tol:
            return round(mid * 100, 2)
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return round(((lo + hi) / 2) * 100, 2)


def forward_dividend_income(div_payments, today):
    """Scale last-N-days Dividend rows up to a full year. Returns (eur, days, n)."""
    if not div_payments or not today:
        return None, 0, 0
    cutoff = (today - timedelta(days=365)).isoformat()
    relevant = [p for p in div_payments
                if p.get('date', '') >= cutoff and p.get('type') == 'Dividend']
    if not relevant:
        return None, 0, 0
    dates = sorted(p['date'] for p in relevant)
    try:
        d_first = datetime.fromisoformat(dates[0]).date()
        d_last  = datetime.fromisoformat(dates[-1]).date()
    except ValueError:
        return None, 0, 0
    span_days = max(1, (d_last - d_first).days)
    if span_days < 90:
        return None, span_days, len(relevant)
    total = sum(float(p.get('amount', 0) or 0) for p in relevant)
    scaled = total * (365.0 / span_days) if span_days < 365 else total
    return round(scaled, 2), span_days, len(relevant)


def fetch_benchmark_monthly(symbol, start_date, end_date, cache_path=None):
    """Yahoo Finance monthly closes. Cached 24h. Returns [] on any failure."""
    if cache_path and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text())
            fetched_at = datetime.fromisoformat(cached.get('fetched_at', '1970-01-01T00:00:00'))
            if (datetime.now() - fetched_at).total_seconds() < 86400:
                if cached.get('symbol') == symbol and cached.get('history'):
                    return cached['history']
        except (json.JSONDecodeError, ValueError, KeyError):
            pass
    try:
        p1 = int(datetime.combine(start_date, datetime.min.time()).timestamp())
        p2 = int(datetime.combine(end_date,   datetime.min.time()).timestamp())
        # interval=1d so the benchmark replay line moves day-by-day,
        # not in monthly stair-steps.
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
               f"?period1={p1}&period2={p2}&interval=1d&events=history")
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as r:
            payload = json.loads(r.read())
        result = payload.get('chart', {}).get('result', [{}])[0]
        ts = result.get('timestamp', []) or []
        closes = result.get('indicators', {}).get('quote', [{}])[0].get('close', []) or []
        history = []
        for t, c in zip(ts, closes):
            if c is None:
                continue
            d = datetime.fromtimestamp(t, tz=timezone.utc).date().isoformat()
            history.append({"date": d, "close": round(float(c), 4)})
        if cache_path and history:
            _atomic_write_text(cache_path, json.dumps({
                "symbol":     symbol,
                "fetched_at": datetime.now().isoformat(timespec='seconds'),
                "history":    history,
            }, indent=2))
        return history
    except (urllib.error.URLError, urllib.error.HTTPError,
            ValueError, KeyError, TimeoutError) as e:
        sys.stderr.write(f"[benchmark] {symbol} fetch failed: {e}\n")
        return []


def replay_against_benchmark(daily_cost_basis, bench_history):
    """Replay the user's DAILY committed-capital trajectory against a
    benchmark — one value per calendar day.

    Mirror of Trade-Republic-Dashboard/app/analyze_analytics.py (and
    gbm-dashboard's JS _replayBenchmark): all three trios share one
    algorithm. The old monthly version keyed the benchmark by YYYY-MM and
    produced stair-steps; Yahoo gives daily closes (interval=1d), so we walk
    every calendar day, carrying the last close across weekends/holidays.

    daily_cost_basis: list of {date, value} — the same cumulative cost-basis
        series the user's line plots. bench_history: list of {date, close}.
    """
    if not daily_cost_basis or not bench_history:
        return []
    bench_by_day = {h['date']: h['close'] for h in bench_history}
    bench_dates = sorted(bench_by_day.keys())
    if not bench_dates:
        return []
    cb_by_day = {h['date']: h['value'] for h in daily_cost_basis}
    user_dates = sorted(cb_by_day.keys())
    cur = datetime.fromisoformat(user_dates[0]).date()
    end = max(datetime.fromisoformat(bench_dates[-1]).date(), datetime.now().date())

    units = 0.0
    prev_cb = None
    last_close = None
    out = []
    while cur <= end:
        ds = cur.isoformat()
        c = bench_by_day.get(ds)
        if c is not None:
            last_close = c
        if ds in cb_by_day:
            cb = cb_by_day[ds]
            delta = cb if prev_cb is None else (cb - prev_cb)
            if delta != 0 and last_close and last_close > 0:
                units += delta / last_close
            prev_cb = cb
        if last_close and last_close > 0 and units != 0:
            out.append({"date": ds, "value": round(units * last_close, 2)})
        cur += timedelta(days=1)
    return out

# TR's eventType → dashboard CSV "Type" column.
# Kept in sync with Trade-Republic-Dashboard/app/tr_fetch.py — see commit
# 4997e85 there for the full rationale and the 2026-05-28 live distribution.
# Short version: TR renamed almost every eventType during 2026. Without
# the new names the CSV drops ~95% of returned events. Old names kept
# under "# legacy" so pytr-era CSV rows don't downgrade on re-processing.
EVENT_TYPE_MAP: dict[str, str] = {
    # Cash in
    "BANK_TRANSACTION_INCOMING":           "Deposit",
    "CARD_REFUND":                         "Deposit",
    # legacy
    "INCOMING_TRANSFER":                   "Deposit",
    "INCOMING_TRANSFER_DELEGATION":        "Deposit",
    "PAYMENT_INBOUND":                     "Deposit",
    "PAYMENT_INBOUND_SEPA_DIRECT_DEBIT":   "Deposit",
    "card_refund":                         "Deposit",

    # Cash out: card spending (consumption). Mirrors upstream — see
    # Trade-Republic-Dashboard@b831205 for the split rationale.
    "CARD_TRANSACTION":                    "Removal",
    "CRYPTO_TRANSFER_NETWORK_FEE":         "Removal",
    # legacy
    "card_successful_transaction":         "Removal",

    # Cash out: withdrawals from TR back to a non-TR bank account.
    # Still the user's money — tracked separately so analytics shows
    # "money committed to TR" net of withdrawals without conflating it
    # with day-to-day card consumption.
    "BANK_TRANSACTION_OUTGOING":           "Withdrawal",
    "BANK_TRANSACTION_OUTGOING_DIRECT_DEBIT": "Withdrawal",
    "BANK_TRANSACTION_OUTGOING_SCHEDULED": "Withdrawal",
    # legacy
    "OUTGOING_TRANSFER":                   "Withdrawal",
    "OUTGOING_TRANSFER_DELEGATION":        "Withdrawal",
    "PAYMENT_OUTBOUND":                    "Withdrawal",

    # Tax flows
    "SSP_TAX_CORRECTION":                  "Tax Refund",
    # legacy
    "ssp_tax_correction_invoice":          "Tax Refund",
    "TAX_REFUND":                          "Tax Refund",

    # Trading — SAVINGSPLAN / SPARE_CHANGE / SAVEBACK are always buys,
    # so straight-map to Buy. Manual trades go through _classify_trade
    # (amount-sign based).
    "TRADING_SAVINGSPLAN_EXECUTED":        "Buy",
    "SPARE_CHANGE_AGGREGATE":              "Buy",
    "SAVEBACK_AGGREGATE":                  "Buy",
    "TRADING_TRADE_EXECUTED":              "Trade",
    "PRIVATE_MARKET_FUND_TRADE_EXECUTED":  "Trade",
    # legacy
    "TRADE_INVOICE":                       "Trade",
    "ORDER_EXECUTED":                      "Trade",

    # Income (dividends, interest, bond coupons). Both CORPORATE_ACTION_CASH
    # and the _NON_DIVIDEND variant route through _classify_corporate_action
    # (subtitle keyword inspection) so bond coupons become "Interest" and
    # maturities become "Bond redemption".
    "SSP_CORPORATE_ACTION_CASH":              "Dividend",
    "SSP_CORPORATE_ACTION_CASH_NON_DIVIDEND": "Dividend",
    "INTEREST_PAYOUT":                        "Interest",
    "INTEREST_PAYOUT_CREATED":                "Interest",
    # Auto-reinvested dividends (TR started this Nov 2026). TR does NOT emit a
    # separate positive cash credit: the dividend is converted straight into a
    # buy, and the only monetary event is the reinvestment with a NEGATIVE
    # value (the cash leg of the purchase = the dividend amount, net of tax).
    # Count TRADE_EXECUTED (the fill) as dividend income so totals stay right;
    # it carries its own "Reinvestment" type so the UI can mark it distinctly.
    # ORDER_CREATED (the intent) is left Unknown on purpose so the same
    # reinvestment is not counted twice.
    "DIVIDEND_REINVESTMENT_TRADE_EXECUTED":   "Reinvestment",
    # legacy
    "CREDIT":                                 "Dividend",
    "DIVIDEND":                               "Dividend",
    "ssp_corporate_action_invoice_cash":      "Dividend",

    # Other cash events from pytr's catalog (real-user data).
    "SAVINGS_PLAN_EXECUTED":                  "Buy",
    "CRYPTO_TRANSACTION_INCOMING":            "Deposit",
    "CRYPTO_TRANSACTION_OUTGOING":            "Withdrawal",
    "PAYMENT_INBOUND_CREDIT_CARD":            "Deposit",
    "GIFTER_TRANSACTION":                     "Deposit",
    "STOCK_PERK_REFUNDED":                    "Deposit",
    "SSP_SECURITIES_TRANSFER_OUTGOING":       "Withdrawal",

    # Order lifecycle events (non-cash, useful in Ledger / audits).
    "ORDER_CANCELED":                         "Cancelled",
    "TRADING_ORDER_CANCELLED":                "Cancelled",
    "ORDER_EXPIRED":                          "Expired",
    "TRADING_ORDER_EXPIRED":                  "Expired",
    "TRADING_ORDER_REJECTED":                 "Rejected",
    "TRADING_ORDER_CREATED":                  "Pending",
}

PENDING_LOGIN_TTL_SECONDS = 5 * 60


# ---------------------------------------------------------------------------
# tr-api imports (deferred so a missing install gives a clean exit 30)
# ---------------------------------------------------------------------------
def _import_tr_api():
    try:
        from tr_trade import (
            Profile,
            TrClient,
            account,
            auth,
            portfolio as tr_portfolio,
            profiles,
            transactions as tr_transactions,
        )
        from tr_trade.exceptions import (
            ApiError,
            MissingSessionCookies,
            ProfileNotFound,
            SessionExpired,
            TrApiError,
        )
        from tr_trade.auth import InvalidCredentials, LoginError, RateLimited
        from tr_trade import cookies as tr_cookies
    except ImportError as e:
        sys.stderr.write(
            f"ERROR: tr-trade-api is not installed in this Python ({sys.executable}).\n"
            f"  {e}\n"
            f"Install it in the venv pointed at by trade_republic.python_bin:\n"
            f"  pip install tr-trade-api\n"
        )
        sys.exit(30)
    return {
        "Profile": Profile, "TrClient": TrClient,
        "account": account, "auth": auth,
        "portfolio": tr_portfolio, "profiles": profiles,
        "transactions": tr_transactions,
        "ApiError": ApiError, "MissingSessionCookies": MissingSessionCookies,
        "ProfileNotFound": ProfileNotFound, "SessionExpired": SessionExpired,
        "TrApiError": TrApiError,
        "InvalidCredentials": InvalidCredentials, "LoginError": LoginError,
        "RateLimited": RateLimited,
        "cookies": tr_cookies,
    }


# ---------------------------------------------------------------------------
# Two-step login state (persisted between /update requests for the same user)
# ---------------------------------------------------------------------------
def _save_pending(data_dir: Path, phone: str, process_id: str) -> None:
    payload = {"phone": phone, "process_id": process_id, "issued_at": int(time.time())}
    _atomic_write_text(data_dir / ".pending_login.json",
                       json.dumps(payload), mode=0o600)


def _load_pending(data_dir: Path, phone: str) -> str | None:
    path = data_dir / ".pending_login.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if data.get("phone") != phone:
        return None
    issued = int(data.get("issued_at") or 0)
    if int(time.time()) - issued > PENDING_LOGIN_TTL_SECONDS:
        return None
    pid = data.get("process_id")
    return pid if isinstance(pid, str) and pid else None


def _clear_pending(data_dir: Path) -> None:
    try:
        (data_dir / ".pending_login.json").unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Authenticated client
# ---------------------------------------------------------------------------
def get_authenticated_client(tr, phone: str, pin: str, data_dir: Path,
                             mfa_code: str | None, approve_login: bool = False):
    """Return an authenticated TrClient, or exit along the way.

    v2 push-approval routes:
      - cookies still valid            → use them as-is.
      - cookies stale, approve_login=0 → exit 15 (tell UI to prompt approval).
      - cookies stale, approve_login=1 → v2 login: block until the user
        approves the push in the TR app (or exit 22 on timeout).
    """
    profiles = tr["profiles"]
    TrClient = tr["TrClient"]

    try:
        prof = profiles.load(phone)
    except tr["ProfileNotFound"]:
        prof = profiles.create(phone, jurisdiction="DE", name="ownCloud")
    profiles.set_active(phone)

    # Try existing cookies — if a recent login is still good, we're done.
    try:
        client = TrClient.from_profile(prof)
        try:
            alive = tr["account"].ping(client)
        except tr["TrApiError"] as e:
            sys.stderr.write(f"Network/API error during session ping: {e}\n")
            sys.exit(20)
        if alive:
            return prof
        # Ping failed: the ~5-min REST session (tr_session JWT) is stale. But
        # the refresh-token chain (tr_refresh, ~24h) may still be good, so try
        # the silent pytr-style refresh BEFORE asking the user for a fresh push
        # approval. This is the same trick tr-api's own session_keepalive uses;
        # calling it on-demand here keeps "Update Now" click-fresh for ~24h per
        # approval instead of dying every ~5 min. It operates on the per-user
        # Profile (loads + persists that profile's cookies), so it stays
        # multi-user safe — no shared session, no daemon.
        try:
            refresh = tr["auth"].refresh_session(prof)
        except Exception as e:  # network/WAF hiccup → fall through to push login
            sys.stderr.write(f"Silent session refresh errored: {e}\n")
            refresh = None
        if refresh is not None and getattr(refresh, "ok", False):
            # refresh_session says the cookies rotated, but confirm the session
            # is actually usable with a re-ping before trusting it: if ping had
            # failed for some other reason and the refresh endpoint still 200s,
            # a false-positive here would surface as a mid-download error
            # instead of the normal "approve the push" prompt.
            client = TrClient.from_profile(prof)  # reload with the rotated cookies on disk
            try:
                if tr["account"].ping(client):
                    sys.stderr.write("Session refreshed silently (no approval needed).\n")
                    return prof
            except tr["TrApiError"] as e:
                sys.stderr.write(f"Ping after silent refresh errored: {e}\n")
            sys.stderr.write(
                "Silent refresh reported ok but the session is still not live; "
                "falling back to push approval.\n"
            )
        elif refresh is not None:
            # ok=False: log the status code so a 401 (the refresh-token chain
            # itself expired) is distinguishable in the log from a WAF/network
            # reject. The .error text is already redacted by the library.
            sys.stderr.write(
                "Silent session refresh rejected "
                f"(status {getattr(refresh, 'status_code', '?')}); approval required.\n"
            )
    except tr["MissingSessionCookies"]:
        pass  # fall through to v2 login

    # Fresh login required. TR's 2026 web login is PUSH-APPROVAL (v2): no
    # 4-digit code — the user approves from a prompt in the TR mobile app.
    #
    # Two-phase so the UI can tell the user to approve BEFORE we start the
    # ~90s blocking wait:
    #   phase 1 (approve_login=False): just report that approval is needed
    #     and exit fast (15). The browser then shows "approve in your app".
    #   phase 2 (approve_login=True): initiate + block-poll until the user
    #     approves (single session), then drop into the fetch.
    if not approve_login:
        sys.stderr.write(
            "Trade Republic login required (push-approval). "
            "Approve the prompt in your TR mobile app.\n"
        )
        sys.exit(15)
    return _login_v2_or_die(tr, phone, pin, prof, mfa_code)


def _login_v2_or_die(tr, phone: str, pin: str, prof, mfa_code):
    auth = tr["auth"]
    TrClient = tr["TrClient"]

    # mfa_code is a leftover from the old 4-digit flow; v2 has no code. If the
    # UI still sends one, ignore it — approval happens in the app.
    if mfa_code:
        sys.stderr.write("Note: v2 push-approval ignores the 4-digit code field.\n")

    sys.stderr.write(
        "Trade Republic login required. APPROVE THE LOGIN in your Trade "
        "Republic mobile app now (push-approval, no code)...\n"
    )
    sys.stderr.flush()
    try:
        result = auth.web_login_v2(
            prof, pin, timeout=90.0, interval=2.0,
            log=lambda m: (sys.stderr.write(m + "\n"), sys.stderr.flush()),
        )
    except tr["RateLimited"] as e:
        sys.stderr.write(f"Rate-limited by Trade Republic: {e}\n")
        sys.exit(21)
    except tr["InvalidCredentials"] as e:
        sys.stderr.write(f"Bad credentials: {e}\n")
        sys.exit(11)
    except getattr(auth, "LoginApprovalTimeout", tr["LoginError"]) as e:
        # Not approved in time / process expired — retryable.
        sys.stderr.write(f"Login approval not received: {e}\n")
        sys.exit(22)
    except tr["LoginError"] as e:
        sys.stderr.write(f"Login failed: {e}\n")
        sys.exit(20)

    tr["cookies"].save_to_file(result.cookies, prof.cookies_file)
    sys.stderr.write("Login approved — session saved.\n")
    return TrClient(prof)


def _trigger_push_and_exit(tr, phone: str, pin: str, data_dir: Path) -> None:
    auth = tr["auth"]
    try:
        init = auth.initiate_login(phone, pin)
    except tr["RateLimited"] as e:
        sys.stderr.write(
            f"Rate-limited by Trade Republic. "
            f"Retry at {getattr(e, 'next_attempt_at', '?')} "
            f"(~{(getattr(e, 'wait_seconds', 0) or 0) // 60} min).\n"
        )
        sys.exit(21)
    except tr["InvalidCredentials"] as e:
        sys.stderr.write(f"Bad credentials: {e}\n")
        sys.exit(11)
    except tr["LoginError"] as e:
        sys.stderr.write(f"Could not initiate login: {e}\n")
        sys.exit(20)

    # DIAGNOSTIC (2026-07-03): capture TR's raw initiate response so we can
    # see whether TR changed the 2FA method (e.g. APP-approval vs a 4-digit
    # code). Non-destructive: writes a debug JSON alongside the data files.
    try:
        (data_dir / "last_initiate.json").write_text(
            json.dumps({
                "at": datetime.now(timezone.utc).isoformat(),
                "two_factor_method": getattr(init, "two_factor_method", None),
                "countdown_seconds": getattr(init, "countdown_seconds", None),
                "raw": getattr(init, "raw", None),
            }, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except Exception:
        pass

    _save_pending(data_dir, phone, init.process_id)
    sys.stderr.write(
        f"Push sent to your Trade Republic mobile app. "
        f"Enter the 4-digit code in the dashboard modal.\n"
        f"  processId: {init.process_id[:8]}...  expires in ~60s.\n"
    )
    sys.exit(10)


def _complete_pending_or_die(tr, phone: str, pin: str, data_dir: Path, mfa_code: str, prof):
    process_id = _load_pending(data_dir, phone)
    if not process_id:
        sys.stderr.write(
            "No pending login for this phone (or it expired). "
            "Submit the form without a code first to trigger a new push.\n"
        )
        sys.exit(10)

    auth = tr["auth"]
    try:
        result = auth.complete_login(process_id, mfa_code)
    except tr["InvalidCredentials"] as e:
        sys.stderr.write(f"Wrong code: {e}\n")
        sys.exit(11)
    except tr["RateLimited"] as e:
        sys.stderr.write(f"Rate-limited: {e}\n")
        sys.exit(21)
    except tr["LoginError"] as e:
        sys.stderr.write(f"Login failed: {e}\n")
        sys.exit(20)

    tr["cookies"].save_to_file(result.cookies, prof.cookies_file)
    _clear_pending(data_dir)
    return tr["TrClient"](prof)


# ---------------------------------------------------------------------------
# Portfolio: tr-api snapshot → dashboard portfolio.json schema
# ---------------------------------------------------------------------------
def fetch_portfolio(tr, prof, data_dir: Path) -> dict[str, Any]:
    try:
        snap = tr["portfolio"].snapshot_full(prof)
        # Also pull the by-category view so we can tag each position with
        # the TR bucket it belongs to (stocksAndETFs / cryptos / bonds /
        # privateMarkets / others). This is what TR's mobile "Wealth"
        # screen uses to break down the depot into separate tiles.
        from tr_trade import accounts as tr_accounts
        pairs = tr_accounts.account_pairs(prof)
        default_pair = pairs.default_pair()
        cat_snap: dict[str, Any] = {}
        if default_pair is not None:
            cat_snap = tr["portfolio"].compact_portfolio_by_type(
                prof, sec_acc_no=default_pair.securities_account_number
            )
    except tr["SessionExpired"]:
        sys.stderr.write("Session expired during portfolio fetch.\n")
        sys.exit(10)
    except tr["RateLimited"] as e:
        sys.stderr.write(f"Rate-limited: {e}\n")
        sys.exit(21)
    except tr["TrApiError"] as e:
        sys.stderr.write(f"Portfolio fetch failed: {e}\n")
        sys.exit(20)

    # Save raw for debugging the field-name mapping on first runs.
    try:
        (data_dir / "portfolio_raw.json").write_text(
            json.dumps(snap, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except Exception:
        pass

    # Build {isin -> TR category} from the by-type snapshot.
    isin_to_category: dict[str, str] = {}
    for cat in (cat_snap.get("categories") or []):
        cat_type = str(cat.get("categoryType") or "others")
        for pos in (cat.get("positions") or []):
            isin = str(pos.get("isin") or "")
            if isin:
                isin_to_category[isin] = cat_type

    shaped = _shape_portfolio(snap, isin_to_category)
    _append_net_worth_history(data_dir, shaped["summary"])
    return shaped


def _shape_portfolio(
    snap: dict[str, Any],
    isin_to_category: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Map tr-api's raw TR JSON into the schema the dashboard frontend expects."""
    p = (snap.get("portfolio") or {}) if isinstance(snap, dict) else {}
    cash_data = snap.get("cash") if isinstance(snap, dict) else None

    positions: list[dict[str, Any]] = []
    zero_positions: list[dict[str, Any]] = []

    for raw in (p.get("positions") or []):
        qty = _as_float(raw.get("netSize") or raw.get("virtualSize") or raw.get("quantity"))
        avg_cost = _as_float(raw.get("averageBuyIn") or raw.get("avgPrice"))

        cp = raw.get("currentPrice")
        if isinstance(cp, dict):
            current_price = _as_float(cp.get("value") or cp.get("price"))
        else:
            current_price = _as_float(cp)

        net_value = _as_float(raw.get("netValue") or raw.get("currentValue"))
        if net_value <= 0 and current_price > 0 and qty > 0:
            net_value = current_price * qty
        if current_price <= 0 and qty > 0 and net_value > 0:
            current_price = net_value / qty

        instrument_id = str(raw.get("instrumentId") or raw.get("isin") or "")
        isin = str(raw.get("isin") or instrument_id.split(".", 1)[0])
        name = (raw.get("name") or raw.get("instrumentName") or "").strip() or isin

        buy_cost = avg_cost * qty
        pl_eur = net_value - buy_cost if net_value > 0 else 0.0
        pl_pct = (pl_eur / buy_cost * 100.0) if (buy_cost and net_value > 0) else 0.0

        item = {
            "name": name[:25],
            "isin": isin,
            "category": (isin_to_category or {}).get(isin, "others"),
            "avg_cost": round(avg_cost, 4),
            "quantity": round(qty, 6),
            "buy_cost_eur": round(buy_cost, 2),
            "net_value_eur": round(net_value, 2),
            "current_price": round(current_price, 4),
            "pl_eur": round(pl_eur, 2),
            "pl_pct": round(pl_pct, 2),
        }
        if net_value > 0:
            positions.append(item)
        else:
            zero_positions.append({"name": name, "isin": isin})

    positions.sort(key=lambda x: x["net_value_eur"], reverse=True)
    winners = sorted((x for x in positions if x["pl_pct"] >= 50.0), key=lambda x: -x["pl_pct"])
    losers = sorted((x for x in positions if x["pl_pct"] <= -25.0), key=lambda x: x["pl_pct"])

    cash_eur = _extract_eur_cash(cash_data)

    depot_buycost = sum(x["buy_cost_eur"] for x in positions)
    depot_netvalue = sum(x["net_value_eur"] for x in positions)
    depot_pl_eur = round(depot_netvalue - depot_buycost, 2)
    depot_pl_pct = round((depot_pl_eur / depot_buycost * 100.0) if depot_buycost else 0.0, 2)

    # Per-bucket totals — mirrors what TR's mobile "Wealth" screen shows
    # as separate tiles (Brokerage / Bonds / Private Equity / etc.). The
    # category labels come straight from compactPortfolioByType.
    by_category: dict[str, dict[str, Any]] = {}
    for pos in positions:
        cat = pos.get("category") or "others"
        # TR's category field is unreliable: it mis-tags plain equities (e.g.
        # DuPont de Nemours) as "others" while leaving genuine oddities
        # (warrants WTS, subscription rights ANR) as stocksAndETFs. The
        # "others" cockpit pill then shows a confusing standalone line for a
        # position already listed among the stocks. Fold it into Brokerage so
        # the cockpit matches the positions list. (Upstream: tr_fetch.py.)
        if cat == "others":
            cat = "stocksAndETFs"
        bucket = by_category.setdefault(cat, {
            "count": 0,
            "buy_cost_eur": 0.0,
            "net_value_eur": 0.0,
        })
        bucket["count"] += 1
        bucket["buy_cost_eur"] += pos["buy_cost_eur"]
        bucket["net_value_eur"] += pos["net_value_eur"]
    for cat, b in by_category.items():
        b["buy_cost_eur"] = round(b["buy_cost_eur"], 2)
        b["net_value_eur"] = round(b["net_value_eur"], 2)
        b["pl_eur"] = round(b["net_value_eur"] - b["buy_cost_eur"], 2)
        b["pl_pct"] = round(
            (b["pl_eur"] / b["buy_cost_eur"] * 100.0) if b["buy_cost_eur"] else 0.0, 2
        )

    return {
        "summary": {
            "depot_buycost": round(depot_buycost, 2),
            "depot_netvalue": round(depot_netvalue, 2),
            "depot_pl_eur": depot_pl_eur,
            "depot_pl_pct": depot_pl_pct,
            "cash_eur": round(cash_eur, 2),
            "total_buycost": round(depot_buycost, 2),
            "total_netvalue": round(depot_netvalue + cash_eur, 2),
            "by_category": by_category,
        },
        "total_positions": len(positions) + len(zero_positions),
        "positions_with_value": len(positions),
        "zero_value_positions": zero_positions,
        "top_25": positions[:25],
        "winners_50plus": winners,
        "losers_25minus": losers,
        "all_positions": positions,
    }


def _as_float(x: Any) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _extract_eur_cash(cash_data: Any) -> float:
    if not cash_data:
        return 0.0
    if isinstance(cash_data, dict):
        return _as_float(cash_data.get("amount"))
    if isinstance(cash_data, list):
        for entry in cash_data:
            if not isinstance(entry, dict):
                continue
            if entry.get("currencyId") in ("EUR", "EUR_CASH", None):
                return _as_float(entry.get("amount"))
        first = cash_data[0] if cash_data else None
        if isinstance(first, dict):
            return _as_float(first.get("amount"))
    return 0.0


def _append_net_worth_history(data_dir: Path, summary: dict[str, Any]) -> None:
    history_file = data_dir / "net_worth_history.json"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    if history_file.exists():
        try:
            rows = json.loads(history_file.read_text(encoding="utf-8")) or []
        except Exception:
            rows = []
    rows = [r for r in rows if r.get("date") != today]
    rows.append({
        "date": today,
        "value": summary["total_netvalue"],
        "net_value": summary["total_netvalue"],
        "depot": summary["depot_netvalue"],
        "cash": summary["cash_eur"],
        "pl_eur": summary["depot_pl_eur"],
    })
    rows.sort(key=lambda r: r["date"])
    rows = rows[-180:]  # match TR-Dashboard's truncation (analyze_analytics.py)
    _atomic_write_text(history_file, json.dumps(rows, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Transactions: timeline → CSV in the schema analyze_analytics expects
# ---------------------------------------------------------------------------
async def _paginate_topic_on_ws(ws, topic: str, *, cutoff=None, max_pages: int = 2000):
    """Paginate a single TR timeline topic on an EXISTING WS connection.

    max_pages is a safety cap against infinite loops — natural
    termination is `cursor is None`. 200 (the old value) was too low:
    TR returns ~30 items/page, so 200 pages capped fetch at ~6000
    events (about 9 months on an active account). 2000 handles
    ~60,000 events, enough for 5+ years on any normal account.

    Mirrors Trade-Republic-Dashboard/app/tr_fetch.py::_paginate_topic_on_ws.
    Done locally (not via tr_api's per-topic fetch_all) so we can share
    one WS across both timelineTransactions and timelineActivityLog —
    which is what pytr does and what makes activityLog actually return
    items for this account.
    """
    items: list = []
    cursor = None
    for _ in range(max_pages):
        payload = {"type": topic}
        if cursor is not None:
            payload["after"] = cursor
        page = await ws.fetch_one(payload)
        page_items = page.get("items") or []
        if cutoff is not None:
            for it in page_items:
                ts_raw = it.get("timestamp") or it.get("eventTime") or ""
                if isinstance(ts_raw, str) and ts_raw.endswith("Z"):
                    ts_raw = ts_raw[:-1] + "+00:00"
                try:
                    ts = datetime.fromisoformat(ts_raw)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts < cutoff:
                        return items
                except (ValueError, TypeError):
                    pass
                items.append(it)
        else:
            items.extend(page_items)
        cursor = (page.get("cursors") or {}).get("after")
        if cursor is None:
            return items
    return items


def fetch_transactions(tr, prof, data_dir: Path, force_full: bool) -> None:
    """Fetch BOTH timelineTransactions and timelineActivityLog on a SINGLE
    WebSocket connection (the pytr pattern).

    Two separate fetch_all calls (one per topic) cause the second WS to
    see an empty timelineActivityLog for at least Carlos's account.
    Doing both on one WS recovers the trade/dividend history. See the
    matching commit in Trade-Republic-Dashboard@3d93be5.
    """
    import asyncio
    from tr_trade import cookies as _tr_cookies
    TrWebSocket = tr["protocol"].TrWebSocket if "protocol" in tr else None
    if TrWebSocket is None:
        # tr dict was assembled in _import_tr_api(); fall back to direct import
        from tr_trade.protocol import TrWebSocket  # type: ignore

    tx_csv = data_dir / "account_transactions.csv"
    last_update_file = data_dir / "last_update.date"

    if not (force_full or not tx_csv.exists() or not last_update_file.exists()):
        try:
            # Accept legacy "2026-06-10 09:21:43" AND new ISO
            # "2026-06-10T09:21:43Z" — only the YYYY-MM-DD prefix
            # matters for the cutoff date.
            raw = last_update_file.read_text(encoding="utf-8").strip()
            last_str = raw.split('T')[0].split()[0]
            cutoff = datetime.strptime(last_str, "%Y-%m-%d").replace(tzinfo=timezone.utc) - timedelta(days=3)
        except Exception:
            cutoff = None
    else:
        cutoff = None

    async def _go():
        async with TrWebSocket(_tr_cookies.load_cookies(prof)) as ws:
            tx_items = await _paginate_topic_on_ws(ws, "timelineTransactions", cutoff=cutoff)
            print(
                f"  timelineTransactions: {len(tx_items)} items"
                + (f" (since {cutoff:%Y-%m-%d})" if cutoff else ""),
                flush=True,
            )
            act_items = await _paginate_topic_on_ws(ws, "timelineActivityLog", cutoff=cutoff)
            print(
                f"  timelineActivityLog:  {len(act_items)} items"
                + (f" (since {cutoff:%Y-%m-%d})" if cutoff else ""),
                flush=True,
            )
            return tx_items, act_items

    try:
        tx_items, act_items = asyncio.run(_go())
    except tr["SessionExpired"]:
        sys.stderr.write("Session expired during transactions fetch.\n")
        sys.exit(10)
    except tr["TrApiError"] as e:
        sys.stderr.write(f"Transactions fetch failed: {e}\n")
        sys.exit(20)

    items = tx_items + act_items

    if cutoff is not None:
        _merge_into_csv(tx_csv, items)
        return

    rows = [_row_from_tr_event(e) for e in items]
    rows = [r for r in rows if r]
    rows.sort(key=lambda r: r["Date"], reverse=True)
    _write_csv(tx_csv, rows)


def _safe_call(tr, fn):
    try:
        return fn()
    except tr["SessionExpired"]:
        sys.stderr.write("Session expired during transactions fetch.\n")
        sys.exit(10)
    except tr["TrApiError"] as e:
        sys.stderr.write(f"Transactions fetch failed: {e}\n")
        sys.exit(20)


def _merge_into_csv(tx_csv: Path, new_items: list[dict[str, Any]]) -> None:
    existing_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    if tx_csv.exists():
        with tx_csv.open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f, delimiter=";"):
                k = f"{row.get('Date','')}|{row.get('Type','')}|{row.get('Value','')}|{row.get('Note','')}"
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                existing_rows.append(row)

    for ev in new_items:
        r = _row_from_tr_event(ev)
        if not r:
            continue
        k = f"{r['Date']}|{r['Type']}|{r['Value']}|{r['Note']}"
        if k in seen_keys:
            continue
        seen_keys.add(k)
        existing_rows.append(r)

    existing_rows.sort(key=lambda r: r.get("Date", ""), reverse=True)
    _write_csv(tx_csv, existing_rows)


def _classify_corporate_action(title: str, subtitle: str) -> str:
    """Decide whether SSP_CORPORATE_ACTION_CASH is a Dividend, Interest
    (bond coupon) or Bond redemption (principal return at maturity).
    Defaults to Dividend (stock dividend, the most common case).
    """
    blob = (title + " " + subtitle).lower()
    if any(kw in blob for kw in ("endfälligkeit", "endgültige fälligkeit",
                                  "fälligkeit", "maturity", "redemption",
                                  "principal return", "ausbuchung")):
        return "Bond redemption"
    if any(kw in blob for kw in ("zinszahlung", "coupon", "interest payment",
                                  "zinsgutschrift", "kuponzahlung")):
        return "Interest"
    return "Dividend"


def _extract_isin(ev: dict[str, Any]) -> str:
    """Best-effort ISIN extraction from a TR timeline event.
    ISIN format: 2-letter ISO country prefix + 9 alphanum + 1 check = 12 chars.
    """
    def _looks_like_isin(s: str) -> bool:
        return len(s) == 12 and s[:2].isalpha() and s[2:].isalnum()

    icon = ev.get("icon") or ""
    if "logos/" in icon:
        for piece in icon.split("/"):
            if _looks_like_isin(piece):
                return piece

    for key in ("instrumentId", "isin", "ISIN"):
        v = ev.get(key)
        if isinstance(v, str) and _looks_like_isin(v):
            return v

    for parent_key in ("details", "action", "instrument"):
        parent = ev.get(parent_key)
        if isinstance(parent, dict):
            for k in ("isin", "ISIN", "instrumentId", "subtitleText", "id"):
                v = parent.get(k)
                if isinstance(v, str) and _looks_like_isin(v):
                    return v

    return ""


def _row_from_tr_event(ev: dict[str, Any]) -> dict[str, Any]:
    """Map one TR timeline event to a CSV row.

    NEVER returns None — unrecognized eventTypes become Type="Unknown"
    so the raw EventType stays visible in the CSV. Mirrors
    Trade-Republic-Dashboard/app/tr_fetch.py.
    """
    ev_type = ev.get("eventType") or ""
    title = (ev.get("title") or "").strip()
    subtitle = (ev.get("subtitle") or "").strip()

    csv_type = EVENT_TYPE_MAP.get(ev_type)
    if csv_type == "Trade":
        csv_type = _classify_trade(ev) or "Unknown"
    elif csv_type == "Dividend":
        csv_type = _classify_corporate_action(title, subtitle)
    elif csv_type is None:
        csv_type = "Unknown"

    timestamp = ev.get("timestamp") or ev.get("eventTime") or ""
    amount = ev.get("amount") or {}
    value = amount.get("value") if isinstance(amount, dict) else amount

    # Bond events have title="Feb 2025" (generic month) and the real
    # descriptor in subtitle. Surface the more informative one.
    if subtitle and (not title or title.endswith(" 2025") or
                     title.endswith(" 2026") or title.endswith(" 2024") or
                     title.endswith(" 2027") or title.endswith(" 2028")):
        note = subtitle + (" — " + title if title else "")
    else:
        note = title or subtitle

    isin = _extract_isin(ev)

    ev_subtype = (
        ev.get("eventSubType")
        or ev.get("subEventType")
        or (ev.get("details") or {}).get("subType")
        or subtitle  # last resort — preserves bond-docs descriptor
        or ""
    )

    return {
        "Date":   timestamp,
        "Type":   csv_type,
        "Value":  "" if value is None else str(value),
        "Note":   note,
        "ISIN":   isin,
        "Shares": "",
        "Fees":   "",
        "Taxes":  "",
        "ISIN2":  "",
        "Shares2": "",
        "EventType":    ev_type,
        "EventSubType": ev_subtype,
    }


def _classify_trade(ev: dict[str, Any]) -> str | None:
    amount = ev.get("amount") or {}
    val = amount.get("value") if isinstance(amount, dict) else amount
    if isinstance(val, (int, float)):
        return "Buy" if val < 0 else "Sell"
    title = (ev.get("title") or "").lower()
    if "buy" in title or "kauf" in title:
        return "Buy"
    if "sell" in title or "verk" in title:
        return "Sell"
    return None


# ---------------------------------------------------------------------------
# Durable writes
# ---------------------------------------------------------------------------
def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Write `text` to `path` so a reader never sees a half-written file.

    Writes a PER-PROCESS temp file in the SAME directory, then os.replace()s it
    over the target — rename within one directory is atomic, on the NFS data
    dir too. This matters because TrService::runProcess SIGKILLs the child on
    timeout (proc_terminate 9): a kill mid-write leaves the previous good file
    intact and only the throwaway temp is lost.

    The temp name carries the pid, so two concurrent writers (two "Update Now"
    at once — TR has no per-user lock yet) never share one temp path and race
    into FileNotFoundError in os.replace. On any failure the temp is unlinked
    so a disk-full write leaves no litter; a SIGKILL still orphans it, which
    _sweep_stale_tmp() clears on the next run. The leading dot keeps the temp
    out of *.json / *.csv globs while it exists.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        if mode is not None:
            try:
                tmp.chmod(mode)
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    # Serialize to text, then go through the same atomic writer — one place
    # owns the temp-file + rename + cleanup logic.
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, delimiter=";")
    w.writeheader()
    for r in rows:
        for c in CSV_COLUMNS:
            r.setdefault(c, "")
        w.writerow(r)
    _atomic_write_text(path, buf.getvalue())


def _sweep_stale_tmp(data_dir: Path, max_age_s: int = 3600) -> None:
    """Remove orphaned atomic-write temps (.<name>.<pid>.tmp) left by a
    SIGKILL'd earlier run. Only files older than max_age_s go, so a temp from
    a concurrent LIVE writer is never touched. Sweeps the data dir AND the
    benchmark_cache/ subdir, since fetch_benchmark_monthly writes its cache
    atomically there too."""
    now = time.time()
    for d in (data_dir, data_dir / "benchmark_cache"):
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if not (p.name.startswith(".") and p.name.endswith(".tmp")):
                continue
            try:
                if now - p.stat().st_mtime > max_age_s:
                    p.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Analytics (computed inline — no separate script call)
# ---------------------------------------------------------------------------
def fetch_savings(prof, data_dir: Path) -> None:
    """Fetch the account's savings plans and write savings_plans.json.

    Read-only (one WebSocket). Non-fatal: a failure here must not abort the
    whole update — savings is a bonus dataset. Resolves ISIN → instrument
    name from portfolio.json when possible (the savings feed only gives ISIN),
    and adds a small summary (count, per-interval, monthly-normalised total).
    """
    try:
        from tr_trade import savings_plans as sp
    except Exception as e:  # pragma: no cover
        sys.stderr.write(f"savings: tr_trade.savings_plans unavailable: {e}\n")
        return
    try:
        plans = sp.list_plans(prof)
    except Exception as e:
        sys.stderr.write(f"savings fetch failed (non-fatal): {type(e).__name__}: {e}\n")
        return

    # ISIN → name from the freshly-written portfolio (best-effort).
    names: dict[str, str] = {}
    pf = data_dir / "portfolio.json"
    if pf.is_file():
        try:
            d = json.loads(pf.read_text(encoding="utf-8"))
            for p in d.get("all_positions", []):
                if p.get("isin") and p.get("name"):
                    names[p["isin"]] = p["name"]
        except Exception:
            pass

    # Monthly-normalisation multipliers per TR interval.
    per_month = {
        "weekly": 52 / 12, "biweekly": 26 / 12, "twoPerMonth": 2.0,
        "monthly": 1.0, "quarterly": 1 / 3,
    }
    by_interval: dict[str, int] = {}
    monthly_total = 0.0
    per_exec_total = 0.0
    rows = []
    for p in plans:
        interval = p.get("interval") or "?"
        amount = _as_float(p.get("amount"))
        paused = bool(p.get("paused"))
        by_interval[interval] = by_interval.get(interval, 0) + 1
        if not paused:
            monthly_total += amount * per_month.get(interval, 1.0)
            per_exec_total += amount
        isin = p.get("instrumentId") or ""
        rows.append({
            "isin": isin,
            "name": names.get(isin, ""),
            "amount": round(amount, 2),
            "interval": interval,
            "next_execution": p.get("nextExecutionDate"),
            "previous_execution": p.get("previousExecutionDate"),
            "paused": paused,
            "instrument_type": p.get("instrumentType") or "",
            "currency": p.get("currency") or "EUR",
        })
    rows.sort(key=lambda r: (r["next_execution"] or "9999", r["isin"]))

    out = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": {
            "count": len(rows),
            "paused": sum(1 for r in rows if r["paused"]),
            "by_interval": by_interval,
            "per_execution_eur": round(per_exec_total, 2),
            "monthly_commitment_eur": round(monthly_total, 2),
        },
        "plans": rows,
    }
    _atomic_write_text(
        data_dir / "savings_plans.json",
        json.dumps(out, indent=2, ensure_ascii=False),
    )
    print(f"  savings plans: {len(rows)}  (~€{monthly_total:,.0f}/mo)")


def compute_analytics(data_dir: Path) -> None:
    csv_path = data_dir / "account_transactions.csv"
    portfolio_json = data_dir / "portfolio.json"
    history_file = data_dir / "net_worth_history.json"

    # Mirrors Trade-Republic-Dashboard@b831205 — see that commit for the
    # full rationale on the Withdrawal vs Removal split.
    analytics: dict[str, Any] = {
        "cash_flow": {
            "deposits":    {"count": 0, "total": 0.0},
            "tax_refunds": {"count": 0, "total": 0.0},
            "removals":    {"count": 0, "total": 0.0},   # CARD spending only
            "withdrawals": {"count": 0, "total": 0.0},   # to user's own bank
            "buys":        {"count": 0, "total": 0.0},
            "sells":       {"count": 0, "total": 0.0},
            # Annualized money-weighted return (XIRR), %. Computed from
            # Deposit/Withdrawal flows + terminal value.
            "xirr": None,
            "net_capital_in":  0.0,  # = deposits + tax_refunds − withdrawals
            "net_traded":      0.0,
            "current_value":   0.0,
            "lifetime_pl":     0.0,  # = current_value + removals − net_capital_in − investment_income
            "lifetime_pl_pct": 0.0,
            "monthly": [],
        },
        "dividends": {
            "monthly": {}, "total_received": 0, "count": 0,
            "reinvested_total": 0, "reinvested_count": 0,
            "recent": [], "all_payments": [], "by_issuer": {},
            "forward_12mo": None,
            "forward_12mo_basis_days": 0,
            "forward_12mo_payments_used": 0,
            "yield_on_cost": None,
        },
        "allocation": {"categories": {"Stocks": 0, "ETFs": 0, "Crypto": 0, "Cash": 0}, "total": 0},
        "history": [],
        "contributors": {"top": [], "bottom": []},
        "benchmark": None,
    }

    monthly_flow: dict[str, dict[str, float]] = defaultdict(
        lambda: {"deposits": 0.0, "removals": 0.0, "withdrawals": 0.0, "tax_refunds": 0.0,
                 "buys": 0.0, "sells": 0.0}
    )

    if csv_path.exists():
        with csv_path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter=";"):
                t_type = (row.get("Type") or "").strip()
                date_str = (row.get("Date") or "")[:10]
                month = date_str[:7] if date_str else None
                try:
                    val = float(row.get("Value") or "0")
                except (TypeError, ValueError):
                    continue
                abs_val = abs(val)
                cf = analytics["cash_flow"]

                if t_type == "Deposit":
                    cf["deposits"]["count"] += 1
                    cf["deposits"]["total"] += abs_val
                    if month: monthly_flow[month]["deposits"] += abs_val
                elif t_type == "Removal":
                    cf["removals"]["count"] += 1
                    cf["removals"]["total"] += abs_val
                    if month: monthly_flow[month]["removals"] += abs_val
                elif t_type == "Withdrawal":
                    cf["withdrawals"]["count"] += 1
                    cf["withdrawals"]["total"] += abs_val
                    if month: monthly_flow[month]["withdrawals"] += abs_val
                elif t_type == "Tax Refund":
                    cf["tax_refunds"]["count"] += 1
                    cf["tax_refunds"]["total"] += abs_val
                    if month: monthly_flow[month]["tax_refunds"] += abs_val
                elif t_type == "Buy":
                    cf["buys"]["count"] += 1
                    cf["buys"]["total"] += abs_val
                    if month: monthly_flow[month]["buys"] += abs_val
                elif t_type == "Sell":
                    cf["sells"]["count"] += 1
                    cf["sells"]["total"] += abs_val
                    if month: monthly_flow[month]["sells"] += abs_val

                # Reinvested dividends count as dividend income (the money did
                # arrive, it just bought shares instead of sitting as cash).
                # They keep their "Reinvestment" type in all_payments so the UI
                # can show how much of the total was reinvested vs paid cash.
                if t_type in ("Dividend", "Interest", "Reinvestment"):
                    div = analytics["dividends"]
                    div["monthly"][month] = div["monthly"].get(month, 0) + abs_val
                    div["total_received"] += abs_val
                    div["count"] += 1
                    if t_type == "Reinvestment":
                        div["reinvested_total"] += abs_val
                        div["reinvested_count"] += 1
                    name = row.get("Note", "Unknown") or "Unknown"
                    isin = row.get("ISIN", "") or ""
                    div["all_payments"].append({
                        "date": date_str, "name": name, "isin": isin,
                        "amount": abs_val, "type": t_type,
                    })
                    key = name
                    bi = div["by_issuer"].setdefault(key, {
                        "name": name, "isin": isin,
                        "count": 0, "total": 0.0,
                        "first_date": date_str, "last_date": date_str,
                    })
                    bi["count"] += 1
                    bi["total"] += abs_val
                    if date_str < bi["first_date"]: bi["first_date"] = date_str
                    if date_str > bi["last_date"]:  bi["last_date"] = date_str
                    if not bi["isin"] and isin: bi["isin"] = isin

        div = analytics["dividends"]
        div["all_payments"].sort(key=lambda x: x["date"], reverse=True)
        div["recent"] = div["all_payments"][:10]
        for bi in div["by_issuer"].values():
            bi["total"] = round(bi["total"], 2)

    cf = analytics["cash_flow"]
    # New formula: net_capital_in subtracts ONLY Withdrawals (transfers
    # back to user's bank), NOT Removals (card spending). Card spending
    # is consumption funded from TR cash; it doesn't reduce the
    # "committed to TR" capital concept.
    cf["net_capital_in"] = (
        cf["deposits"]["total"]
        + cf["tax_refunds"]["total"]
        - cf["withdrawals"]["total"]
    )
    cf["net_traded"] = cf["buys"]["total"] - cf["sells"]["total"]
    for m in sorted(monthly_flow.keys()):
        d = monthly_flow[m]
        net_flow     = d["deposits"] + d["tax_refunds"] - d["removals"] - d["withdrawals"]
        net_invested = d["buys"] - d["sells"]
        cf["monthly"].append({
            "month": m,
            "deposits":      round(d["deposits"], 2),
            "removals":      round(d["removals"], 2),
            "withdrawals":   round(d["withdrawals"], 2),
            "tax_refunds":   round(d["tax_refunds"], 2),
            "buys":          round(d["buys"], 2),
            "sells":         round(d["sells"], 2),
            "net_flow":      round(net_flow, 2),
            "net_invested":  round(net_invested, 2),
        })

    if portfolio_json.exists():
        p_data = json.loads(portfolio_json.read_text(encoding="utf-8"))
        summary = p_data.get("summary", {})
        cash_eur = summary.get("cash_eur", 0)
        total_netvalue = summary.get("total_netvalue", 0)

        analytics["allocation"]["categories"]["Cash"] = cash_eur
        for pos in p_data.get("all_positions", []):
            val = pos.get("net_value_eur", 0)
            name = (pos.get("name") or "").lower()
            if "etf" in name or "msci" in name or "nasdaq" in name:
                analytics["allocation"]["categories"]["ETFs"] += val
            elif any(c in name for c in ("bitcoin", "ethereum", "crypto", "solana", "xrp")):
                analytics["allocation"]["categories"]["Crypto"] += val
            else:
                analytics["allocation"]["categories"]["Stocks"] += val
        analytics["allocation"]["total"] = sum(analytics["allocation"]["categories"].values())

        # Top / bottom 5 contributors by P/L €
        valued = [pos for pos in p_data.get("all_positions", [])
                  if (pos.get("net_value_eur") or 0) > 0]
        valued.sort(key=lambda p: (p.get("pl_eur") or 0), reverse=True)
        def _contrib(pos):
            return {
                "name":          pos.get("name", "—"),
                "isin":          pos.get("isin", ""),
                "category":      pos.get("category", ""),
                "net_value_eur": round(float(pos.get("net_value_eur") or 0), 2),
                "pl_eur":        round(float(pos.get("pl_eur") or 0), 2),
                "pl_pct":        round(float(pos.get("pl_pct") or 0), 2),
            }
        analytics["contributors"]["top"]    = [_contrib(p) for p in valued[:5]]
        analytics["contributors"]["bottom"] = [_contrib(p) for p in valued[-5:][::-1]]

        # Lifetime P/L = price appreciation on the capital committed to TR,
        # excluding lifestyle spending and dividend/interest income.
        #
        #   lifetime_pl = current_value + card_spending
        #                 − net_capital_in − investment_income
        #
        # See Trade-Republic-Dashboard@b831205 for the full derivation.
        # None when net_capital_in <= 0 (incomplete CSV).
        cf["current_value"] = total_netvalue
        investment_income = analytics["dividends"]["total_received"] or 0.0
        if cf["net_capital_in"] > 0:
            cf["lifetime_pl"] = (
                total_netvalue
                + cf["removals"]["total"]
                - cf["net_capital_in"]
                - investment_income
            )
            cf["lifetime_pl_pct"] = cf["lifetime_pl"] / cf["net_capital_in"] * 100
        else:
            cf["lifetime_pl"] = None
            cf["lifetime_pl_pct"] = None
            cf["lifetime_pl_note"] = (
                "Net capital in TR is non-positive — your transaction "
                "history is likely incomplete (TR splits trades and "
                "dividends across timelineTransactions and "
                "timelineActivityLog; if the latter returned empty, "
                "deposits and trade history can be missing). "
                "Lifetime P/L can't be computed reliably."
            )

    # Net worth history — reconstruct from CSV cash flows.
    # Same approach as Trade-Republic-Dashboard@a3d2cb5: cost-basis
    # trajectory (deposits + tax_refunds + dividends + interest − removals)
    # over time. Buys/sells skipped (they shift wealth between cash and
    # positions but don't change total). Today's market value lives in
    # its own KPI card; the chart focuses on capital injection history.
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily_wealth: dict[str, float] = {}
    running = 0.0
    if csv_path.exists():
        with csv_path.open(encoding="utf-8") as f:
            reader = csv.DictReader(f, delimiter=";")
            rows = sorted(reader, key=lambda r: (r.get("Date") or ""))
            for row in rows:
                t_type = (row.get("Type") or "").strip()
                date = (row.get("Date") or "")[:10]
                if not date:
                    continue
                try:
                    val = float(row.get("Value") or "0")
                except (TypeError, ValueError):
                    continue
                # 2026-06-01: switched from external-cash-flow trajectory
                # (deposits − card spending) to net-invested trajectory
                # (buys − sells). Matches what the Analytics line + benchmark
                # replay actually compare. See analyze_analytics.py for the
                # full rationale.
                if t_type == "Buy":
                    running += abs(val)
                elif t_type == "Sell":
                    running -= abs(val)
                daily_wealth[date] = round(running, 2)

    history = [{"date": d, "value": daily_wealth[d]} for d in sorted(daily_wealth.keys())]
    if history and history[-1]["date"] != today:
        history.append({"date": today, "value": history[-1]["value"]})
    elif not history:
        history.append({"date": today, "value": 0.0})
    history = history[-365:]  # keep up to ~1 year
    _atomic_write_text(history_file, json.dumps(history, indent=2, ensure_ascii=False))
    analytics["history"] = history

    # ========================================================================
    # XIRR + forward dividends + yield on cost + benchmark replay
    # Added 2026-06-01 — see Trade-Republic-Dashboard@... for full rationale.
    # ========================================================================
    today_d = datetime.now().date()

    # XIRR: deliberately conservative (Deposit/Withdrawal + terminal only).
    # TR hybrid usage (card spending + investment) makes a fuller XIRR
    # mathematically unstable — see the analyze_analytics.py comment block.
    xirr_flows = []
    if csv_path.exists():
        with csv_path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter=";"):
                t_type = (row.get("Type") or "").strip()
                date_str = (row.get("Date") or "")[:10]
                if not date_str:
                    continue
                try:
                    val = float(row.get("Value") or "0")
                    d   = datetime.fromisoformat(date_str).date()
                except (TypeError, ValueError):
                    continue
                amt = abs(val)
                if t_type == "Deposit":
                    xirr_flows.append((d, -amt))
                elif t_type == "Withdrawal":
                    xirr_flows.append((d, +amt))
    if cf["current_value"] > 0:
        xirr_flows.append((today_d, +cf["current_value"]))
    cf["xirr"] = xirr(xirr_flows)

    # Forward 12-month dividend income + yield on cost.
    fwd, basis_days, npayments = forward_dividend_income(
        analytics["dividends"]["all_payments"], today_d
    )
    analytics["dividends"]["forward_12mo"] = fwd
    analytics["dividends"]["forward_12mo_basis_days"] = basis_days
    analytics["dividends"]["forward_12mo_payments_used"] = npayments
    if fwd is not None and cf["buys"]["total"] > 0:
        analytics["dividends"]["yield_on_cost"] = round(
            fwd / cf["buys"]["total"] * 100, 2
        )

    # Benchmark replays (MSCI World, S&P 500, Nasdaq 100, all EUR UCITS).
    benchmarks_out = []
    if cf["monthly"]:
        first_month = cf["monthly"][0]["month"]
        try:
            start_d = datetime.fromisoformat(first_month + "-01").date()
        except ValueError:
            start_d = today_d - timedelta(days=365)
        cache_dir = data_dir / "benchmark_cache"
        cache_dir.mkdir(exist_ok=True)
        BENCHMARKS = [
            ("IWDA.AS", "MSCI World",  "#fbbf24"),
            ("VUSA.AS", "S&P 500",     "#34d399"),
            ("CNDX.AS", "Nasdaq 100",  "#c084fc"),  # iShares Nasdaq 100 UCITS
        ]
        # Replay the SAME daily cost-basis series the user's line plots
        # (cumulative buys − sells), so the comparison is apples-to-apples
        # AND smooth day-by-day instead of monthly stair-steps.
        daily_cb = analytics.get("history", [])
        for sym, label, color in BENCHMARKS:
            cache_path = cache_dir / (sym.replace(".", "_") + ".json")
            bench_history = fetch_benchmark_monthly(sym, start_d, today_d, cache_path=cache_path)
            replayed = replay_against_benchmark(daily_cb, bench_history) if bench_history else []
            if replayed:
                benchmarks_out.append({
                    "symbol":  sym,
                    "label":   label,
                    "color":   color,
                    "history": replayed,
                })
    analytics["benchmarks"] = benchmarks_out
    analytics["benchmark"] = benchmarks_out[0] if benchmarks_out else None

    _atomic_write_text(
        data_dir / "analytics.json",
        json.dumps(analytics, indent=2, ensure_ascii=False),
    )
    if cf.get("lifetime_pl") is None:
        print(f"  analytics: deposits=€{cf['deposits']['total']:,.2f}  "
              f"removals=€{cf['removals']['total']:,.2f}  "
              f"current=€{cf['current_value']:,.2f}  "
              f"lifetime P/L=— (incomplete data)")
    else:
        print(f"  analytics: deposits=€{cf['deposits']['total']:,.2f}  "
              f"removals=€{cf['removals']['total']:,.2f}  "
              f"current=€{cf['current_value']:,.2f}  "
              f"lifetime P/L=€{cf['lifetime_pl']:+,.2f}")


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch Trade Republic data into a per-user dir via tr-api."
    )
    parser.add_argument("--profile-dir", required=True,
                        help="Where tr-api should store its profile (cookies etc.).")
    parser.add_argument("--data-dir", required=True,
                        help="Where to write *.json / *.csv output files.")
    parser.add_argument("--mfa-code", help="4-digit code from TR app push (optional).")
    parser.add_argument("--full", action="store_true",
                        help="Force full transactions download (skip incremental).")
    parser.add_argument("--approve-login", action="store_true",
                        help="Do the v2 push-approval login (block until the user "
                             "approves in the TR app). Without it, a stale session "
                             "exits 15 so the UI can prompt first.")
    args = parser.parse_args()

    profile_dir = Path(args.profile_dir).expanduser().resolve()
    data_dir = Path(args.data_dir).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
        os.chmod(data_dir, 0o700)
    except OSError:
        pass

    # Clear atomic-write temps orphaned by a SIGKILL'd earlier run (older than
    # an hour, so a concurrent live writer's temp is left alone).
    _sweep_stale_tmp(data_dir)

    # Redirect tr-api's storage (~/.tr-api/profiles/<phone>/...) into our
    # per-user profile dir by re-pointing HOME. tr-api uses Path.home() to
    # build its profile paths, so this is the simplest cross-version hook.
    os.environ["HOME"] = str(profile_dir)

    phone = (os.environ.get("TR_PHONE") or "").strip()
    pin = (os.environ.get("TR_PIN") or "").strip()
    if not phone.startswith("+") or not pin:
        sys.stderr.write("ERROR: TR_PHONE / TR_PIN missing or malformed in environment.\n")
        sys.exit(12)

    if args.mfa_code is not None:
        code = args.mfa_code.strip()
        if not (code.isdigit() and len(code) == 4):
            sys.stderr.write("ERROR: --mfa-code must be exactly 4 digits.\n")
            sys.exit(11)

    tr = _import_tr_api()
    prof = get_authenticated_client(tr, phone, pin, data_dir, args.mfa_code,
                                      approve_login=args.approve_login)

    print("Fetching portfolio snapshot...", flush=True)
    shaped = fetch_portfolio(tr, prof, data_dir)
    _atomic_write_text(
        data_dir / "portfolio.json",
        json.dumps(shaped, indent=2, ensure_ascii=False),
    )
    print(f"  positions: {shaped['total_positions']}  "
          f"net value: €{shaped['summary']['total_netvalue']:,.2f}")

    print("Fetching transactions...", flush=True)
    fetch_transactions(tr, prof, data_dir, args.full)

    print("Fetching savings plans...", flush=True)
    fetch_savings(prof, data_dir)

    print("Computing analytics...", flush=True)
    compute_analytics(data_dir)

    # ISO 8601 with explicit Z (UTC). Browser JS parses the `Z` and
    # converts to user-local via toLocaleTimeString() — fixes the
    # "Updated 07:21 AM" chip on a UTC server (Carlos report 2026-06-10).
    _atomic_write_text(
        data_dir / "last_update.date",
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ\n"),
    )
    print("OK Fetch complete.")
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(30)
