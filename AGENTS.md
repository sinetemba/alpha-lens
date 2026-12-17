# AlphaLens Agent Notes

Context for anyone working on this repository in the future.

## Project overview

- **Name:** AlphaLens (JSE Stock Analysis Platform)
- **Stack:** Python 3.13+, Streamlit, SQLAlchemy 2, APScheduler, Pydantic Settings, Loguru, Twelve Data API, Yahoo Finance, RSS feeds
- **Repository root:** `C:\Repos\AlphaLens`
- **Entry points:**
  - `main.py` – Streamlit dashboard
  - `scripts\run_updater.py` – headless updater (Task Scheduler / Windows Service)

## Environment setup

1. Create and activate a virtual environment in the repo root (`.venv` or `venv`).
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill in real values.

## Database

- **Default:** `sqlite:///./data/stock_analyzer.db` (good for single-user desktop)
- **Production / always-on:** PostgreSQL.
- **PostgreSQL setup on Windows:**
  - `psql` is not on `PATH` by default; the install path for PG 18 is `C:\Program Files\PostgreSQL\18\bin\psql.exe`.
  - Bootstrap DB/user: `& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -f scripts\setup_postgres.sql`
  - Driver: `psycopg2-binary>=2.9.0,<3.0` is in `requirements.txt`.
  - Update `.env`: `DATABASE_URL=postgresql://<user>:<pass>@localhost:5432/<db>`
  - Tables are created automatically via `python -c "from app.database.init_db import init_database; init_database()"`.
  - **Session timezone must be UTC.** The DateTime columns are naive and the app treats stored values as UTC; a non-UTC session timezone silently converts aware values to local wall-clock on write (showing times 2h ahead). `scripts\setup_postgres.sql` runs `ALTER DATABASE ... SET timezone = 'UTC'`, and `app\models\base.py` also passes `-c timezone=UTC` in connect_args. If timestamps were already stored shifted, run `python scripts\fix_postgres_timezone.py --apply` once.

## Schema changes and backups

