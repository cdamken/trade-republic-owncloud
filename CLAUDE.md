# CLAUDE.md — Trade-Republic-owncloud

> **Runtime and session changed on 27.12.2026 (v0.1.80, PR 32). The sections below that
> describe `tr-api`, `/opt/tr-venv`, `deploy.sh --lib` and an own cookie jar are OUT OF DATE.**
> - Library: `tr-trade-api`. This app does NOT install it. It runs on the runtime shared by the
>   Trade Republic apps, `/var/www/owncloud/apps/tr_common/python` (`.venv`, `.pw-browsers`),
>   written only by the tr_trade deploy (`deploy.sh --lib` in trade-republic-trade-owncloud).
> - Session: ONE Trade Republic login per user, shared with the tr_trade app:
>   `<datadir>/<uid>/tr_trade/profile/.tr-trade-api` (used when it holds a profile for this
>   app's phone; otherwise this app's own `profile/.tr-trade-api`). The app's data files stay
>   in `<datadir>/<uid>/trade_republic/`.
> - Deploy: `./scripts/deploy.sh --bump patch`. It first runs `python/check_runtime.py` against
>   the shared runtime on the server and stops if the library lacks anything the wrapper uses.
> - Do not set `trade_republic.python_bin` / `trade_republic.playwright_browsers_path` again
>   (removed on 27.12.2026; they pinned the app to its old venv). Way back: set them to
>   `apps/trade_republic/python/.venv/bin/python` and `apps/trade_republic/python/.playwright`
>   and redeploy v0.1.79.
> - Tests: `python3 -m unittest discover -s tests` and `php tests/shared_session_test.php`.

> Context for AI assistants. Humans: see [README.md](README.md) and
> the docs/ folder.

## What this is

