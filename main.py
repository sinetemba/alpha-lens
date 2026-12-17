"""
AlphaLens - Main Application Entry Point
"""

import sys
import os

# Add the project root to the Python path
sys.path.insert(0, os.path.dirname(__file__))

import streamlit as st
from app.dashboard.home import show_home
from app.database.init_db import init_database
from app.config.settings import settings
from loguru import logger
from app.utils.logging_setup import configure_logging
import app.utils.code_version  # noqa: F401 - fingerprint the code this process loaded

# Must be the first Streamlit command in the script - the cache_resource
# spinner below already counts as one.
st.set_page_config(
    page_title="AlphaLens",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Initialize logging + database on first run only.
# st.cache_resource ensures this body executes once per process: the whole
# script re-executes on every widget interaction (Streamlit's rerun model), so
# logger.add / create_all at module level would add a duplicate log sink and
# fire ~a dozen table-existence checks on every single rerun.
@st.cache_resource(show_spinner=False)
def _configure_logging_once():
    configure_logging(settings.log_file)
    return True


def _schema_fingerprint() -> str:
    """Hash of every model table/column. Streamlit reloads edited model
    modules into the running dashboard, but cache_resource keeps the old
    init result - so a new column (sens_announcements.facts) crashed pages
    with "column does not exist" until a restart. Keying the init on this
    re-runs the migrations exactly when the schema changes."""
    import hashlib
    from app.models import Base
    spec = sorted(f"{t.name}.{c.name}:{c.type}" for t in Base.metadata.tables.values() for c in t.columns)
    return hashlib.sha1("|".join(spec).encode()).hexdigest()


@st.cache_resource(show_spinner="Initializing database...")
def _init_database_once(schema_fingerprint: str):
    # init_database() runs create_all plus the lightweight schema migrations.
    init_database()
    return True


try:
    _configure_logging_once()
    _init_database_once(_schema_fingerprint())
    logger.info("Database initialized successfully")
except Exception as e:
    # Stop before any page renders: every page would otherwise crash later on
    # an unhandled SQLAlchemy error, with no hint that init itself failed.
    logger.error(f"Error initializing database: {e}")
    st.error(
        "Database initialization failed - the app cannot start. "
        f"Error: {e}. Check the log file for details."
    )
    # cache_resource caches the raised exception too, so a transient job-lock
    # timeout would re-raise on every reload until the process restarts. A
    # manual retry clears it once the updater's job has finished.
    if st.button("Retry initialization"):
        _init_database_once.clear()
        st.rerun()
    st.stop()

# Background data fetching is handled entirely by the headless updater
# (scripts/run_updater.py via Windows Task Scheduler) - see AGENTS.md. The
# dashboard itself never schedules background jobs; it only reads from the
# database and offers a manual "Refresh Prices" button on the Home page.

# Run the dashboard
if __name__ == "__main__":
    try:
        show_home()
    except Exception as e:
        logger.error(f"Error running dashboard: {e}")
        raise