- No Alembic. `init_database()` runs `create_all` (new tables) then `_migrate_schema()` in `app/database/init_db.py`. `_migrate_schema` generically diffs model columns vs `inspect()` and ADDs whatever is missing (dialect-rendered specs, valid on SQLite and PostgreSQL) — new columns need no migration step. Index/constraint enforcement and data repairs still go in `_enforce_unique_indexes`/`_ensure_plain_indexes`/the schema_meta-gated repair helpers.
- `app/services/backup.py`: the daemon's 60s loop calls `_backup_if_due()` - backs up when the newest file in `data/backups/` is >7 days old (survives sleep, unlike a cron slot), keeps 8, records `database_backup` in `updater_runs`. `run_updater.py --backup` forces one. Take one before any bulk data repair. Every backup is verified before it's kept: SQLite via `PRAGMA integrity_check` on the copy, PostgreSQL via `pg_restore -l` on the archive - when pg_restore isn't installed the dump is kept but `backup.last_backup_verified` is False and the `database_backup` run detail says "(unverified - pg_restore not found)", so an unproven archive can't pass as a good one. The dump writes to a `.partial` name (never matched by the backup listing) and is renamed only after verification - a process killed mid-dump can't leave a truncated file that suppresses real backups for a week or shows as restorable; stray `.partial`s are cleaned up after 24h. Since 2026-11-23 the run happens on a worker thread (pg_dump used to freeze the 60s loop), under `JOB_LOCK`, and filenames carry the PID (`alphalens_YYYYMMDD_HHMMSS_<pid>.dump`) - two concurrent backups used to target the same second-resolution file.
- `scripts/check_stored_prices.py [--all]` - read-only stored-vs-Yahoo close check. The 2026-11-18 note that "SKA R0.0085 was verified correct" was WRONG: SKA is ~R0.85 (EasyEquities agrees) - see "JSE cents/Rand units" below. As of 2026-11-21 (after the repair) every tracked symbol agrees.
- **JSE cents/Rand units** (`collectors/jse_units.py`): Yahoo quotes .JO in ZAc but serves stretches of history in Rand (WEZ 45 -> 0.45 -> 45; ISO was R-valued until 2026-05-18; SKA/EEL's latest bars 0.85/0.03). `YFinanceCollector._to_rand` and the penny scan convert PER BAR: split the series at ~100x steps (50x-200x), the latest stretch is cents unless its last year sits below 1c (JSE minimum price) - then it's Rand. Test the 1c rule on the latest stretch's last ~250 bars only: ancient junk (RNG 0.099 in 2007, MTU 0.8 in 2006) once scaled RNG to R2.9M. Never go back to a blanket /100. The save-time x100/x0.01 correction (`_unit_factor`) refuses any result below 1c, and `normalize_closes` saves with `trust_units=True` (no anchoring on the stored bars being repaired). Every past EE "looks like cents" rescale (SKA, KBO) was wrong, so `_ee_reconcile_units` never rescales EE: a 50-200x EE-vs-stored gap keeps EE's values and raises a "Price unit conflict: SYM" system notification. Repaired 2026-11-21: backups `alphalens_20261121_232410.dump` (before) - ISO R0.20 -> R20.30, SKA R0.0085 -> R0.85, EEL R0.0003 -> R0.03, RNG/MTU re-normalised, 20 ISO listing-month junk bars and 243 sub-cent KBO bars deleted, SKA/KBO backfill buy prices corrected. `stock_prices.volume` is int32 - larger glitch volumes are stored NULL.
- `scripts/sync_easyequities.py` - headless EasyEquities holdings sync (same code path as the Portfolio page; it was `_sync_holdings.py` in the repo root). The sync itself lives in the Streamlit-free `app/services/easyequities_sync.py` (`sync_portfolio_from_easyequities`, `_sync_holding_from_easyequities`, `_ee_reconcile_units`, `_normalize_account_type`); `app/dashboard/portfolio.py` keeps a thin wrapper that stashes raw holdings for the debug expander and re-exports the helpers for tests. The updater daemon also calls it via `_sync_easyequities_if_due` (gated to ~once/day by `EE_SYNC_MIN_AGE`).

## Windows headless updater

- `scripts\run_updater.py` (via `app\services\updater.py`) is the **only** scheduler in this app - it owns all price/news/historical/dividend fetching. `main.py` (the Streamlit dashboard) does not run a background scheduler of its own; it only reads from the database and offers a manual "Refresh Prices" button. An in-process `SchedulerService` used to run inside the dashboard too (hourly, no quota/lock safeguards) - it duplicated the headless updater's work against the same shared Twelve Data quota and was removed. Do not reintroduce a scheduler inside `main.py`.
- **Recommended:** Task Scheduler via `scripts\install_updater_task.ps1` (run PowerShell as Administrator). The installed task runs with `ExecutionTimeLimit = 0` (a daemon must not hit the 3-day default kill) and `RestartCount 3`/`RestartInterval 5min` for crash recovery.
- The script prefers `.venv\Scripts\python.exe` or `venv\Scripts\python.exe`, then falls back to `python` in `PATH`.
- Correct trigger parameter for logon is `-AtLogon`, not `-Logon`.
- Schedule:
  - `09:00, 13:00, 17:00` – price + news (`--price-news`)
  - `18:00` – full update (`--full`)
  - logon + workstation unlock – lightweight refresh (`--logon`, debounced).
    The unlock trigger is a `SessionStateChangeTrigger` (`StateChange = 8`)
    built via `MSFT_TaskSessionStateChangeTrigger` CIM; `-AtLogon` alone does
    not fire on unlock.
- **Alternative:** `scripts\windows_service.py` using `pywin32` (`--install`, `--start`, etc.).

## Dashboard (Streamlit)

- Start it with `scripts\run_dashboard.py` (or the `AlphaLensDashboard` scheduled task from `scripts\install_dashboard_task.ps1`), **not** a bare `streamlit run main.py`. The launcher passes `STREAMLIT_SERVER_ADDRESS`/`STREAMLIT_SERVER_PORT` from `.env` (default `localhost:8501`) - a bare `streamlit run` binds every interface, and with Windows Firewall allowing Python inbound on the Public profile the dashboard (holdings, sync/backup buttons, no login) was reachable from any network the PC joined. Verified 2026-11-19: no longer reachable via the LAN IP. `.streamlit/config.toml` (tracked - the rest of `.streamlit/` stays gitignored) also sets `server.address = "localhost"`, so even a bare `streamlit run main.py` binds to 127.0.0.1 only.
- The task uses the project venv's `pythonw.exe` (no console), runs at logon **without elevation** (no admin needed to install), restarts up to 3x on crash, and writes Streamlit output to `data/logs/dashboard.log`. It previously ran on a global Python while the venv/tests/requirements pin Streamlit (1.66.1 since 2026-11-19 - bumped from 1.38 for GHSA-7p48-42j8-8846, a Windows SSRF/NTLM advisory fixed in 1.54.0) - keep it on the venv. Task Manager shows the base `Python313\pythonw.exe`; that's the venv launcher's child, loading `.venv\Lib\site-packages`.
- Restart: `schtasks /end /tn AlphaLensDashboard` then `schtasks /run /tn AlphaLensDashboard`. Remove: `scripts\uninstall_dashboard_task.ps1`.
- A bare `streamlit run main.py` failing with "Port 8501 is not available" is expected while the task is up - the app is already live on that port and the running process caches imported modules, so restart the task to pick up code changes. For a second instance: `.venv\Scripts\python.exe -m streamlit run main.py --server.port 8503` (bare `streamlit` is the global Python). The README's Troubleshooting section lists all the options (use it / second copy / swap the task for a terminal / uninstall the task).
- Local port map: 8501 AlphaLens (fixed in `.streamlit/config.toml`, so a clash fails instead of moving), 8502 fantasy-vibes (`C:\Repos\fantasy-vibes`), extra copies 8503+. Streamlit reads `.streamlit/config.toml` from the working directory AND from beside the main script (script-level wins). fantasy-vibes' config was at its repo root, so `streamlit run main.py` from its `app\` folder ignored it and took 8501 on `::` (all interfaces) - Windows let that coexist with AlphaLens' 127.0.0.1:8501, and `localhost` could reach the wrong app (seen 2026-11-20 and 2026-11-23). Fixed 2026-11-23 by moving it to `fantasy-vibes\app\.streamlit\config.toml` (beside `app/main.py`): verified 127.0.0.1:8502 when started from either folder.

## Running the updater manually

```powershell
cd C:\Repos\AlphaLens
python scripts\run_updater.py --help
python scripts\run_updater.py --price-news
python scripts\run_updater.py --full
python scripts\run_updater.py --logon
python scripts\run_updater.py --normalize-closes   # one-shot: rewrite bars to adjusted close (backup first)
```

## API rate limits

- **Twelve Data** free tier: 8 credits/minute, 800/day. A request costs **one credit per symbol** - a 10-symbol batch quote is 10 credits and is rejected outright on the free tier. Quote batches are capped at the per-minute limit (`max_batch_size()`), and every attempt including retries is throttled and counted.
- The app throttles automatically and falls back to **Yahoo Finance** for prices, history, and dividends.
- **The free plan serves no JSE symbols** (checked 2026-11-18: SOL/AXX need the Pro plan, NPK resolves to NYSE). In the whole log history every price/history/dividend came from Yahoo. `TWELVE_DATA_ENABLED=false` (the default since 2026-12-17 - set it true only with a paid plan) skips Twelve Data entirely (no requests, no quota caption); the cost of leaving it on is 429 noise and ~12 min of rate-limit sleeping per daily historical run (the batch history job caps its Twelve Data spend at `DataService.TD_HISTORY_TIME_BUDGET` = 180s of wall-clock, then the rest of the list goes straight to Yahoo, so a rate-limit storm can't hold `JOB_LOCK` hostage). With Twelve Data off, `_close_corroborated` falls back to `YFinanceCollector.get_meta_price_rand` (meta `regularMarketPrice` - a different Yahoo field than the history series) so a real crash is still accepted instead of every implausible close being rejected forever.

## Common commands

```powershell
# Verify settings load
python -c "from app.config.settings import settings; print(settings.database_url)"

# Init database (works for both SQLite and PostgreSQL)
python -c "from app.database.init_db import init_database; init_database()"

# Run dashboard
streamlit run main.py

# Install scheduled updater task
.\scripts\install_updater_task.ps1

# Query the task
schtasks /query /tn AlphaLensUpdater
schtasks /run /tn AlphaLensUpdater

# Uninstall the task
.\scripts\uninstall_updater_task.ps1
```

## Known quirks

- `psql` is not on `PATH`; use the full `C:\Program Files\PostgreSQL\<version>\bin\psql.exe` path.
- The PostgreSQL `postgresql-x64-18` service may not be startable/stoppable from a non-elevated PowerShell session; admin rights are required.
- `scripts\install_updater_task.ps1` must be run from the repo root and as Administrator. The correct design is two tasks: `AlphaLensUpdater` (daemon) and `AlphaLensUpdaterLogon` (`--logon`). A single task with multiple actions runs every action on every trigger, which is wrong.
- Docker may be installed but the engine may not be running; verify before relying on a container.
- The `updater.log` file is written to `data/logs/updater.log`; the parent directory is created automatically.
- Logging goes through `app/utils/logging_setup.configure_logging` (main.py + updater): it removes loguru's default DEBUG stderr sink and adds the log file, plus a console sink only when stderr is a TTY. Under the scheduled tasks stderr is redirected, so `dashboard.log` now holds only Streamlit's own output/tracebacks - app lines are in `app.log` (they used to be duplicated in both). Recurring per-item warnings are summarised per batch/feed (rescales, unparseable RSS dates); Yahoo retry notices are INFO (the caller logs the final failure).
- RSS dates: News24's capi24 feed uses `Friday Nov 20 2026 17:24:41` (no zone) - it is UTC (matches the article pages' `datePublished +00:00`, checked 2026-11-21); `RSSScraper._FALLBACK_FORMATS` parses it. Before 2026-11-21 ~25% of News24 articles were dated at fetch time; 39 older ones still are.
- The JSE index symbol `^J203.JO` must be explicitly tracked by the updater; otherwise the Home page "last market data" caption goes stale.
- Startup lock race (seen 2026-12-15): the daily historical job routinely holds `JOB_LOCK` 10+ min, so a logon firing `AlphaLensDashboard` + `AlphaLensUpdaterLogon` mid-job made BOTH time out when `init_database()` waited only 120s - the dashboard showed "Database initialization failed" and the one-shot exited 1. Fixed: `init_database(lock_timeout=600)` (parametrised; the wait must outlast a routine job since logon is exactly when catch-up jobs start), and main.py shows a "Retry initialization" button that calls `_init_database_once.clear()` + `st.rerun()` - `st.cache_resource` caches raised exceptions, so before the button existed the error page persisted on every reload until a process restart. The dashboard task's crash-restart also self-heals it.

## SQLite to PostgreSQL migration

If a user switches `DATABASE_URL` to PostgreSQL after using SQLite, the old data in `data/stock_analyzer.db` is not copied automatically. Use:

```powershell
python scripts\migrate_sqlite_to_postgres.py
```

It truncates the Postgres tables and copies all rows from the SQLite file, preserving primary keys and resetting `id` sequences. It is idempotent.

## Upcoming JSE IPOs / new listings

Implemented 2026-11-19 per the earlier spec. Alerts the user when a company IPO
is announced so they can subscribe during the offer window (before listing day).

- **Source:** `MoneywebCollector.get_sens_announcements()` scrapes the public
  SENS page (`tools-and-data/moneyweb-sens/` — no login needed; deliberately
  not gated on `enabled`/credentials). Rows come from `div.sens-row`:
  `time[datetime]`, a `click-a-company` ticker link, and a `mny_sens` headline
  link (`NAME – headline`, or the title alone for ticker-less announcements).
- **Filter:** `is_ipo_announcement()` in `app/services/ipo.py` whitelists
  real-IPO phrases ("pre-listing statement", "intention to list", ...) after
  excluding instrument-listing noise ("new financial instrument", "listing of
  additional", interest payments). Genuine IPOs are ~5-10/year — precision
  over recall; tune the phrase lists there.
- **Flow:** `UpdaterService._update_ipo_listings()` daily 08:00 (+ `--ipo`
  one-shot) -> `update_ipo_listings(db)` stores new rows in
  `upcoming_listings` (dedup by unique `source_url`), creates `type="ipo"`
  notifications, then `_mark_newly_listed` probes `<symbol>.JO` via
  `YFinanceCollector.get_latest_bars` — first bars flip status to "listed" and
  notify "now trading". Page: `app/dashboard/upcoming_ipos.py` ("IPOs" nav,
  includes a manual "Scan SENS now" button).
- **Caveat:** early warning only — subscribing still goes through a broker
  during the offer window in the pre-listing statement.

## Review fixes 2026-11-22 (gold prices, alerts, tests, restore)

- **Gold/silver spot** (`services/metal_prices.live_metal_spots`): Yahoo
  COMEX futures x USD/ZAR first (`YFinanceCollector.get_metal_spots`), GoldAPI
  only fills a metal Yahoo missed. GoldAPI returned 403 on everything
  (2026-11-22: bad key or the 100/month quota) and the Krugerrands page, which
  never cached failures, fired ~14 sequential GoldAPI requests per rerun
  (18.8s open, 13.8s per click). Now: the page caches `_get_live_spots` 5 min
  INCLUDING failures; `GoldAPICollector` skips itself 6h after 401/403/429 and
  10 min after other errors (class-level, shared by every instance); year-end
  prices come from ONE Yahoo history download (`get_metal_year_ends_zar`,
  cached 6h) instead of 10 GoldAPI calls, Alpha Vantage as fallback. The page
  names its price source and warns when it is showing a stored price. Source
  health keys `yahoo_metals`, `goldapi`.
- **Alerts are edge-triggered** (`NotificationService.check_price_alerts` /
  `check_technical_alerts`): target/stop alert when the previous bar was on
  the other side of the level, or once when the level is already crossed and
  nothing was alerted since the watchlist item was last edited
  (`_alerted_since(title, item.updated_at)`); RSI alerts on entering the
  70/30 zone. Before, every run inside the condition re-alerted after the 20h
  dedup (SOL/NPK/DRD target alerts 4 days running). The 10 SKA alerts raised
  on the corrupted R0.0085 bars were annotated as false.
- **Tests:** `tests/test_page_smoke.py` renders all 12 pages in AppTest
  against a seeded SQLite file with non-loopback sockets refused and
  `yfinance.download/Ticker/Search` raising (yfinance uses curl_cffi, below
  Python's socket module). It stubs `streamlit.env_util.is_repl` - bare-mode
  AppTest calls inspect.stack() on every element, minutes on Windows. Don't
  monkeypatch `time.sleep` there: `module.time.sleep` IS the global one and
  Streamlit's wait loops then spin. `TEST_DATABASE_URL` (conftest) runs every
  `db_session` test on PostgreSQL, truncating tables between tests; it refuses
  a database name without "test" or equal to DATABASE_URL. CI runs both. Two
  updater tests used to call the real Luno API - mock `LunoCollector` in any
  test that runs `_update_prices_and_news`.
- **Restore drill:** `scripts/test_restore.py --target-url <scratch db>`
  restores a `.dump` (`--no-owner --no-privileges`: the dump GRANTs to the live
  `alphalens` role) and compares every table's row count with live. Verified
  2026-11-22: all 18 tables restored. Locally, a throwaway server works
  without admin rights: `initdb -D <dir> -U testuser --auth=trust` then
  `pg_ctl -D <dir> -o "-p 54329" start` (the app's role can't CREATEDB).
- **Schema changes no longer break the running dashboard:** `main.py` keys
  `_init_database_once` on a fingerprint of every model column, so a model
  edit Streamlit hot-reloads re-runs the migrations ("column ... does not
  exist" until restart, seen 2026-11-22).
- **Home movers fallback:** when Moneyweb's movers feed
  (`cache.moneyweb.co.za/mny-mover-tables.php`) fails - it returned HTTP 502
  for a few minutes on 2026-11-22 while the rest of the site was up - the
  Home page says so honestly (`_movers_failure_text`: a 5xx is Moneyweb's
  server, not the user's network) and shows the biggest last-session moves
  among the user's tracked shares from stored closes (`_tracked_movers`),
  labelled "(your shares)". Source-health key `moneyweb_movers`.
- **Company View news** uses the stored RSS articles when the store is fresh
  (<12h, `CompanyNewsService._store_is_fresh`) even if none match - the live
  5-feed scrape ran on nearly every company selection (10.9s -> 6.8s).

## Review round 3 fixes (2026-11-23)

- **CI had never run the tests:** `pip-audit` ran first and failed for 30+
  runs (lxml 5.3.0, apprise 1.9.0, python-dotenv 1.0.1, pytest 8.3.3 had
  advisories), skipping every test step. Pins bumped (pytest-asyncio 1.5.0
  for pytest 9); the audit now runs LAST with `if: always()` - an advisory
  still fails the build but can't hide test results. Check a clean env, not
  `.venv`: a fresh `pip install -r requirements.txt` + `pip-audit` is what CI
  sees (the local venv had stale tornado/aiohttp/gitpython/diskcache, which
  nothing required and were removed). Streamlit 1.66 runs without tornado.
- **Secrets are redacted from every log line** (`logging_setup.secret_values`
  / `redact_secrets`, a loguru patcher): any setting whose name contains
  key/secret/password/token/pwd/webhook (>= 8 chars), plus the password
  embedded in `database_url` (extracted by regex - "database_url" matches no
  name part, but a raw psycopg2 error can echo the connect string). The
  patcher also folds `record["exception"]` into the message: `{exception}`
  renders at sink time AFTER the patcher and used to bypass redaction
  entirely. The Twelve Data apikey had been logged 583x (Aug-Sep 2026, a
  requests error echoing the URL); that log was scrubbed in place.
- **Dividend repair** `scripts/fix_dividend_cents.py [--apply]` (dry run by
  default, back up first; idempotent). Applied 2026-11-23 in three rounds -
  1,535 -> 956 rows, 687 changes: 537 same-date 100x twins deleted; 42 same
  payout stored under two dates <=20 days apart (ex-date + another source's
  date - double-counted income) deduplicated; 108 rows /100 - lone cents
  rows (30x median, iterated), pre-2005 cents eras (a row before the
  symbol's first stored price >= 8x its first 6 validated payouts: SUR/NTC/
  EXX/SOL/RMH/PPC/AEG 2000-04 clusters) and implausible yields (>12% of that
  day's price AND >= 15x median: STX40 2016 R9.20 on R46). Floor 0.1c, NOT
  1c: the 1c JSE minimum is a PRICE tick and dividends can be fractions of a
  cent (PMV 0.5c). Left as-is: BAT (Brait - rights issues/capital
  distributions, no pre-2017 prices to check against, no payout since 2017)
  and NPK pre-2016 (consolidation-adjusted, internally consistent). Neither
  reaches the UI: the Dividends page shows the 200 newest rows (2023+) and
  income counts only payouts while held. Holdings' dividend totals were
  unchanged (R2,532.68).
- **Root cause of the twins, fixed:** every dividend refresh walks Yahoo's
  WHOLE history; a raw cents value the guard didn't rescale missed the
  stored (correct) key and was inserted as an "additional same-day
  dividend". `DataService._same_payout_other_unit` now skips an incoming
  payout when a ~100x / ~1/100 amount is stored for that day (Yahoo and
  Twelve Data paths). The median guard uses only the last
  `DIVIDEND_GUARD_YEARS` (6) of payouts - pre-2005 cents clusters would
  skew a whole-history median.
- **Notifications page:** type filter; unread "Action may be needed" SENS
  alerts pinned on top and expanded.
- Removed unused YFinanceCollector get_actions/get_major_holders/
  get_recommendations/get_calendar/get_history (get_splits is used by
  services/corporate_actions.py). `portfolios.initial_investment` is unused
  and never maintained - don't read it.

## Review round 4 fixes (2026-11-23)

- **Portfolio Action - "— not trading":** `_holding_price_stats` flags a
  holding with >= 15 zero-volume days of its last 20 AND one unchanged price
  (`NOT_TRADING_*`); its trend signal is replaced. EEL (20/20, R0.03) said
  "Sell — still falling", SKA (19/20, R0.85) "Buy — recovering"; PMV (14
  zero days, 5 prices) is thin but trades and keeps its signal.
- **Suspensions persist until prices resume:** `holding_statuses` treats a
  suspension notice with no stored price after it (+7d) as still in force,
  however old - KBO's 2025-08-13 notice had aged out of SUSPENSION_FRESH.
  Its query keeps the 365-day cutoff for everything EXCEPT suspension /
  resumption headlines, which are fetched at any age.
- **Company View refreshes untracked shares:** only watchlist/held symbols
  are updated by the daemon, so Company View showed Naspers' 11 Sep price on
  23 Nov. Opening an untracked share older than 2 days runs one incremental
  `update_historical_data` (once per session per symbol); still >7 days old
  -> a warning (possibly suspended/delisted).
- **SAFEX + futures in every price run** (`updater._refresh_daytime_commodities`,
  after the portfolio snapshot): one request each. Only in the 18:00 job,
  a PC asleep at 18:00 caught up the next morning before that day's SAFEX
  prices (published ~12:45) existed. They still also run in the 18:00 job.

## Review round 5 fixes (2026-12-17)

- **Splits/consolidations are accepted, then history is rebuilt:** ORN's 1:20
  consolidation (ex 2026-12-09, Yahoo split ratio 0.05) put every new bar
  ~18x above the stored R0.22, and `_bulk_save_stock_prices` rejected it
  every run for two weeks - only a LONE rejected bar was ever cross-checked.
  Now several rejected bars are cross-checked too when they are the batch's
  whole tail AND agree with each other (`_is_rebased_tail`); corroborated ->
  accepted and queued in `DataService.pending_rebase`. Any corroborated large
  move (single bar too) queues it. `rebuild_pending()` (run at the end of
  `update_stock_prices`/`update_historical_data[_batch]`) rewrites the whole
  stored series from Yahoo's adjusted history (`normalize_closes`) and runs
  `apply_recent_splits` for the symbol (60-day window). ORN repaired live:
  holding 9,251.74 -> 462.59 shares (cost R0.364 -> R7.28), every bar
  rescaled.
- **Weekly job catch-up:** the Sunday 02:00 weekly cleanup (news/notification
  pruning + holdings split check) had NO successful run in the 90-day
  heartbeat history - slept through every week. `_weekly_catch_up_if_due`
  (minute loop) runs it when no success is newer than 8 days; the split
  window is 30 days (idempotent via the logged split row).
- **SENS for held shares were not stored 2026-11-23 .. 2026-12-17:** 183
  rows saved undated (headline "(SENS)") by an early parser fell outside the
  dedup prefetch (`published_at >= 2y ago` drops NULLs), were re-inserted
  each run, hit the unique `source_url` index and the rollback discarded
  the WHOLE batch ("hit a concurrent write" in the log). Dedup is now on the
  exact fetched URLs (any symbol, any date); undated rows are filled in
  silently when Moneyweb lists them again; a real concurrent write retries
  row by row with savepoints. The 183 undated rows themselves were repaired 2026-12-18 by
  `scripts/fix_undated_sens.py --apply` (dry run by default; dates/headlines from each
  announcement page's `article:published_time`/og:title via
  `MoneywebCollector.get_announcement_meta`; all 183 resolved, 2014-2026).
- **Metals.dev in the daily job:** `services/metals_dev_rates.py`
  (`refresh_metals_dev`, `COMMODITY_SYMBOLS`, `save_latest_rates` -
  Streamlit-free; the Commodities page re-exports them). Before, only the page
  fetched them and AV_*/MD_* froze from 2026-11-26. One request/day (free
  tier ~100/month). XAU_ZAR/XAG_ZAR are only persisted when you hold bullion
  (net-worth path) or open the Krugerrands page - by design.
- **Startup no longer waits for the job lock when nothing changed:**
  `init_database` records `init_<hash>` in schema_meta (`_init_fingerprint`:
  model tables/columns/indexes + init_db.py source + COMPANY_NAME_OVERRIDES)
  and skips straight out when it matches. The marker is written only when
  `_init_complete()` verifies every model column and repair key exists - a
  swallowed step failure retries on the next start.
- **Stale code notice:** `app/utils/code_version.py` fingerprints the source
  files' mtimes at import. The daemon writes an `updater_started` heartbeat
  with its fingerprint (and logs once when files change under it); the
  dashboard's status banner says which task (Dashboard/Updater) needs a
  restart. On 2026-12-17 the daemon ran the retired EE password login for
  hours after the cookie-login change landed.
- **Home:** a "Data health" warning lists sources failing 12h+ and held
  active shares that priced in the last 60 days but not in the last 5
  sessions; under Portfolio Value a caption says when share quantities come
  from an EasyEquities sync older than 2 days (prices on Home are fresh
  stored closes; quantities only change on a sync).
- **Notifications:** repeats of one alert (type, title, symbol) collapse into
  one row "(xN since <date>)"; "Mark all N as read" covers the group.
- `update_stock_prices` logs ONE "No price from any source for N symbol(s)"
  warning per run instead of an ERROR per symbol (was the bulk of app.log).
- Not changed: waking the PC for the 09/13/17h slots. The schedule lives
  inside the daemon (APScheduler), so it would need separate wake-timer
  tasks - the catch-up loop covers missed slots instead.

## SENS for held shares (suspensions, corporate actions)

Added 2026-11-22 after SGP (Sail Mining) showed as a R0 holding with no
explanation: suspended on the JSE since 2022-07-18, with a 7.2c repurchase
offer + delisting proposed 2025-12-12 and its timetable still pending.

- `services/holding_sens.refresh_holding_announcements` runs in the daily
  historical job (+ `run_updater.py --sens`): one Moneyweb company page per
  held JSE share (`MoneywebCollector.get_company_sens`, ~10 latest SENS each,
  0.5s apart, ~45s for 42 holdings) into `sens_announcements` (dedup by
  `source_url`). Not the all-company SENS page - it spans ~1 trading day, so
  a slept-through day would lose announcements. `parse_sens_rows` is shared
  by both pages.
- New rows raise `type="sens"` (📢) notifications; a symbol's first fetch
  backfills history but only alerts the last 3 days. Decision-type headlines
  (`CORPORATE_ACTION_PHRASES`: offers, delisting, odd-lot, circular, business
  rescue, liquidation...) get an "Action may be needed - " title. Routine
  AGMs are deliberately NOT actions (they flagged 28/42 holdings), and a
  later "Results of ..." announcement sharing the phrase concludes an action
  (RMH's odd-lot offer).
- `holding_statuses` -> Portfolio page: `_render_unpriced_notice` shows a
  warning per suspended holding (latest suspension notice + pending action,
  linked) and per held share with a decision-type SENS in the last 365 days;
  the Action column says "— suspended" instead of "Sell — no prices" (a
  suspended share can't be sold). Trading suspensions only: "suspension of
  operations at <mine>" (WEZ) and "suspensive conditions" are not.
- **Key facts** (`services/sens_facts.py`, rule-based): for decision-type
  announcements the page text (`MoneywebCollector.get_announcement_text`,
  trimmed by `sens_body_text`) is parsed for the salient-dates table
  (general meeting, last day to trade, voting record date, proxy deadline,
  offer opens/closes, payment), deal-sized Rand amounts (>= R1m), cents-per-
  share offer prices and irrevocable-undertaking %, max 5 by priority, stored
  " · "-joined in `sens_announcements.facts` and shown in the notification
  and Portfolio notice. Dates are matched line by line (a year from the next
  table row was once borrowed) and the circular-receipt record date is
  skipped via a next-line look-ahead. A figureless update borrows only PRICE
  facts from the earlier notice of the same action, never its dates (SGP's
  Jan update: "timetable will be revised").
- **Catch-up:** `alerted_at` marks notified rows; every open action
  (`pending_actions`: <365d, any age while suspended) not yet alerted is
  notified once with a "Still open" lead. Several open actions per holding
  are kept (APF had two circulars on 13 Nov); later notices of the same
  action supersede earlier ones, but distinct circulars all stay.
- Bond/noteholder notices put a truncated title in the `<strong>` "company"
  slot; when that text has lower-case letters, the headline is the longer of
  it and the URL slug (`_headline_from_slug`) - either can be the cut one.
- Source-health key `moneyweb_company_sens`.

## Penny stocks scan and near-52w-low alerts

- The scan lives in Streamlit-free `app/services/penny_scan.py`
  (`scan_penny_stocks`: one batched `yf.download` of the curated
  `JSE_PENNY_CANDIDATES` + `scannable_db_stocks`, 1y bars + dividends). The
  Penny Stocks page only caches it (`_scan_penny_stocks`, 30 min) and renders.
  Keep Streamlit out of `penny_scan.py` - the updater imports it.
- **Shared snapshot:** `run_near_low_alerts` persists each scan via
  `save_scan_snapshot` (one JSON row in the `penny_scan_snapshot` table, id=1).
  The page's `_penny_scan` serves that snapshot when it's <48h old
  (`SCAN_SNAPSHOT_MAX_AGE`) instead of re-paying the ~20s Yahoo download;
  "Rescan" and any stale/missing snapshot trigger a live scan which then
  replaces the snapshot (`load_scan_snapshot` also drops rows above the
  current `PENNY_PRICE_LIMIT`, so a lowered cutoff can't resurface them).
- `PENNY_PRICE_LIMIT` env var (`settings.penny_price_limit`, default 5.00)
  sets the screen cutoff. Candidates were probed for <R10 names, so values
  up to ~10 have coverage; above that the candidate list needs re-probing.
- `_apply_staleness` floors `market_day` at `_previous_trading_session`
  (SA-holiday-aware), not just the newest bar - a wholesale-stale .JO feed
  can't hide its own staleness. It accepts an explicit `market_day` for tests.
- `JSE_PENNY_CANDIDATES` (82) = JSE equities that traded below R10 in the
  year to 2026-11-20, from probing ~290 tickers on Yahoo (202 had data). The
  scan returns `missing` (symbols with no usable history) and logs them; the
  page caption shows "N of M symbols returned data". Re-probe roughly yearly.
- `run_near_low_alerts` runs at the end of the daily historical job (so it
  gets the catch-up after sleep; a failure only logs a warning). Rows that
  are not stale and close within `PENNY_LOW_ALERT_PCT` (default 10) of their
  52w low raise `type="price"` "Near 52-week low: SYM" notifications, at most
  once per symbol per 30 days (`NEAR_LOW_COOLDOWN` - `create_notification`'s
  own dedup only spans 20h). `PENNY_LOW_ALERT_ENABLED=false` turns it off.
- `scannable_db_stocks` excludes symbols containing `. ^ _ =` (indexes,
  forex, `AV_*`/`XAU_*`, Yahoo futures like `NG=F`) - they 404 as `X.JO`.
- Each row carries `setup` (`_setup_tag`, first match wins): "Extended"
  (RSI≥70) > "Recovery · long" (≤15% off the 52w low AND stabilising -
  MACD hist >0 or RSI≥45) > "Bounce · short" (RSI<30) > "Trend · mid"
  (above SMA-20/50, positive 3m momentum) > "Weak" (below SMA-20, negative
  momentum) > "Watch". Near-low without a turn signal is deliberately NOT
  Recovery - a knife isn't a bargain. Thresholds: `SETUP_*` constants.
- `_trailing_dividend_yield` unit-checks each Yahoo dividend against its
  own day's close (>50% of the share price = cents, same rule as
  `_dividend_amount_rand`) - Yahoo mixes ZAc/ZAR per ticker, so a blanket
  /100 understates Rand-denominated yields 100x.
- Commodity stored-close units differ per pseudo-symbol (`COMMODITY_SYMBOLS`
  in `dashboard/commodities.py` carries a `unit` field): `AV_*` metals are
  ZAR/gram (Metals.dev `unit=g`), `MD_*` base metals (aluminum, nickel,
  zinc, lead) are ZAR/**metric tonne** - Metals.dev applies `unit=g` to
  every metal, so base-metal rates are x1e6 at save time. LBMA/MCX/IBJA
  symbols in the response are deliberately untracked. The Alpha Vantage
  backfill serves native USD units (gold/silver per troy oz, copper per
  metric tonne) - `_save_historical_prices` converts `USD x ZAR=X /
  _AV_GRAMS_PER_UNIT` at save time; the `commodity_av_units_v1`
  schema_meta repair deleted the legacy unit-mixed bars.
- Energy/Agriculture/Livestock on the Commodities page come from Yahoo
  front-month futures (`services/commodity_futures.py`, `FUTURES`: CL=F,
  BZ=F, NG=F, RB=F, HO=F, ZW=F, ZC=F, ZS=F, KC=F, SB=F, CC=F, CT=F, LE=F,
  HE=F) stored as `YF_*` pseudo-symbols in ZAR per quote unit, converted at
  each day's `ZAR=X`. Grains/softs/livestock quote in **USX (US cents)** -
  the per-contract scale is 0.01. One batched keyless request (1y backfill,
  then 1mo incremental); refreshed by the page (auto once per session when
  stale + Refresh button) and the daily historical job. The page renders
  one table and one chart tab per `CATEGORY_ORDER` entry; copper is stored
  per gram but displayed per tonne (`_DISPLAY_PER_TONNE`).
- SA grains (`services/safex_prices.py`, `collectors/safex.py`): SAFEX white
  maize / yellow maize / wheat as `SFX_WMAZ`/`SFX_YMAZ`/`SFX_WEAT` in R/tonne,
  scraped from Grain SA's public SAFEX Feeds page (server-rendered table; the
  JSE site 403s scripts). "The price" = front contract: nearest month AFTER
  the trading day's month (the delivery-month contract goes thin). The "SA
  Grains (SAFEX)" table shows a `vs CBOT` gap against `YF_CORN`/`YF_WHEAT`
  converted at 39.3679 / 36.7437 bushels per tonne (white maize vs CBOT corn
  - no white-maize CBOT contract). Refreshed with the futures (page + daily
  historical job). No history backfill: SAGIS publishes yearly .xls files
  only after year-end (2025 = latest), useless for the 90-day charts, so the
  series accumulates from 2026-11-20. A Grain SA redesign makes
  `get_contracts()` return None and logs "layout changed?".

## Cross-DB SQL expressions

The `strftime('%Y-%m-%d', timestamp)` function is SQLite-only. For PostgreSQL, use `func.date_trunc('day', timestamp)`. The `app/dashboard/utils.py` helper `day_of(db, col)` selects the right one from the session's engine dialect (not `settings.database_url`, so SQLite tests work against a Postgres-configured `.env`).

## Data-write conventions

- Zero/negative OHLC values are treated as missing (`_apply_price_values`) - Yahoo history uses `auto_adjust=True` and has no `Adj Close`, so `adjusted_close` falls back to `close`. 13,365 legacy `adjusted_close = 0.0` rows were repaired 2026-11-18.
- Every Yahoo path uses `auto_adjust=True` (`get_latest_bars` included since 2026-11-21), so `close_price` is uniformly adjusted close - latest-bar and history paths no longer mix raw/adjusted around ex-dividend days. `run_updater.py --normalize-closes` (`DataService.normalize_closes`) rewrites stored bars from adjusted history and recomputes indicators; it ran once on 2026-11-21 (backup taken first). Re-run it if a symbol's older history was re-ingested raw.
- Daily bars are keyed by naive exchange-local midnight (`YYYY-MM-DD 00:00`), not UTC instants. Re-fetches overwrite the same bar in place — never insert a duplicate row for the same `(symbol, timestamp)`; that pair has a unique index.
- All `DateTime` columns are naive and store UTC. Use `utcnow_naive()` from `app/models/base.py` for defaults/writes — never write `datetime.now(timezone.utc)` (aware) into a naive column; SQLite would store a `+00:00` suffix and break ordering.
- Save helpers in `data_service.py` (`_save_price_from_quote`, `_save_recent_bars`) return `bool` and roll back on error. `_save_recent_bars` writes every bar in the fetched Yahoo frame (gap-filling missed days), not just the latest. `update_stock_prices`/`update_dividends` **require** an explicit symbol list (no all-stocks fallback — that was a quota trap); they batch Twelve Data quotes 10-per-request and Yahoo fallbacks via `yf.download`. Batched quotes must carry `mic_code == XJSE` per result — same strict check as `get_quote`.
- `_get_tracked_symbols` (updater) returns watchlist + JSE-eligible portfolio symbols **intersected with `Stock.is_active`** — a deactivated stock is not fetched even if still on a watchlist. Deactivation is the bad-ticker/delisting kill switch: the add paths set it automatically when a symbol has no backfill and no stored prices, re-adding reactivates, and Company View's "Manage tracked stocks" expander toggles it manually.
- `update_historical_data` is incremental: once a backfill exists it fetches only ~the last stored bar + 7-day overlap, not the full window. The daily job calls `update_historical_data_batch(symbols)` — same per-symbol logic (single-symbol version remains for the dashboard add paths) but one grouped stats query + one batched `yf.download` (`get_history_batch`) for all Yahoo fallbacks. `_update_technical_indicators(symbol, full=?, tail=N)` — `full=True` recomputes all history (backfills); `tail` controls how many trailing bars get persisted indicator values on incremental runs (pass `new_bars + 1`).
- Implausible closes (>3x vs previous stored close, `MAX_CLOSE_RATIO`) are cross-checked against the *other* provider before rejection (`_close_corroborated`): corroborated moves (crashes, splits/consolidations) are accepted, uncorroborated ones rejected, and both raise a `type="system"` in-app Notification. Corroboration applies to both single-bar and bulk-save paths.
- **First-ingest unit anchor** (`_anchor_new_series_units`, called by `_bulk_save_stock_prices` whenever there is no stored bar before the batch - first ingest AND `trust_units` repairs): jse_units' "latest stretch is cents" assumption fails on a series served ENTIRELY in Rand with min >= ~R1 (new listings, short `get_latest_bars` frames) - it lands 100x low and `_unit_factor` then self-perpetuates the wrong scale against correct incoming bars. The fix compares the newest converted close to `YFinanceCollector.get_meta_price_rand` (meta `regularMarketPrice`, ZAc/ZAR -> Rand - a different Yahoo field than the history series): a ~100x (50-200x / 0.005-0.02x) disagreement rescales the whole batch and raises "Price unit corrected: SYM"; a smaller mismatch logs only. JSE equities only; a non-numeric/missing anchor skips it.
- JSE dividend amounts may be cents or Rand per ticker on BOTH providers; `update_dividends` rescales amounts >50% of the contemporaneous share price (within 730 days of ex-date) to Rand for Yahoo and Twelve Data alike - the manual add on the Dividends page applies the same check. `_dividend_amount_rand` won't rescale a >50%-of-price amount that FITS the symbol's dividend history (median/10..median*20 - real capital returns/pre-delisting payouts exist), and the median check needs ~90x (was 50x) plus a /100 result within 10x of the median - a genuine 50-90x special stays raw (that's the documented ambiguous band; it cannot be decided safely). Dividend dedup is per (calendar day, amount) — a special dividend can share an ex-date with an interim, so the unique index is on all three columns. `update_dividends(symbols, freshness_days=7)` skips symbols whose `Stock.last_dividend_fetch` is inside the window (stamped even for non-payers - a Stock row is created so the stamp sticks; but NOT stamped when every provider failed cleanly - `_update_dividends_for_symbol` returns None and the symbol lands in `last_failed_dividend_symbols` so a quiet outage is retried, not frozen fresh); the Dividends page button passes `freshness_days=0` to force. `scripts/fix_dividend_amounts.py --apply` already repaired legacy duplicates/cent amounts once; don't re-run it blindly.
- EasyEquities amounts: `_ee_reconcile_units` (`services/easyequities_sync.py`) checks the implied price vs the stored JSE close on JSE-tracked accounts and, on a ~100x gap, keeps EE's values and raises a "Price unit conflict" notification (it no longer rescales EE - see "JSE cents/Rand units") — the parser's currency code is kept on the holding dict (`"currency"`); non-ZAR amounts on JSE accounts are logged and skipped, not trusted. Non-JSE accounts' aggregate values arrive in USD and are converted at `ZAR=X` (`YFinanceCollector.get_usd_zar`, 1h in-process cache) before the Rand-denominated `purchase_price`/`current_price`/totals are computed — when the rate is unavailable the values are left at 0 rather than storing dollars-as-Rand.
- Alert Notification rows are created on every check run regardless of `notification_enabled` (the dashboard page is an in-app channel). With delivery disabled they're stamped `is_sent=True`/`delivery_channel="in-app"` at creation so they never queue as a stale backlog; `send_pending_notifications` only attempts rows <24h old (newest first, attempts capped at 5), so a backlog can't flood Apprise when delivery is re-enabled later. **`create_notification` is flush-only** (since 2026-12-17): it used to `db.commit()`, which persisted whatever else the caller had pending mid-transaction (a half-synced portfolio). Failure-path callers (`_notify_account_locked`/`_unit_conflicts`/`_silent_accounts`, split/deactivation notices, IPO alerts) commit explicitly; in-transaction callers rely on the surrounding commit. `appr.notify` runs on a daemon thread with `NOTIFY_TIMEOUT_SECONDS` (30s) - a hung SMTP socket (smtplib default timeout is None) used to be able to block the whole price+news run forever.
- `get_latest_and_previous_prices` (`services/price_queries.py`) scopes its window CTE to `_PREV_DAY_WINDOW` (10 days) back from each symbol's own latest bar — don't widen it without a reason; a suspended stock must not present a weeks-old close as "yesterday's" (a fake daily move). Symbols suspended longer get no previous-day snapshot. The dashboard "day change" metrics go further: Home's Daily Gain, `_get_jse_change` and Portfolio's "Today's Gain/Loss" only count bars on the newest session in the data (and none when everything is >=5 JSE sessions stale - `utils/market_days.trading_sessions_between` counts JSE weekdays minus SA public holidays; the calendar moved there out of penny_scan).
- **Portfolio page caches** (5 min, `@st.cache_data`): `_holding_price_stats` (370d price scan), `_cached_holding_statuses` (the unindexable 12-phrase SENS ilike OR - was paid up to 3x per render), `_cached_dividend_income` (feeds `update_holding_values`' `incomes=` param - the attribution scans no longer run per widget interaction). Money columns: `style_price_columns(..., currencies=<col>)` renders per-row currency symbols ($1.23 next to R6.10) - the Dividends table uses it so USD dividends stop showing as Rand; `currency_symbol(code)` maps ISO codes (unknown codes print as-is). Watchlist/portfolio add forms apply the cents-vs-Rand guard (entered price >20x latest close -> /100, named in the flash) - keep every new Rand input labelled "(R)".
- Portfolio value history: `portfolio_snapshots` holds one row per portfolio per SAST day (unique), upserted by `services/portfolio_valuation.update_portfolio_totals` - called by the Portfolio page and, via `revalue_portfolio`, after every updater price run, so the series fills in even when the dashboard isn't opened. Revaluation lives in that Streamlit-free module; the page's `_update_holding_values` is a thin wrapper passing its cached price lookup.
- **Net worth** (`services/net_worth.py`): JSE + crypto + bullion. Shared by Home's Net Worth metric (cached 5 min) and the updater: after every price run `_snapshot_portfolio` syncs Luno + EasyEquities (`_sync_easyequities_if_due`, ~once/day), revalues the portfolio and writes `crypto_value`/`bullion_value` into the day's snapshot (NULL = not measured, never zero - a JSE-only revaluation from the Portfolio page never wipes them). Crypto uses `crypto_price` (Luno bid for Luno rows, CoinGecko otherwise); bullion uses Yahoo `GC=F`/`SI=F` x `ZAR=X` (`YFinanceCollector.get_metal_spots_zar`) so the headless updater never spends GoldAPI's 100/month - matches GoldAPI to ~0.01%. Yahoo-sourced spots are also flushed to `XAU_ZAR`/`XAG_ZAR` day-midnight bars (`_persist_yahoo_metal_spots`) so the stored series stays fresh on days nobody opens the Krugerrands page. Don't use `AV_GOLD`/`AV_SILVER` for valuation: the Alpha Vantage series lag badly (AV_GOLD $2,071 vs spot $3,726 on 2026-11-18). Home values JSE holdings at the latest stored close; the Portfolio page shows EasyEquities' last synced prices - the two differ by intraday moves, by design.
- `_maybe_deactivate_dead_symbol` also deactivates a stock that has NEVER priced once its Stock row is >45 days old (SGP: suspended, R0 on EasyEquities, unknown to Yahoo) - previously it errored every run forever. Deactivation raises a "Stopped tracking SYM" system notification (added 2026-12-17 - the user used to find out only via frozen prices). The Portfolio page names JSE holdings with no bar in 7 days (`_render_unpriced_notice`) so frozen EasyEquities values aren't mistaken for live prices.
- News24's old `Services/Site/Feeds/...` RSS URL returned 404 from 2026-08-07; the working feed is `https://feeds.capi24.com/v1/Search/articles/news24/Business/rss`.
- `_ensure_stock` backfills sector/industry/market_cap/shares/description/website from Yahoo `get_info` once per stock — gated on `details_fetched_at` (stamped on the first successful profile fetch, even a sector-less one; NULL after a failed fetch so transient outages retry). Never call `get_info` in a save path without checking it.
- **Source health** (`services/source_health.py`): every external fetch writes a `updater_runs` heartbeat `source:<key>` (yahoo_prices, yahoo_futures, safex, metals_dev, moneyweb_login, moneyweb_sens, easyequities, luno, `rss:<host>` per feed) via `record_source` (commits; best-effort; call after the caller's commit). Settings > "Data source health" lists them (`source_statuses`: 3 grouped queries - latest-failure detail via a grouped join, first-failure-after-last-success via an outer-joined MIN(); a per-source lookup used to cost ~50 queries per render); `check_source_health` (end of each price+news run) raises a "Data source failing: ..." system notification when a source has failed every attempt for 48h+ (dedup 20h = daily reminder) and prunes rows >30d. Silence is not failure - an unfetched source never alerts. New sources: add a `SOURCES` label and a `record_source` call in the fetch function.
- One-time data repairs in `init_db.py` are gated on `schema_meta` keys (e.g. `normalize_bar_timestamps_v1`) — checked via a PK lookup so they don't scan the table on every dashboard/daemon startup. New repair passes should add their own key, not re-run unconditionally.
- RSI/ATR use Wilder smoothing (`ewm(alpha=1/n)`). All stored history was recomputed (`full=True`) on 2026-11-18, so it is uniformly Wilder. Commodity snapshot series (`AV_*`, `XAU_*`) are close-only, so high/low indicators (ADX etc.) log a calculation error for them - expected.
- USD-account portfolio holdings (`is_jse_tracked_account` == False) are never priced/valued from JSE bars — `_update_holding_values` and Home's metrics only apply stored JSE closes to JSE-tracked accounts; EE-synced USD values pass through untouched. Holdings priced from `account_type` appear in Rand totals everywhere.
- `PortfolioHolding.account_type == "Manual"` marks dashboard-added holdings — EasyEquities reconciliation deletes any holding under an EE-reported account type that EE stops reporting, so manual rows must never carry a real EE account name or the next sync deletes them.
- Realized P&L lives in `portfolio_transactions` (`PortfolioTransaction`, written by `services/transactions.record_transaction`/`record_sale`): buys are logged by `_add_holding` and by EE sync when a position first appears; sells by `_remove_holding` and by EE reconciliation when a position disappears (exit price = last EE price). Rows are flush-only inside the caller's commit. The Portfolio page's "Transaction history & realized P&L" expander renders it; `transacted_at` is sync/write time — the real trade date isn't exposed by EE.
- When a JSE price lookup finds no stored bar, holdings keep their last-known (EE-synced) values — never null fields on a missing fetch.
- The updater writes a heartbeat row to the `updater_runs` table on every job completion (`_record_run`). The dashboard's `render_updater_status_banner` (rendered via `render_last_fetch_caption` on data pages + directly on Home/Notifications) warns when the last `price_news_update` run failed or is >20h old.
- The Twelve Data daily counter is shared across processes via `data/.twelve_data_usage`; `format_twelve_data_quota()` (utils.py) renders it as `Twelve Data today: N/800` inside `render_market_data_refresh_control` captions.
- **EasyEquities login moved to OIDC** (2026-11-30): `easy-equities-client`'s `client.login()` posts to the retired `{platform}/Account/SignIn` (it just redisplays a `UserIdentifier` form - bogus and real creds both get a bare 200, so failures surface as a generic "Login failed"). The package is still used for `_switch_account`, the valuations JSON and `accounts.parsers` (amount/currency strings); `client.login()` is retired, and since EE's 2026-12-18 page redesign so are `client.accounts.list()/holdings()` (see "EasyEquities page redesign" below). `EasyEquitiesCollector._platform_login` runs the real browser flow on `client.session` instead: `GET {base}/` -> `identity.openeasy.io/Account/Login` (`#loginForm`, fields incl. `Username`, `__RequestVerificationToken`, `IsUsernameProvided`) -> POST with `IsUsernameProvided=true` + `button=login` (the "Continue"/"Log in" two-step is client-side only; the `/Passkey/CheckUsername` AJAX pre-step is optional) -> 302 -> `/connect/authorize/callback` -> optional auto-submit form -> verified via `GET /AccountOverview` not redirecting. Rejected creds re-render with validation text -> `AuthError` (never retried - lockout risk). A failed dashboard sync now backs off 15 min (`ee_sync_cooldown_until` session key) so a broken login isn't hammered per page load; manual Refresh still forces a try. Update 2026-12-17: the identity page ("Log in | EasyID") now offers passkey (WebAuthn via `fidoLogin.js`) alongside password login; its "Continue" step POSTs JSON `{username}` to `/Passkey/CheckUsername` before the password is ever sent, and `_platform_login` does the same - `accountLocked: true` fails fast as AuthError without a password POST. "Unable to authenticate. Please check your email or try again later" is the **account-locked** message (a bogus username returns `{"hasPasskey":false}` with no lock flag): it means EE locked/flagged the account and emailed the user - the fix is user-side (unlock link in the email / log in manually / reset password), not a code or URL change. Seen failing this way since 2026-12-03. `accountLocked` raises `AccountLockedError` (an `AuthError`) and sets `collector.account_locked` - the lock text is also caught in the password POST's re-rendered validation errors (once a passkey exists on the account CheckUsername stops reporting `accountLocked` and serves WebAuthn options instead, while password auth stays rejected - seen 2026-12-17): the Portfolio page renders `EE_ACCOUNT_LOCKED_MESSAGE` (unlock instructions, not "check your credentials") in place of the sync-failure warning, and `sync_portfolio_from_easyequities` raises a deduped "EasyEquities account locked" system notification so the headless path surfaces it too.
- **MoneyWeb price feed** (`MoneywebCollector.get_price_series`/`get_latest_price`): `cache.moneyweb.co.za/mny-graphs.php` is the anonymous AJAX behind Moneyweb's own charts (like the movers feed - no login). `graphType`/instrument `type`: `"share"` for equities, `"fund"` for ETFs/unit trusts; a wrong type returns an empty series, so `get_latest_price` tries the declared type then the other. Share points end at the last trade; fund points are once-daily NAVs that can lag a trading day. Used by the Portfolio page's `_render_moneyweb_fallback` (5-min `_cached_moneyweb_prices`, one fetch per symbol): when the EasyEquities sync fails, a temporary MoneyWeb-priced valuation renders beneath the "sync failed" warning - stock names matching `\bETF\b|Exchange Traded` are queried as funds.
- **Manual-login cookie harvest** (added 2026-12-17): `scripts/ee_manual_login.py` launches a persistent-profile browser (Edge/Chrome channel - bundled Chromium can't do Windows Hello passkeys), waits for a manual sign-in, then writes `data/ee_cookies.json`. `EasyEquitiesCollector._apply_saved_session` seeds those cookies into `client.session` and probes `/AccountOverview`. **The password flow is disabled** - `_login` only accepts the harvested session (`_platform_login` is retained but uncalled): EasyID rejects the password outright on a locked account and every POST risks extending the lockout. A failed login sets `collector.manual_login_required` (`saved_session_expired` distinguishes "no file" from "expired") - `last_error` and the "EasyEquities sign-in required" system notification/Portfolio prompt all point at re-running the script. Cookies are a live session - they stay under `data/` (gitignored + dockerignored), never in the repo or image. Keep the script's window open until it prints "Signed in": the platform cookies are session cookies, gone once the browser closes (the first run on 2026-12-18 saved nothing that way). Signing in to EE in your everyday browser does NOT help - the app only sees `data/ee_cookies.json`. Playwright is not in requirements.txt (`pip install playwright`; it drives the installed Edge/Chrome, no `playwright install`). Sanity check after a harvest: `scripts/sync_easyequities.py` should print "Synced N holding(s)".
- **EasyEquities page redesign (2026-12-18):** `easy-equities-client`'s scrapers no longer match the platform - `accounts.list()` asserts the old "My Investments" (now "My investments") and finds no `#trust-account-types`; `accounts.holdings()` finds no `.holding-inner-container` rows (0 holdings, silently). `collectors/easyequities_pages.py` parses the new markup (`button.ep-account-tile[data-id][data-tradingcurrencyid]`; `tr.ep-ao-hold__row` with three `td.ep-ao-hold__value` cells = purchase value / current value / current price; contract code from `?ContractCode=` links or the logo file name; shares = "Shares" + "Fractional share rights (FSRs)" `dt/dd` on `[data-ep-ao-detail-url]`, one request per holding). `EasyEquitiesCollector._accounts`/`_account_holdings` use them, falling back to the library on the old layout; a missing share count fails the account (a 0 would read as a sale) and a bounce to EasyID raises AuthError (session expired). The library is still used for `_switch_account`, the valuations JSON and the amount parser. Account names now come back as "EasyEquities ZAR" - `_normalize_account_type` already strips the prefix. Funds-to-invest searches keywords in priority order over the whole valuations payload and skips interest/fee/VAT lines - "Total Interest on Free Cash" (R74) used to shadow "Your Funds to Invest" (R671). `ee_manual_login.py` detects sign-in from the window's own URL (the OIDC form_post only completes in a real page, so the old request probe never saw a signed-in 200 and nothing was saved) and tolerates the window being closed.
- **EE session renewal + faster sync (2026-12-18, round 6):** harvested cookies' *platform* session lapses after ~30 min idle (saved 00:07, dead by 00:40), but the EasyID session behind it lives on. `EasyEquitiesCollector._silent_renew` follows the redirect to `identity.openeasy.io/connect/authorize`; while EasyID is alive that returns an auto-submit `form_post` (code/state/session_state) which it POSTs back to the platform - exactly what a browser does. It sends no credentials, only POSTs to `https://platform.easyequities.io`, gives up on a `#loginForm` (EasyID itself expired -> "sign-in required"), and writes the rotated cookies back to `data/ee_cookies.json`. Used by `_apply_saved_session` and mid-sync by `_fetch_page`. EasyID's own session lifetime is not yet known - `collectors/ee_session.py` records it in `data/ee_session_meta.json` (gitignored; `signed_in_at` written by the script, `last_ok_at`/`last_renewed_at` by the collector, `expired_at` + `lifetimes_hours` when EasyID signs out - measured to the last successful use, so a lower bound). Settings > "EasyEquities sign-in" shows it and the sign-in-required notification quotes recent lifetimes. Tests are kept off the live file by an autouse conftest fixture. If lifetimes turn out short, a periodic keep-alive renew is the next step. **Share-count reuse:** the sync sets `collector.known_positions` {(account_type, symbol): (qty, cost)}; `_reusable_shares` skips the per-holding detail request when EE's purchase value equals the stored cost to the cent (every buy/sell changes it) and value/price implies the stored count within 1% + half-a-cent price rounding (catches splits, which keep cost; ORN's 20x is far outside). Excluded accounts (Demo ZAR) aren't fetched. Sync: ~57 requests/35s -> ~16 requests/9s (40 of 43 counts reused).
- **EE misread-column guards (2026-12-18, round 7):** `parse_holdings` locates purchase value / current value / current price by the table's header text (`_HOLDING_COLUMNS`), not cell position - a reordered table still parses right, a renamed/duplicated header raises `HoldingsLayoutError` (position fallback only when there's no `<thead>`). After share counts are known, `_check_holding_consistent` refuses the account when current value != shares x price beyond 1% + half-a-cent price rounding (live max gap over 43 holdings: 0.0034%; skipped when sub-cent rounding makes the price meaningless; a non-zero value at a zero price is refused). A swap is only undetectable when purchase and current value are within ~1% - then harmless.
- **Portfolio page EE prices vs real trades:** right after a sync the page used to show EE's prices until the updater's next revaluation - EE lags thin shares by days (RNG: EE R2.84, a 2,400-share trade at R2.11, Moneyweb agreeing). `portfolio_valuation.stale_ee_priced` returns JSE holdings whose latest stored bar is from the last session or today, had volume (a real trade), and differs >10% from the synced price; the page reprices those from the stored close and captions them. The page auto-syncs only when the last sync is >4h old (`EE_PAGE_AUTO_SYNC_AGE`, was CACHE_TTL_SECONDS = 1h); Refresh always syncs. The "Value over time" net-worth line carries forward the last measured crypto/bullion (`_net_worth_series`) - NULL used to be summed as 0, drawing a dip the size of the crypto holdings whenever the page wrote a JSE-only snapshot.
- `run_updater.py --price-news|--full|--logon|--backup|--ipo|--sens|--splits|--normalize-closes` exits non-zero when a run fails — Task Scheduler will show failure. `--splits` applies Yahoo stock splits to held symbols (`services/corporate_actions.apply_recent_splits`): quantity x ratio / purchase_price ÷ ratio, idempotent via a logged `split` transaction row, also runs inside Sunday's weekly cleanup over the last ~10 days. The `since` window is inclusive (a boundary-date split is applied then deduped) - an exclusive `<=` once stranded a boundary split forever after a missed run. **Only `account_type == "Manual"` holdings are rescaled** - EE accounts already report the post-split count, so rescaling them here double-applied (the next sync then logged a fabricated sell + realized gain). Future ex-dates (announced, not yet ex) are skipped.
- Cross-process job lock (`app/services/process_lock.py`, msvcrt/fcntl on `data/.updater.lock`) is taken **per job, not per process** - price+news, historical, IPO scan, weekly cleanup, backups, SENS, splits (`@_with_process_lock` in updater.py) and the dashboard's Refresh Prices button. A process-life lock (an earlier draft) made the always-on daemon lock out the `--logon` unlock refresh and manual `--full` runs all session. Re-entrant per owning thread (`_owner`/`_gate`) - the scheduler runs different jobs on different threads and they must NOT share the depth counter; non-owner threads wait up to `timeout` then fail. Acquire/release are try/finally-guarded: an exception in `mkdir`/`open` or a closed file handle frees `_gate` instead of starving every future job forever (fixed 2026-11-23). Daemon jobs wait up to 10 min for another job, one-shots up to 30 min then exit 1; `--logon` never waits (skips, exit 0 - the other process is refreshing anyway); the dashboard waits 5s then says the updater is mid-fetch. Per-machine - can't stop a daemon on another host sharing one Postgres. Tests point `process_lock.JOB_LOCK` at a temp file (autouse fixture in conftest).
- IPO scan statuses: `announced` -> `listed` (bars only from the announcement day on) / `existing` (ticker already traded before the announcement - a listed company's capital raise; no alerts) / `expired` (no listing within 180 days; no longer probed). "Private placement" is neither an include nor an exclude phrase - IPOs are often done by way of one; the already-trading check handles listed companies.
- Transaction log: EE sync logs quantity changes (top-up = buy of the delta at the lot cost implied by EE's average cost; reduction = partial sell at EE's price), pairs a position vanishing from one account and appearing in another as `xfer_out`/`xfer_in` (no P&L), and only reconciles accounts that reported at least one holding (an account seen with only zero-share rows keeps its holdings + raises a system notification). `backfill_opening_buys_v1` (schema_meta) gave pre-existing holdings an opening buy. Manual Remove asks "Sold it" (price/date) vs "Entered by mistake" (deletes the holding's manual buys, no sale); single transactions can be deleted from the history expander. Realized P&L is labelled approximate (average cost, EE events dated at sync time).
- The daemon checks market-data freshness every 60s and runs a catch-up update when stored data missed a full trading session (covers jobs misfired while the machine slept — APScheduler drops those past `misfire_grace_time`). Catch-up retries no more than once per 30min and can't overlap a scheduled run (`_job_lock`). Since 2026-12-17 the check is **per-symbol** (`_catch_up_if_stale`): a single fresh symbol used to mask a partially-failed run - the rest stayed stale until the next slot. Since 2026-12-18 staleness is counted in **missed JSE trading sessions** (`trading_sessions_between` vs the last expected session - today's session only counts after `CATCH_UP_SESSION_READY` = 09:30 SAST), not wall-clock age: the old 4h rule ran catch-ups every ~4.5h all night and all weekend. A catch-up fires when any priced symbol missed >=1 session, UNLESS every stale symbol missed >`CATCH_UP_MAX_MISSED_SESSIONS` (5) - a dead feed or multi-day outage a 30-min retry can't fix. The same session logic suppresses the dashboard's ">20h since last run" banner on weekends/holidays. Symbols with no bars at all drive nothing (a never-pricing bad ticker used to fire catch-ups forever too).
- The 18:00 historical job also misfires whenever the machine sleeps through 18:00 - before 2026-11-18 it had silently not run for 6 days (no history, dividends or dead-symbol deactivation). `_historical_catch_up_if_due()` in the same 60s loop runs it when no *successful* `daily_historical` heartbeat is newer than 26h (retry at most hourly); `_historical_lock` stops cron and catch-up overlapping.
- APScheduler's own logging (misfires, job errors) is routed into `updater.log` via a stdlib→loguru handler in `setup()`.

## Dashboard conventions

- `st.rerun()` discards messages rendered in the same run - set a `session_state` flash tuple `("success"|"warning"|"info"|"error", message)` before the rerun and pop it at the top of the page on the next run (pattern in `dividends.py`).
- Destructive actions use a two-step confirm: first click stores a `*_pending` tuple in session_state and renders a warning with "Yes, ..."/"Cancel" buttons (pattern in `watchlist.py` `_render_*` remove sections).
- `st.dataframe` cells must be numeric (with `st.column_config.NumberColumn` formats) for sorting to work — never pre-format "R x" into strings. Per-share price columns use `style_price_columns(styler, df, reference, price_cols=, signed_cols=)` (utils.py): decimals per ROW on a pandas Styler - 2 for rows whose reference price is R1+, up to 4 with trailing zeros trimmed below R1 (R 0.0085, R 0.62) - and leave `format` OFF those NumberColumns so Streamlit shows the Styler text (it only does when `format` is unset; values stay numeric and sortable). `price_column_format` is column-wide (one penny stock put every row on R 210.3800) - no page uses it any more.
- `render_symbol_search` only calls Yahoo once the query is 3+ chars — keep the gate; every keystroke is a new cache key = a live request.
- Adding/reactivating a stock must `_get_active_stocks.clear()` (from `app.dashboard.company`) so the Company View selector doesn't wait out its 5-min cache.

- Bullion products on the Krugerrands page are valued by `fine_oz_per_unit` from `PRODUCT_CATALOG` (fine troy ounces per item) — value = fine_oz x metal spot/oz, which prices 22k coins, .9999 gold bars and .999 silver uniformly. Holdings are stored in `krugerrand_holdings` with the fine-oz content denormalised, so catalogue edits never corrupt recorded purchases.
- Crypto holdings (`crypto_holdings` table) are keyed by **CoinGecko id** (`coin_id`, e.g. "bitcoin"), not ticker — `symbol` is display-only. `CoinGeckoCollector` needs no API key (public tier, ~30 req/min); the page caches market data 60s and search results 1h. Prices are ZAR via `vs_currency=zar`.
- **Luno sync** (`collectors/luno.py`, `services/luno_sync.py`): `crypto_holdings.source == "luno"` rows mirror Luno balances - one row per held asset (dust < 1e-8 ignored), quantity owned by the sync, rows deleted when Luno reports a zero/absent balance; a failed balance call returns None and changes nothing. Cost basis is derived from Luno transaction history (`/accounts/{id}/transactions`, needs the key's view-transactions permission) on every sync: wallet coins use average cost of coins still held (`wallet_cost` - ZAR buys add cost, sells/sends release it pro rata, fees don't); a bundle's cost is net Rand invested across ALL its accounts incl. emptied ones (`bundle_invested` - rebalances/tracking fees are TRANSFERs, not money in). Rand amounts parse from descriptions (`for R 1,000.00`, NBSP-separated) with Luno's `Approximate value` as fallback. `cost_source` is "luno" or "manual" - a manual entry is never overwritten; the page's "Use Luno history instead" clears it. A history failure keeps existing costs and surfaces `cost_error`. The bundle's Luno name (e.g. "LLC bundle", from "as part of ...") is stored as `CryptoBundle.label`. Luno rows are valued at Luno's ZAR **bid**, not last trade - thin pairs have stale last trades (DOTZAR: last R3, bid R12, zero 24h volume). Luno calls Bitcoin `XBT`; `LUNO_ASSETS` maps asset -> display symbol + CoinGecko id (for 24h change). Credentials `LUNO_API_KEY_ID`/`LUNO_API_SECRET` match the luno-mcp server's names. The page auto-syncs when the last sync is >15 min old (once per session), plus a manual button. The app calls the REST API directly - the MCP server is for AI clients, not the app. **Bundles:** Luno reports coins inside a Luno Bundle as separate `account_type == "BUNDLE"` accounts (wallets are `TRANSACTIONAL`); the sync keys rows by (coin, bundle) so wallet XRP and bundle XRP stay apart, and stores bundle coins with `bundle = "Luno Bundle"` (the API has no bundle product name). A bundle counts as ONE holding in the totals; its user-entered total cost is on `crypto_bundles` (`CryptoBundle`) and survives syncs. Assets with no ZAR pair (BNB) are priced via `XXXUSDT bid x USDTZAR bid`, then CoinGecko as a last resort.

## Dashboard/UI conventions

- **Navigation:** pages are `st.navigation` entries in `_PAGES` (`app/dashboard/home.py`) - `(title, icon, url_path, renderer(db))`, so each page has its own URL (`/portfolio`, `/settings`, ...). Icons must be real emoji: Streamlit rejects symbols like `₿` and the whole app fails to start. Add a page with one `_PAGES` line (lazy-imported via `_lazy(module, function)`) plus a `PAGE_DATA_SOURCES` entry.
- **Prices:** per-share Rand prices go through `format_price()` (text) or `style_price_columns()` (tables) in `utils.py` - 4 decimals below R1, so penny stocks like EEL (R0.03) or a R0.0085 price don't render as R0.01. Totals/values stay at 2 decimals.
- **Row colours:** `style_gain_loss_row` sets an explicit dark text colour with its pastel backgrounds; without it dark mode renders white text on pale green. It reads the visible `"Gain/Loss"` column (the `_gain_loss` helper column was removed) — callers that let the user hide that column pass the value explicitly (see `portfolio.py`).
- **Tables:** keep numbers numeric (format via `column_config`, not f-strings) so they sort by value and export cleanly; `render_csv_download(df, name, key)` adds the CSV button and drops `_`-prefixed helper columns.
- **Adding a stock:** use `render_symbol_search(db, key)` - stored stocks plus Yahoo's JSE listings (`YFinanceCollector.search_jse`, filtered to exchange `JNB`), so users can type a company name; an exact typed ticker still works.
- **Settings page** (`settings_status.py`) is read-only: it shows which `.env` values are set (never the values), updater heartbeats, backups and data sources, and can send a test notification. It never writes `.env`.

- **Post-rerun flash:** `st.success()`/`st.warning()` called immediately before `st.rerun()` is never seen. Store `("success"|"warning"|"info", message)` in `st.session_state` before the rerun and pop/render it near the top of the form on the next run (`watchlist_add_flash`, `portfolio_add_flash`, `dividends_fetch_flash` are the existing examples).
- **Refresh control:** pages use the shared `render_market_data_refresh_control(db, key=..., symbols=..., include_news=...)` — blocking spinner + result feedback + quota caption. Don't reintroduce fire-and-forget thread refreshes (the old Home one gave no feedback).
- **Notification types** shown by `_TYPE_ICONS` in `app/dashboard/notifications.py`: `price`, `technical`, `news`, `dividend`, `portfolio`, `ipo`, `system`. New alert types need an icon entry or they render iconless.
- **Failure vs empty:** helpers that fetch remote data should return a distinguishable error (None/flag/message), not an empty list — pages show "fetch failed" warnings only on real failures and honest "no data" info otherwise (`_get_daily_movers`, `_scan_penny_stocks` are the pattern).
- **Portfolio "Action" column** (`_holding_action` + `_holding_price_stats` in `portfolio.py`): rule-based Sell/Trim/Buy/Hold per holding — watchlist stop→"Sell — stop hit", watchlist target + profit→"Trim — target hit", loser >15% down in a downtrend→"Sell — still falling", loser turning (above SMA-20 + positive 3m momentum)→"Buy — recovering", winner in uptrend→"Buy — uptrend", JSE holding with no stored prices→"Sell — no prices", non-JSE→"—". Stats come from one grouped `StockPrice` query (370d); a loss alone is never a sell signal.
- Watchlist alert preferences (`notify_price_increase`/`_decrease`/`price_change_threshold`/`notify_news`) are set in the Watchlist Add/Edit forms. `notify_news` is consumed by `NotificationService.check_news_alerts` — every subscribed symbol matched in a headline (via `scrapers/news.match_symbols`, whole-word) gets its own `type="news"` alert (scans ALL articles created within `ALERT_DEDUP_WINDOW`, not just the single stored `stock_symbol`, so a two-share headline alerts both subscribers; dedup per (type,title,symbol)).
