# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

### Local Development

```bash
# Setup
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows
pip install -r requirements.txt
cp env-example.txt .env   # fill in API keys

# Run development server
flask run                  # or: python app.py

# Run tests
python -m pytest test_options_service.py test_backtest_service.py test_membership.py test_crash_regime.py test_trend_regime.py test_regime_service.py test_perf_service.py test_ibkr_service.py test_ibkr_gateway.py -v

# Run a single test
python -m pytest test_options_service.py::TestBlackScholes::test_put_price_atm -v

# API smoke test (all routes, response times, report in logs/)
python health_check.py                               # local :5000, token from .env
python health_check.py https://95.216.198.241 --full # remote, incl. write tests

# Backtest parameter grid search (vol_target × max_exposure)
python optimize_backtest.py --quick

# IBKR order pipeline check — run INSIDE the prod app container (sees the gateway)
docker exec momentum-app-app-1 python _ibkr_order_check.py status          # account, positions, open orders
docker exec momentum-app-app-1 python _ibkr_order_check.py probe F --lmt 1 # whatIf + far-limit order + cancel
docker exec momentum-app-app-1 python _ibkr_order_check.py buy PLUG --qty 1 --yes   # REAL order

# Production server (local)
gunicorn app:app --workers 1
```

### Environment Variables (see `env-example.txt`)
- `TIINGO_API_KEY` — required for stock data and screener
- `RESEND_API_KEY`, `EMAIL_FROM`, `EMAIL_TO` — optional, for email notifications
- `SECRET_KEY` — Flask session secret
- `ADMIN_PASSWORD` — PIN-only digits; omit to run in open mode (no auth)
- `DATABASE_URL` — PostgreSQL URL for production; defaults to SQLite
- `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` — optional, LLM for news digest (falls back to heuristic if absent). Compatible OpenAI API (OpenAI, DeepSeek, Gemini)

## Architecture

### Overview

Single-process Flask app with APScheduler for monthly automation. Serves a vanilla-JS SPA (no framework, no build step) whose markup, CSS and JS are split across `templates/` and `static/`. Backend logic lives in service classes; the app is assembled from focused modules (blueprints, services registry, shared core, jobs, scheduler) rather than one monolithic `app.py`.

### Key Files

**App assembly (split out of the former monolithic `app.py`):**

| File | Role |
|---|---|
| `app.py` | Thin entry point: `create_app()` factory, registers blueprints, starts scheduler. Exposes `app` → `gunicorn app:app` |
| `auth.py` | `@require_admin` decorator (checks `X-Admin-Token` via `current_app.config`) |
| `services.py` | Service singletons registry + accessors (`get_momentum_service()`, …) and the `ibkr_service` instance |
| `core.py` | Business logic shared by routes **and** jobs (long calc, momentum CSV, market monitor lifecycle, briefing payload) |
| `routes/` | One Flask Blueprint per domain: `pages`, `settings`, `panel`, `momentum`, `short`, `options`, `ibkr`, `market`, `backtest`, `prices`, `push`, `quality_value`, `regime` (`/api/regime`, `/api/regime/check`, `/api/regime/settings`) |
| `jobs.py` | Scheduled task bodies (`app` injected by the scheduler) |
| `scheduler.py` | `create_scheduler(app)` — builds the APScheduler and registers the crons |
| `cache_utils.py` | `TTLCache` in-memory cache (spares the ~50 req/h Tiingo quota) |
| `_bt_worker.py` | Backtest worker run as a subprocess by `/api/backtest/run` (own interpreter → gunicorn stays responsive; IBKR disabled, DB cache + Tiingo only) |
| `ibkr_gateway.py` | **Single source of truth** for the IB Gateway container config (env `READ_ONLY_API=no`, `BYPASS_WARNING=yes`, `ALLOW_BLIND_TRADING=yes`, healthcheck, network alias) used by `routes/ibkr.py`, `jobs.py` and mirrored in `docker-compose.yml`. A divergent SDK recreate had left the API read-only in prod (every order rejected with error 321). Also holds the **gateway watchdog** (`watchdog_decide`, pure and tested): no Docker restart policy and no autoheal on the gateway (each restart = one IBKR 2FA prompt; autoheal caused ~100 prompts/day in Dec 2026), IBC exits on 2FA timeout, the app restarts it — immediately for the first 3 failures, then spaced 30 min → 8 h with a single push. State in `Settings.ibkr_gateway_watchdog`; kill switch `ibkr_gateway_watchdog_enabled=false` |
| `_ibkr_order_check.py` | End-to-end order validation CLI (status / whatif / probe / buy / sell / orders / cancel) using `IBKRService` directly, to run inside the app container |

**Service classes:**