ownCloud 10 app for multi-user Trade Republic portfolios. Each
ownCloud user gets their own per-user data directory and per-user TR
cookie jar. Built on [`tr-api`](https://github.com/cdamken/tr-api).

## Position in the trio

```
   tr-api (library)  ──►  Trade-Republic-owncloud   (this repo — canonical app)
```

**This repo is now CANONICAL.** Features, bug fixes and UI changes
originate HERE. The old local single-user `trade-republic-dashboard`
was ARCHIVED on 15.11.2026 (ownCloud-only consolidation, see
Portfolio-Master/DECISIONS.md); it is no longer upstream and must not
be ported from. Do not revive the "copy verbatim from the dashboard"
workflow.

The shared design spec (DB schema, OC conventions, the dashboard→
ownCloud patch catalog kept for historical reference) lives in
[Portfolio-Master/OWNCLOUD-PATCHES.md](https://github.com/cdamken/Portfolio-Master/blob/main/OWNCLOUD-PATCHES.md),
shared with `gbm-owncloud`.

## The cardinal rule: ownCloud CSP + per-user isolation

The multi-user ownCloud context forces a fixed set of adaptations.
Keep these invariants on every change:

- **Fetch URLs**: read from `data-route-*` attrs on `#tr-app`
  (template injects them via PageController). Replaces hardcoded
  `/update`, `/DATA/portfolio.json`, etc.
- **CSRF**: `requesttoken: OC.requestToken` header on every POST.
- **Inline `on*=` handlers**: stripped from HTML, re-wired via
  `addEventListener` in the external JS (ownCloud CSP forbids inline
  scripts).
- **Credentials path**: `~/.pytr/credentials` → ownCloud DB
  (`oc_preferences`, PIN encrypted with `ICrypto`).
- **Data dir**: `PROJECT_DIR/DATA/` → `{datadir}/<uid>/trade_republic/`.

## Deployment topology

The app talks to ownCloud, but it ALSO depends on a Python venv that lives
outside the app dir. Both have to stay in lockstep — the deploy script does
both. Three moving parts:

```
                  ┌─────────────────────────────────────────────────┐
                  │  1. THE APP — PHP/JS/CSS/templates              │
                  │                                                 │
~/damkencloud/Claude/Trade-Republic-owncloud/    ← source repo (this; with .git)
                  │                                                 │
                  │  rsync -a --exclude='.git/'                     │
                  ▼                                                 │
~/damkencloud/oc_Apps/trade_republic/            ← local "deploy copy"
                  │                                                 │
                  │  rsync over SSH (sudo on the server side)       │
                  ▼                                                 │
cloud.damken.com:/var/www/owncloud/apps/trade_republic/   ← live   │
                  └─────────────────────────────────────────────────┘

                  ┌─────────────────────────────────────────────────┐
                  │  2. THE LIB — Python tr-api package             │
                  │                                                 │
~/damkencloud/Claude/tr-api/                     ← separate repo    │
                  │                                                 │
                  │  rsync over SSH                                 │
                  ▼                                                 │
cloud.damken.com:/opt/tr-api-src/                ← staging dir      │
                  │                                                 │
                  │  pip install --upgrade --force-reinstall        │
                  ▼                                                 │
/opt/tr-venv/lib/python3.11/site-packages/tr_api/   ← actually used│
                  └─────────────────────────────────────────────────┘

                  ┌─────────────────────────────────────────────────┐
                  │  3. THE CACHE — ownCloud's ?v=<hash> on assets  │
                  │                                                 │
appinfo/info.xml <version>           ─derives→  /apps/.../dashboard.js?v=H
                  │
                  │  occ app:enable trade_republic  (regenerates H)
                  ▼
Browsers see new URL, drop cached JS, fetch the new one
                  └─────────────────────────────────────────────────┘
```

**Use `scripts/deploy.sh` for all three.** This script is the *only*
deploy path. Carlos won't run it himself — when he asks "deploy this",
you (the assistant) run the script with the right flags. Never substitute
manual rsync, even "just for one file". Skipping any pillar causes silent
breakage:

| You forget                | What breaks                                                                 |
|---------------------------|------------------------------------------------------------------------------|
| The app                   | Server runs old PHP, new feature flag never reaches users                    |
| The lib                   | `fetch_wrapper.py` crashes with `ImportError` on any new tr-api module       |
| The cache (version bump)  | Browser keeps cached JS forever, your JS fix doesn't reach users             |
| `chown www-data`          | Apache 500, PHP can't read the file                                          |

### Recipe table — pick by what you actually changed

| You edited                                                | Command                                  |
|-----------------------------------------------------------|------------------------------------------|
| `js/*` or `css/*` (anything browser-cached)               | `./scripts/deploy.sh --bump patch`       |
| `templates/*.php`                                         | `./scripts/deploy.sh --bump patch`       |
| `lib/**/*.php` (PHP class, no JS)                         | `./scripts/deploy.sh --no-lib`           |
| `python/fetch_wrapper.py` only                            | `./scripts/deploy.sh --no-lib`           |
| `appinfo/routes.php` (new route)                          | `./scripts/deploy.sh --bump patch`       |
| Anything in `~/damkencloud/Claude/tr-api/`                | `./scripts/deploy.sh --lib --no-app`     |
| Mix of TR-owncloud + tr-api                               | `./scripts/deploy.sh --bump patch`       |
| Don't know / mixed change                                 | `./scripts/deploy.sh --bump patch`       |

The default (just `./scripts/deploy.sh`, no flags) is **app + lib, no
bump**. Use that when you're 100% sure no JS/CSS/templates changed
since the last deploy with a bump. When in doubt, `--bump patch` is
always safe — worst case the version goes up by one for no behavioural
reason.

### When to use which bump level

- `--bump patch` (0.1.x → 0.1.x+1): hot-fix, any browser-cached change
- `--bump minor` (0.1.x → 0.2.0): new feature shipped to users
- `--bump major` (0.x.y → 1.0.0): breaking change (route renamed, etc.)

Script ends with a smoke-test that imports every tr-api module
`fetch_wrapper.py` depends on. If any are missing it exits non-zero
(so your shell prompt / CI can flag it).

**Why two repos and a venv?** The local Dashboard repo has tr-api as
`pip install -e ../tr-api` (editable), so it always sees the latest changes
to tr-api with no reinstall. The server can't do that — `/opt/tr-venv/` is
a STATIC install. Skip step 2 and you ship an app that imports a module
that doesn't exist on the server. We hit exactly this on 2026-05-29 with
`from tr_api import accounts`; `accounts.py` had been added upstream but
the server's venv was a snapshot from before. `deploy.sh` exists to make
that class of bug impossible.

## Architecture

ownCloud app boilerplate (info.xml + Application class + routes), with
a small Service that shells out to a Python wrapper (per-user, profile
dir HOME-redirected so `tr-api` cookies land inside the per-user dir).

```
appinfo/{info.xml, app.php, routes.php}
lib/
├── Application.php
├── Controller/
│   ├── ApiController.php       /api/config, /api/update, /api/reset, /data/{type}
│   └── PageController.php      / (portfolio), /analytics
└── Service/
    └── TrService.php           per-user paths, subprocess to fetch_wrapper.py
python/
└── fetch_wrapper.py            tr-api consumer; per-user --profile-dir + --data-dir
templates/
├── main.php                    portfolio page (verbatim from Dashboard's index.html)
└── analytics.php               analytics page (verbatim from Dashboard's analytics.html)
js/
├── dashboard.js                rewired event handlers + route URLs (verbatim logic)
├── analytics.js                same — plus the polished chart helpers
└── vendor/chart.umd.min.js     Chart.js 4.x vendored (CSP forbids CDN)
css/
└── dashboard.css               every selector scoped under #tr-app (ownCloud core.css wars)
img/app.svg                     navigation entry icon
```

## Workflow rules (read before changing code)

1. **Fetch logic lives here.** Bug fixes in `python/fetch_wrapper.py`
   or `EVENT_TYPE_MAP` changes land in this repo directly. Protocol-
   level fixes (auth, timeline parsing) belong in `tr-api`. There is
   no dashboard to sync from anymore (archived 15.11.2026).
2. **s6 permissions strip Playwright's +x (run the permits script).**
   On s6 the Chromium/Node binaries that Playwright needs live INSIDE
   the app at `python/.playwright/` + `python/.venv/.../playwright/driver/node`.
   The canonical permits script `/root/oc_bin/oc_permits-script` does a
   blanket `chmod 0640` that removes their execute bit, so TR dies with
   `PermissionError ... playwright/driver/node`. The script now has an
   exception block (added 16.11.2026) that re-grants `0750` to those
   binaries, version- and app-independent. After any deploy that touches
   the venv / re-downloads Chromium, run `sudo /root/oc_bin/oc_permits-script`
   to restore +x. (Separate issue from the Apache W^X / MemoryDenyWriteExecute
   hazard on the keepalive unit.)
3. **CSP is strict.** No inline `<script>` blocks. No `on*=`
   attributes. Inline `style="..."` is OK because `PageController`
   calls `$csp->allowInlineStyle(true)`.
4. **`Util::addScript` auto-appends `.js`.** Pass `'vendor/chart.umd.min'`
   NOT `'vendor/chart.umd.min.js'`. Pre-2026-05-26 we had a bug here.
5. **CSS scoping**: every selector must be prefixed `#tr-app` (or
   `#tr-app.analytics-page` for analytics-specific overrides).
   Bare `table { ... }` rules lose to ownCloud's core.css on
   specificity and the tables look crushed.
6. **Per-user data isolation** is the security boundary. Never accept
   a userId from request input — `TrService::userId()` resolves it
   from `IUserSession`. Don't add path-traversal-friendly helpers.
7. **Always deploy via `./scripts/deploy.sh`, never raw rsync.** Carlos
   does not run deploys by hand — every deploy is initiated by an
   assistant. The script is the only sanctioned path because it
   covers all three pillars (see "Deployment topology" below). Raw
   rsync silently breaks one of them every time. If you find yourself
   typing `rsync ... cloud.damken.com`, stop and use the script
   instead. The only legitimate reason to bypass it is debugging the
   deploy script itself, and even then only with explicit user
   approval. See the recipe table below for which flags to pass for
   each kind of change.

## Key files for quick reference

| File | What it does |
|---|---|
| `lib/Service/TrService.php::runFetch` | Spawns the Python subprocess with per-user `--profile-dir` and `--data-dir`, env-injects `TR_PHONE` / `TR_PIN` (decrypted via `ICrypto`). Also sets `PLAYWRIGHT_BROWSERS_PATH` to the shared cache. |
| `lib/Controller/ApiController.php` | `/api/update` flow + the 2-step MFA (initiate push, then complete with code). Maps Python wrapper exit codes (0/10/11/12/20/21/30) to JSON status strings. |
| `python/fetch_wrapper.py` | The ENTIRE pipeline: WAF token → push → wait for code → fetch portfolio (snapshot_full) → fetch both timeline topics on ONE WS → write CSV → compute analytics inline → write portfolio.json + analytics.json + net_worth_history.json. |
| `templates/main.php` + `js/dashboard.js` | Portfolio table with search/filter/sort. Verbatim from upstream. |
| `templates/analytics.php` + `js/analytics.js` | Charts (Cash Flow, Allocation, Net Worth, Dividends) using vendored Chart.js. |
| `TR-GBM-Project/OWNCLOUD-PATCHES.md` (sibling repo) | The diff catalog vs upstream Dashboard. Every divergence has a justification. Shared with `gbm-owncloud`. |
| `scripts/verify_dom_ids.py` + `scripts/verify_wiring.py` | Pre-deploy gates: block `null.addEventListener` and stranded JS refs. Mandatory in `deploy.sh` step 0 and in CI. |
| `tests/` | 9 unit tests covering the wrapper smoke path + verifier regression. Run with `python3 -m unittest discover -s tests`. |

## Recently resolved

- **2026-06-05**: Tests + CI harness landed (v0.1.35). 9 unit
  tests, GitHub Actions green on push, `scripts/verify_dom_ids.py`
  + `scripts/verify_wiring.py` + `unittest discover` as mandatory
  pre-deploy gates in `scripts/deploy.sh`.
- **2026-06-05**: Cleaned 3 stranded DOM references that the new
  verifier surfaced (v0.1.34): rewrote `showStatus()` to route
  through `#toast` instead of the removed `#update-status` span;
  removed the `cf-last-deposit` tile refs that pointed at an
  element dropped from the template in the 2026-05-28 refactor
  (also removed in upstream `Trade-Republic-Dashboard`).
- **2026-06-05**: Order lifecycle eventTypes captured in CSV
  (v0.1.32) — `ORDER_CANCELED`, `TRADING_ORDER_CANCELLED`,
  `ORDER_EXPIRED`, `TRADING_ORDER_EXPIRED`, `TRADING_ORDER_REJECTED`,
  `TRADING_ORDER_CREATED` mapped to Cancelled/Expired/Rejected/Pending.
  ~370 events that were appearing as `Type=Unknown` now categorized.
- **2026-06-05**: Catalog of permitted dashboard→owncloud patches
  written at [`TR-GBM-Project/OWNCLOUD-PATCHES.md`](https://github.com/cdamken/TR-GBM-Project/blob/main/OWNCLOUD-PATCHES.md).
  Replaces the planned (but never written) `UPSTREAM.md` in this
  repo — same content, single source of truth for both GBM and TR
  ports.

- **2026-05-28**: 'Documents' button + `POST /api/download_docs` route.
  `TrService::runDocsDownload()` shells out to `tr-api docs download
  --out {datadir}/<uid>/trade_republic/documents/` with HOME redirected
  to the per-user profile dir. PDFs appear in the user's Files app
  automatically under `trade_republic/documents/<YYYY>/<kind>/`.
  Verbatim port from upstream commit `efd2d71`.
- **2026-05-28**: Chart polish (gradients, smoother lines, polished
  tooltips). Mirrors upstream commit `d6af584`.
- **2026-05-28**: Withdrawal vs Removal split — analytics now matches
  user's mental model of "net capital committed to TR".
- **2026-05-28**: `EVENT_TYPE_MAP` updated for TR's 2026 rename
  (`TRADING_SAVINGSPLAN_EXECUTED`, `BANK_TRANSACTION_*`,
  `SSP_CORPORATE_ACTION_CASH`, etc.).
- **2026-05-26**: Chart.js loading fix (`addScript` auto-appends `.js`,
  don't include the suffix in the path).
- **2026-05-26**: CSS scoping pass — every selector prefixed `#tr-app`
  to win against ownCloud's `core.css`.
