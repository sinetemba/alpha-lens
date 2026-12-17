from app.models.base import Base, engine, SessionLocal
from app.models import Stock, StockPrice, PortfolioHolding, SchemaMeta
from app.config.settings import settings
import os


def create_tables():
    """Create all database tables."""
    # Ensure data directory exists
    db_path = settings.database_path
    if db_path.startswith("./") or db_path.startswith(".\\"):
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
    
    Base.metadata.create_all(bind=engine)
    print("Database tables created successfully.")


def drop_tables():
    """Drop all database tables."""
    Base.metadata.drop_all(bind=engine)
    print("Database tables dropped successfully.")


def _migrate_schema():
    """Apply lightweight schema migrations for existing databases.

    SQLAlchemy ``create_all`` only creates *new* tables; it will not add
    columns to tables that already exist. Rather than a hand-maintained
    ALTER list (which drifted - several model columns were never migrated,
    breaking old databases with OperationalError: no such column), this
    diffs every mapped table against the live schema and ADDs the missing
    columns generically.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    compiler = engine.dialect.ddl_compiler(engine.dialect, None)

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_columns = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_columns:
                continue
            spec = compiler.get_column_specification(column)
            # A NOT NULL column with no server default can't be added to a
            # non-empty table - leave it NULL-capable (same outcome the old
            # hand-written migrations produced).
            if column.server_default is None:
                spec = spec.replace(" NOT NULL", "")
            try:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {spec}"))
                print(f"Migration: added '{column.name}' column to {table.name}.")
            except Exception as e:
                # A concurrent process applied the same migration between our
                # inspect() and this statement (dashboard + daemon + one-shot
                # all call init_database on startup; JOB_LOCK only serialises
                # same-machine writers). A genuinely failed ALTER surfaces
                # loudly as missing-column errors on the first real query.
                print(
                    f"Migration: could not add '{column.name}' to {table.name} "
                    f"(probably applied by a concurrent process): {e}"
                )

    # Data backfills the column diff can't express: fetched_at predates the
    # generic migrator and rows written before it exist have NULL.
    if "stock_prices" in existing_tables:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE stock_prices SET fetched_at = COALESCE(created_at, timestamp) "
                "WHERE fetched_at IS NULL"
            ))

    _enforce_unique_indexes(inspector)
    _ensure_plain_indexes(inspector)


def _enforce_unique_indexes(inspector):
    """Deduplicate rows and enforce unique indexes that protect against
    concurrent writers (dashboard scheduler + headless updater).

    ``create_all`` never alters existing tables, so indexes added to the
    models must be created here for databases that already exist.
    """
    from sqlalchemy import text

    table_names = inspector.get_table_names()

    # (table, index name, columns, soft-delete flag column or None).
    # Soft targets dedupe by deactivating older rows instead of deleting
    # them, and produce a partial unique index - used where inactive rows
    # are kept for history (watchlist soft-delete).
    targets = [
        ("stock_prices", "ix_stock_prices_symbol_timestamp", "symbol, timestamp", None),
        ("dividends", "ix_dividends_symbol_ex_date", "symbol, ex_dividend_date, amount", None),
        ("portfolio_snapshots", "uq_portfolio_snapshots_portfolio_date", "portfolio_id, snapshot_date", None),
        ("watchlist_items", "ix_watchlist_items_active_symbol", "symbol", "is_active"),
        # Luno sync upserts from two concurrent writers (updater + page); a
        # duplicate row is invisible to its dedup map and double-counted.
        ("crypto_holdings", "ix_crypto_holdings_source_coin_bundle",
         "coin_id, source, COALESCE(bundle, '')", None),
        # EE sync + manual adds are check-then-insert and run from page
        # renders AND the headless sync script.
        ("portfolio_holdings", "uq_portfolio_holdings_portfolio_symbol_account",
         "portfolio_id, symbol, account_type", None),
        # Exactly one Portfolio row ever: the constant key (id*0 == 0 for
        # every row) makes a second insert collide. The dedupe keeps the
        # most complete row should two ever co-exist.
        ("portfolios", "uq_portfolios_singleton", "(id * 0)", None),
    ]

    for table, index_name, columns, soft_flag in targets:
        if table not in table_names:
            continue
        indexes = {ix["name"]: ix for ix in inspector.get_indexes(table)}
        existing = indexes.get(index_name)
        # Skip when ANY unique index (including a named UNIQUE constraint,
        # which inspectors may report under a generated name) already covers
        # exactly these columns.
        # Split on top-level commas only - expressions like
        # COALESCE(bundle, '') contain their own commas.
        wanted, depth, current = [], 0, ""
        for ch in columns:
            if ch == "," and depth == 0:
                wanted.append(current.strip())
                current = ""
                continue
            depth += (ch == "(") - (ch == ")")
            current += ch
        wanted.append(current.strip())
        if "(" in columns:
            # Expression index (e.g. COALESCE for nullable keys) - its
            # column_names won't match a plain list, so gate on the name.
            if existing and existing.get("unique"):
                continue
        elif any(
            ix.get("unique") and (ix.get("column_names") or []) == wanted
            for ix in indexes.values()
        ):
            continue

        try:
            with engine.begin() as conn:
                if soft_flag:
                    # Deactivate all but the newest active row per key; the
                    # partial index then enforces one active row per symbol.
                    conn.execute(text(
                        f"UPDATE {table} SET {soft_flag} = FALSE WHERE {soft_flag} AND id NOT IN ("
                        f"SELECT MAX(id) FROM {table} WHERE {soft_flag} GROUP BY {columns})"
                    ))
                else:
                    # Keep the most COMPLETE row per key group (most non-null
                    # fields, newest id on ties) - MAX(id) alone could keep an
                    # adjusted_close=0 placeholder over a full bar. Rows with
                    # NULL key columns are left alone: they can't collide under
                    # a unique index (NULLs compare distinct).
                    all_columns = [c["name"] for c in inspector.get_columns(table)]
                    score = " + ".join(
                        f"CASE WHEN {c} IS NOT NULL THEN 1 ELSE 0 END"
                        for c in all_columns if c != "id"
                    )
                    # Only plain columns get a NULL check - expressions like
                    # COALESCE(bundle, '') are never NULL and can't be split at
                    # their inner comma.
                    non_null_keys = " AND ".join(
                        f"{c} IS NOT NULL" for c in wanted if "(" not in c
                    ) or "TRUE"
                    conn.execute(text(
                        f"DELETE FROM {table} WHERE {non_null_keys} AND id NOT IN ("
                        f"SELECT id FROM ("
                        f"  SELECT id, ROW_NUMBER() OVER ("
                        f"    PARTITION BY {columns} ORDER BY ({score}) DESC, id DESC"
                        f"  ) AS rn FROM {table} WHERE {non_null_keys}"
                        f") ranked WHERE rn = 1)"
                    ))
                if existing:
                    conn.execute(text(f"DROP INDEX {index_name}"))
                conn.execute(text(
                    f"CREATE UNIQUE INDEX {index_name} ON {table} ({columns})"
                    + (f" WHERE {soft_flag}" if soft_flag else "")
                ))
            print(f"Migration: deduplicated {table} and made ({columns}) unique.")
        except Exception as e:
            print(
                f"Migration: could not enforce unique index {index_name} on "
                f"{table} (concurrent migration?): {e}"
            )


def _ensure_plain_indexes(inspector):
    """Create non-unique indexes added to models after the table already exists."""
    from sqlalchemy import text

    table_names = inspector.get_table_names()

    targets = [
        ("stock_prices", "ix_stock_prices_fetched_at", "fetched_at"),
        ("portfolio_holdings", "ix_portfolio_holdings_portfolio_id", "portfolio_id"),
        ("portfolio_holdings", "ix_portfolio_holdings_stock_id", "stock_id"),
        ("watchlist_items", "ix_watchlist_items_is_active", "is_active"),
        ("watchlist_items", "ix_watchlist_items_stock_id", "stock_id"),
        ("dividends", "ix_dividends_stock_id", "stock_id"),
        ("news_articles", "ix_news_articles_created_at", "created_at"),
        ("notifications", "ix_notifications_is_read_created", "is_read, created_at"),
        ("notifications", "ix_notifications_is_sent_created", "is_sent, created_at"),
    ]

    for table, index_name, columns in targets:
        if table not in table_names:
            continue
        if index_name in {ix["name"] for ix in inspector.get_indexes(table)}:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"CREATE INDEX {index_name} ON {table} ({columns})"
                ))
            print(f"Migration: added index {index_name} on {table}({columns}).")
        except Exception as e:
            print(
                f"Migration: could not add index {index_name} on {table} "
                f"(concurrent migration?): {e}"
            )


_NORMALIZE_BARS_KEY = "normalize_bar_timestamps_v1"


def _normalize_bar_timestamps():
    """Collapse non-midnight stock_prices bars to exchange-local midnight.

    Early quote saves stored bars at their fetch time (e.g. 14:32) instead of
    the trading-day midnight used by every other write path. Normalise them so
    the (symbol, timestamp) dedup keeps working; drop any that would collide
    with a real midnight bar for the same day.

    This is a one-time repair: the schema_meta marker short-circuits later
    startups (dashboard AND daemon each call init_database) with a primary-key
    lookup, instead of loading every stock_prices row on every launch.
    """
    from datetime import time as dt_time
    from sqlalchemy import func

    db = SessionLocal()
    try:
        if db.get(SchemaMeta, _NORMALIZE_BARS_KEY) is not None:
            return

        # Push the non-midnight filter into SQL (dialect-aware) so the table
        # is not loaded into Python just to find rows needing repair.
        if db.bind.dialect.name == "sqlite":
            non_midnight = func.strftime('%H:%M:%S', StockPrice.timestamp) != '00:00:00'
        else:
            non_midnight = StockPrice.timestamp > func.date_trunc('day', StockPrice.timestamp)

        intraday = db.query(StockPrice).filter(non_midnight).all()
        if not intraday:
            db.add(SchemaMeta(key=_NORMALIZE_BARS_KEY))
            db.commit()
            return

        symbols = {row.symbol for row in intraday}
        midnight_keys = {
            (symbol, ts)
            for symbol, ts in db.query(StockPrice.symbol, StockPrice.timestamp).filter(
                StockPrice.symbol.in_(symbols)
            ).all()
            if ts.time() == dt_time(0, 0)
        }

        deleted = updated = 0
        for row in intraday:
            midnight = row.timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
            if (row.symbol, midnight) in midnight_keys:
                db.delete(row)
                deleted += 1
            else:
                row.timestamp = midnight
                midnight_keys.add((row.symbol, midnight))
                updated += 1
        db.add(SchemaMeta(key=_NORMALIZE_BARS_KEY))
        db.commit()
        print(f"Migration: normalised {updated} intraday bar(s) to midnight, removed {deleted} duplicate(s).")
    except Exception as e:
        db.rollback()
        print(f"Error normalising bar timestamps: {e}")
    finally:
        db.close()


def _backfill_stock_names():
    """Apply known display-name overrides to existing Stock rows.

    External APIs sometimes fail to resolve JSE symbols (e.g. PHP), leaving
    the database with symbol-only names. This backfills any known overrides
    so all pages show "SYMBOL - Company Name" consistently.
    """
    from app.services.data_service import COMPANY_NAME_OVERRIDES

    db = SessionLocal()
    try:
        updated = 0
        for symbol, name in COMPANY_NAME_OVERRIDES.items():
            stock = db.query(Stock).filter(Stock.symbol == symbol).first()
            if stock:
                stock.name = name
                updated += 1
        if updated:
            db.commit()
            print(f"Backfilled {updated} stock name(s).")
    except Exception as e:
        db.rollback()
        print(f"Error backfilling stock names: {e}")
    finally:
        db.close()


def _cleanup_excluded_holdings():
    """Remove previously-synced holdings from excluded EasyEquities accounts (e.g. Demo ZAR)."""
    db = SessionLocal()
    try:
        deleted = db.query(PortfolioHolding).filter(
            PortfolioHolding.account_type == "Demo ZAR"
        ).delete()
        if deleted:
            db.commit()
            print(f"Cleanup: removed {deleted} 'Demo ZAR' holding(s) from the database.")
    except Exception as e:
        db.rollback()
        print(f"Error cleaning up excluded holdings: {e}")
    finally:
        db.close()


_OPENING_BUYS_KEY = "backfill_opening_buys_v1"


def _backfill_opening_buys():
    """One-time: log an opening buy for holdings that predate the transaction
    log, so later sells have a matching buy. Additive only (inserts rows)."""
    from app.services.transactions import backfill_opening_buys

    db = SessionLocal()
    try:
        if db.get(SchemaMeta, _OPENING_BUYS_KEY) is not None:
            return
        added = backfill_opening_buys(db)
        db.add(SchemaMeta(key=_OPENING_BUYS_KEY))
        db.commit()
        if added:
            print(f"Migration: logged opening buys for {added} pre-existing holding(s).")
    except Exception as e:
        db.rollback()
        print(f"Error backfilling opening buys: {e}")
    finally:
        db.close()


_COMMODITY_UNITS_KEY = "commodity_av_units_v1"


def _repair_commodity_units():
    """One-time: drop the unit-mixed AV_* commodity price series.

    The Alpha Vantage backfill used to write USD-per-oz (gold/silver) and
    USD-per-tonne (copper) closes into the same series as Metals.dev's
    ZAR-per-gram snapshots - a ~57x seam no magnitude check can reliably
    separate for gold. The save path now converts to the stored unit, so
    wiping and letting the next refresh re-backfill is the honest repair;
    daily Metals.dev snapshots re-accumulate on their own.
    """
    db = SessionLocal()
    try:
        if db.get(SchemaMeta, _COMMODITY_UNITS_KEY) is not None:
            return
        deleted = db.query(StockPrice).filter(
            StockPrice.symbol.in_(("AV_GOLD", "AV_SILVER", "AV_COPPER"))
        ).delete(synchronize_session=False)
        db.add(SchemaMeta(key=_COMMODITY_UNITS_KEY))
        db.commit()
        if deleted:
            print(
                f"Migration: removed {deleted} unit-mixed AV_* commodity bar(s) - "
                "the next refresh re-backfills them in ZAR/g."
            )
    except Exception as e:
        db.rollback()
        print(f"Error repairing commodity units: {e}")
    finally:
        db.close()


def _seed_default_stocks() -> None:
    """Insert the built-in JSE stock list on a fresh database."""
    db = SessionLocal()
    try:
        existing_stocks = db.query(Stock).count()
        if existing_stocks == 0:
            # Add popular JSE stocks
            default_stocks = [
                {"symbol": "NPN", "name": "Naspers Limited", "sector": "Technology", "industry": "Internet"},
                {"symbol": "CFR", "name": "Clicks Group Limited", "sector": "Consumer", "industry": "Retail"},
                {"symbol": "AGL", "name": "Anglo American Platinum", "sector": "Mining", "industry": "Metals"},
                {"symbol": "SOL", "name": "Sasol Limited", "sector": "Energy", "industry": "Chemicals"},
                {"symbol": "SBK", "name": "Standard Bank Group", "sector": "Financial", "industry": "Banking"},
                {"symbol": "MTN", "name": "MTN Group Limited", "sector": "Telecommunications", "industry": "Mobile"},
                {"symbol": "VOD", "name": "Vodacom Group", "sector": "Telecommunications", "industry": "Mobile"},
                {"symbol": "ABG", "name": "AB InBev (Anheuser-Busch)", "sector": "Consumer", "industry": "Beverages"},
                {"symbol": "BID", "name": "Bid Corporation", "sector": "Consumer", "industry": "Food Service"},
                {"symbol": "RCL", "name": "RCL Foods", "sector": "Consumer", "industry": "Food"},
            ]

            for stock_data in default_stocks:
                stock = Stock(**stock_data)
                db.add(stock)

            db.commit()
            print(f"Added {len(default_stocks)} default JSE stocks to database.")
        else:
            print(f"Database already contains {existing_stocks} stocks.")

    except Exception as e:
        db.rollback()
        print(f"Error adding seed data: {e}")
    finally:
        db.close()


def _init_fingerprint() -> str:
    """Hash of everything init_database() applies.

    Model tables/columns/indexes, this module's source (new repair passes,
    index rules) and the stock-name overrides it backfills. When the stored
    marker matches, every step is already applied and startup can skip the
    job lock - before this, every dashboard/daemon start queued behind the
    10+ minute daily historical job just to re-confirm nothing had changed
    (and timed out: "Database init failed", 2026-12-17).
    """
    import hashlib
    from pathlib import Path
    from app.services.data_service import COMPANY_NAME_OVERRIDES

    digest = hashlib.sha256()
    for table in sorted(Base.metadata.tables.values(), key=lambda t: t.name):
        digest.update(table.name.encode())
        for column in table.columns:
            digest.update(f"{column.name}:{column.type!r}:{column.nullable}".encode())
        for index in sorted(table.indexes, key=lambda i: i.name or ""):
            digest.update(f"{index.name}:{[c.name for c in index.columns]}:{index.unique}".encode())
    digest.update(Path(__file__).read_bytes())
    digest.update(repr(sorted(COMPANY_NAME_OVERRIDES.items())).encode())
    return f"init_{digest.hexdigest()[:24]}"


def _init_already_applied(key: str) -> bool:
    """True when this exact init fingerprint was applied - never raises."""
    db = SessionLocal()
    try:
        return db.get(SchemaMeta, key) is not None
    except Exception:
        # Fresh database (no schema_meta yet) or unreachable - full path.
        return False
    finally:
        db.close()


def _init_complete() -> bool:
    """Every model column exists and every one-time repair is recorded.

    The steps swallow their own errors (a failed repair must not stop
    startup), so the fingerprint is only recorded when they verifiably all
    landed - otherwise the fast path would never retry a failed step.
    """
    from sqlalchemy import inspect
    try:
        inspector = inspect(engine)
        for table in Base.metadata.tables.values():
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            if any(column.name not in existing for column in table.columns):
                return False
        db = SessionLocal()
        try:
            return all(
                db.get(SchemaMeta, key) is not None
                for key in (_NORMALIZE_BARS_KEY, _OPENING_BUYS_KEY, _COMMODITY_UNITS_KEY)
            )
        finally:
            db.close()
    except Exception:
        return False


def _mark_init_applied(key: str) -> None:
    if not _init_complete():
        print("Init steps incomplete - not recording the fingerprint (will retry next start).")
        return
    db = SessionLocal()
    try:
        if db.get(SchemaMeta, key) is None:
            db.add(SchemaMeta(key=key))
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Could not record init fingerprint: {e}")
    finally:
        db.close()


def init_database(lock_timeout: float = 600):
    """Initialize the database with tables and seed data."""
    fingerprint = _init_fingerprint()
    if _init_already_applied(fingerprint):
        # Schema, repairs and seed already applied by this exact code - no
        # DDL to race, so no need to wait for the job lock.
        return
    print("Initializing database...")
    # Serialise the schema migration + one-time repairs under the job lock:
    # the dashboard, daemon and one-shot scripts can all start at once, and
    # raced ALTERs/CREATE INDEXes used to fail startup outright (each DDL
    # statement also tolerates a cross-machine race on shared Postgres).
    # Seeding is inside the lock too - two fresh installs racing the
    # count==0 check would otherwise double-insert or IntegrityError.
    # The wait must outlast a routine job: the daily historical batch holds
    # the lock 10+ min, and logon/unlock reliably lands the dashboard and a
    # --logon one-shot mid-job (120s used to fail both outright).
    from app.services.process_lock import JOB_LOCK
    if JOB_LOCK is not None and not JOB_LOCK.acquire(timeout=lock_timeout):
        # Running repairs unlocked against a live job is worse than not
        # starting: the dashboard shows this error, and a daemon restart is
        # Task Scheduler's job.
        raise RuntimeError(
            f"Timed out ({lock_timeout:.0f}s) waiting for the AlphaLens job lock - another "
            "process is mid-job. Retry in a few minutes."
        )
    try:
        create_tables()
        _migrate_schema()
        _normalize_bar_timestamps()
        _cleanup_excluded_holdings()
        _backfill_stock_names()
        _backfill_opening_buys()
        _repair_commodity_units()
        _seed_default_stocks()
        _mark_init_applied(fingerprint)
    finally:
        if JOB_LOCK is not None:
            JOB_LOCK.release()

    print("Database initialization complete.")


if __name__ == "__main__":
    init_database()