| File | Role |
|---|---|
| `models.py` | SQLAlchemy ORM models (see below) |
| `config.py` | Config classes, `DEFAULT_PANEL` (51 tickers), `DEFAULT_NB_TOP` |
| `momentum_service.py` | 12-1 momentum via Tiingo monthly price API (+ IBKR fallback) |
| `finviz_screener_service.py` | Finviz scraping for Death Cross detection (Long & Short) |
| `short_screener_service.py` | Legacy short screener (superseded by `finviz_screener_service`) |
| `screener_service.py` | Long screener via Tiingo IEX bulk endpoint |
| `options_service.py` | Black-Scholes Greeks, PUT/PUT SPREAD strategy engine |
| `backtest_service.py` | Momentum backtest, same method as `calculate`: 12-1 ranked on the full SP500+NDX100 universe (no screener, no ADV filter), live config from `Settings`, realistic day-by-day engine (transaction costs, borrow interest, DCA/TWR vs MWR, margin calls, risk-off = cash), stats via `quantstats` |
| `email_service.py` | HTML email via Resend API |
| `news_service.py` | Fetch RSS feeds + LLM summary (OpenAI-compatible API) for the digests |
| `market_monitor_service.py` | Real-time market alert monitoring (price alerts, VIX, futures) |
| `ibkr_service.py` | IBKR TWS API client (asyncio thread, one persistent trading-capable connection, fixed clientId 11). Socat ports: 4003 live / 4004 paper (4001/4002 are internal to the gateway). `plan_rebalance()` is pure and tested: base = NetLiquidation, **whole shares only** — the TWS API rejects fractional quantities (10243) and cash quantities (10244) even to close a fractional position — sells before buys, fractional complements returned as `manual_orders` for IBKR Mobile. `dry_run` = whatIf per order; statuses read from events and re-checked server-side (`reqAllOpenOrders`), since ib_async flags live orders as `ValidationError` on warnings like 399 |
| `price_data_service.py` | yfinance background collector: SP500 + NDX100 daily (~6 y → `MarketPriceBar`) & monthly (~20 y → `MonthlyPriceBar`); incremental, index composition re-checked monthly via Wikipedia. Treated as a fragile best-effort source |
| `flex_service.py` | IBKR Flex Web Service (2-step async). Parser keeps EXECUTION-level trades only (ext_id = ibExecID), corporate actions as `ADJ` rows, net dividends (withholding tax), deposits, open positions, statement window |
| `perf_service.py` | Perf page logic: `import_flex` (replaces the statement window — fixes fills lost by the old date/qty/price dedup), `position_lifecycles` (chronological average-cost lifecycle reconciled with actual positions: IBKR live, else last Flex `OpenPosition`), TWR with cash flows aligned to the next NAV date, CAGR/Sharpe only from 3 months, `run_flex_sync` |
| `push_service.py` | Web Push (VAPID) notifications for the PWA; keys auto-generated and stored in `Settings` |
| `trend_regime.py` | 4-state market regime on SPY (Goulding-Harvey-Mazzoleni: 12m × 1m momentum → BULL/CORRECTION/REBOUND/BEAR); cash only in BEAR; modes `monthly`/`daily`/`blend`; live pivot level; backtest options `trend_regime`/`trend_params`/`rebound_index` |
| `crash_regime.py` | Post-crash leverage detector (sprint 2, not validated, off by default) |
| `regime_service.py` | LIVE market regime: fresh SPY + QQQ closes (Tiingo → yfinance → DB, partial session dropped), per-index KPIs (pivot, state since, 24-month history), sleeve exposures. Settings `regime_scope` (sleeve/either/spy), `regime_mode` (blend/monthly/daily), `regime_bull_exposure`, `regime_alerts` |

**Frontend (split out of the former monolithic `templates/index.html`):**

| Path | Role |
|---|---|
| `templates/index.html` | HTML shell: `<head>`, `{% include %}` of page partials, `<link>`/`<script>` to assets |
| `templates/partials/*.html` | One partial per page (`_dashboard`, `_short`, `_panel`, `_history`, `_settings`, `_options`, `_perf`, `_market`, `_backtest`) + `_modals`, `_nav` |
| `static/css/app.css` | All styles |
| `static/js/*.js` | Vanilla JS in load order: `core` → `regime` → `dashboard` → `panel` → `short` → `options` → `perf` → `backtest` → `quality_value` (classic scripts, shared global scope) |

### Database Models

**Long strategy**: `PanelAction` → `RecommendationHistory` → `RecommendationDetail`

**Short strategy**: `ShortPanelAction` → `ShortRecommendationHistory` → `ShortRecommendationDetail`

**Options**: `OptionRecommendation` (flat table with all Greeks and strategy details)

**Config**: `Settings` (key-value store: `nb_top`, `date_calcul`, VAPID keys, …)

**Prices**: `MarketPriceBar` (daily bars, IBKR + yfinance via `source` column — read by the backtest), `MonthlyPriceBar` (long monthly history for momentum), `IndexConstituent` (SP500/NDX100 membership)

**Portfolio/IBKR**: `PortfolioSnapshot`, `Transaction` (BUY/SELL/ADJ, `ext_id`), `Dividend` (net), `CashFlow` (Flex imports; open positions in `Settings.flex_open_positions`), `MarketEvent` (monitor alerts), `PushSubscription` (Web Push subscribers)

