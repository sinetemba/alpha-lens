"""Review round 5 (2026-12-17): init fast path, notification grouping,
stale-code detection, Home data-health helpers."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.database import init_db
from app.dashboard.notifications import _group_repeats
from app.utils import code_version


def _n(id_, title, symbol=None, type_="system", days_ago=0):
    return SimpleNamespace(id=id_, title=title, stock_symbol=symbol, type=type_,
                           created_at=datetime(2026, 12, 17) - timedelta(days=days_ago))


def test_group_repeats_collapses_same_alert_keeping_newest_first():
    rows = [
        _n(5, "EasyEquities account locked"),
        _n(4, "Suspicious price rejected: ORN", "ORN", days_ago=1),
        _n(3, "EasyEquities account locked", days_ago=2),
        _n(2, "Suspicious price rejected: ORN", "ORN", days_ago=3),
        _n(1, "Suspicious price rejected: KBO", "KBO", days_ago=4),
    ]
    groups = _group_repeats(rows)
    assert [(head.id, [o.id for o in older]) for head, older in groups] == [
        (5, [3]), (4, [2]), (1, []),
    ]


def test_group_repeats_keeps_types_apart():
    rows = [_n(2, "Same", "X", type_="price"), _n(1, "Same", "X", type_="technical")]
    assert len(_group_repeats(rows)) == 2


def test_init_database_fast_path_skips_the_job_lock(monkeypatch):
    """With the fingerprint recorded, startup must not wait on the job lock
    (the 10+ min historical job made dashboard + daemon startups time out)."""
    calls = []
    lock = SimpleNamespace(acquire=lambda timeout: calls.append("acquire") or True,
                           release=lambda: calls.append("release"))
    monkeypatch.setattr("app.services.process_lock.JOB_LOCK", lock)
    monkeypatch.setattr(init_db, "_init_already_applied", lambda key: True)
    monkeypatch.setattr(init_db, "create_tables", lambda: calls.append("create"))
    init_db.init_database(lock_timeout=0)
    assert calls == []


def test_init_fingerprint_not_recorded_when_a_step_failed(monkeypatch):
    marked = []
    monkeypatch.setattr(init_db, "_init_complete", lambda: False)
    monkeypatch.setattr(init_db, "SessionLocal", lambda: marked.append("session"))
    init_db._mark_init_applied("init_x")
    assert marked == []


def test_init_fingerprint_is_stable():
    assert init_db._init_fingerprint() == init_db._init_fingerprint()


def test_code_change_detection(monkeypatch):
    assert code_version.code_changed_since_start() is False
    monkeypatch.setattr(code_version, "STARTED_FINGERPRINT", "something-else")
    assert code_version.code_changed_since_start() is True