SQLite in development (`instance/` folder), PostgreSQL in production. `config.py` patches `postgres://` → `postgresql://` for SQLAlchemy compatibility.

### Strategy Logic

**Long (12-1 Momentum)**: Momentum = `(Price[T-1m] - Price[T-12m]) / Price[T-12m] × 100`. Skips last month to avoid mean reversion. Ranked on the **full SP500+NDX100 universe** (~600 tickers, DB-only bulk calculation); recommends top N tickers, inverse-volatility weights normalised to 100 %. **Volatility targeting is disabled** (`core._get_vol_scaling_settings` returns it off).

**Market regime (sprint 3)**: each index (SPY, QQQ) is BULL / CORRECTION / REBOUND / BEAR from its 12-month × 1-month momentum (`trend_regime.py`, Goulding-Harvey-Mazzoleni 2023). Each stock follows its index's regime (Nasdaq-listed → QQQ, others → SPY). Sleeve exposure in "blend" mode = ½·(monthly ≠ BEAR) + ½·(daily ≠ BEAR) + 0.25 if monthly BULL → 0 / 50 / 100 / 125 %. A 0 % sleeve is removed from the top-N ranking; both at 0 % → all cash. Research and validation: `docs/` and the sprint-3 report artifact.

**Short (63-5 Momentum)**: Momentum = `(Price[T-5] / Price[T-63]) - 1`. Targets stocks with Death Cross (Price < SMA50 < SMA200) via Finviz. Entry criteria: `perf_1m ≤ -8%`, `perf_3m ≤ -15%`.

**Options**: Black-Scholes PUT pricing targeting 30–60 DTE, delta −0.25 to −0.40. PUT SPREAD uses a short put at delta −0.10.

Strategy rationale and methodology are documented in `docs/` (`METHODOLOGY.md`, `stratégie_short.md`).

### Authentication

`@require_admin` decorator checks `X-Admin-Token` header against `ADMIN_PASSWORD`. If `ADMIN_PASSWORD` is unset, all routes are open (no auth required).

### Frontend

Vanilla JavaScript (no framework, no build step). The HTML shell `templates/index.html` includes page partials from `templates/partials/` and loads `static/css/app.css` + `static/js/*.js`. The JS files are **classic scripts** sharing one global scope (handlers are wired via inline `onclick=`), so **load order matters** — keep the order in `index.html` (`core` first). All API calls go to `/api/*`. PWA manifest and service worker in `static/` enable iOS home screen installation and Web Push notifications.

### Deployment

VPS Hetzner (`root@95.216.198.241`), Docker Compose. Gunicorn 1 worker. **SSH** : `ssh -i ~/.ssh/id_ed25519 root@95.216.198.241`. PostgreSQL dans un conteneur `db`. Variables d'environnement dans `/opt/momentum-app/.env`. L'app écoute sur `127.0.0.1:8000` derrière un nginx hôte (HTTPS). Déploiement = push sur `main` → GitHub Action (`git pull` + `docker compose up -d app db`) ; le `docker-compose.yml` de prod doit rester identique au dépôt, sinon le pull échoue. IB Gateway dans un conteneur séparé (`ib-gateway`, profil compose `ibkr`), exposé via socat port 4003 (live) / 4004 (paper) ; le recréer avec `docker compose --profile ibkr up -d ib-gateway` (déclenche une 2FA IBKR Mobile) — jamais à la main avec `docker run`.

### Scheduled Jobs

| Job | Schedule | Description |
|---|---|---|
| `job_market_monitor` | Every minute, mon–fri 9h–16h ET | Real-time alerts during US session |
| `job_market_monitor_offhours` | Every 15 min, 24/7 | VIX/futures off-hours (skips during US session); also runs the IB Gateway watchdog (restart with backoff after unanswered 2FA) |
| `job_briefing('open'/'mid'/'close')` | 9h15 / 12h30 / 16h05 ET mon–fri | Briefing emails |
| `job_rebalance_reminder` | 1st of month 8h00 ET | Runs momentum calc + sends rebalance email |
| `job_trend_regime` | 18h10 ET mon–fri | Market regime SPY + QQQ (`core.check_regime_and_alert`): on any sleeve exposure change, recompute targets, log `MarketEvent` REGIME_*, email + push (urgent for cuts); month-end pre-alert. Informational, places no orders |
| `job_flex_sync` | 06h30 Europe/Paris tue–sat | Nightly IBKR Flex sync (`perf_service.run_flex_sync`) so Perf and position impact stay current |
| `job_refresh_prices` | 22h00 ET mon–fri | Refreshes price cache (benchmark + panel) |
| `job_collect_prices` | 00h00 Europe/Paris | yfinance SP500/NDX100 incremental collection |
| `job_digest_actualites` | 10h00 + 20h00 Europe/Paris | RSS news digest via LLM, sent to hard-coded recipients |
| `job_digest_tech` | 10h05 Europe/Paris | Tech & AI digest (personal recipient) |
| `job_screener_reminder` | Last day of Mar/Jun/Sep/Dec, 9h00 ET | Quarterly screener reminder |
