"""Read-only audit execution and report persistence tests."""

import json
import sqlite3

from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.scripts import history_audit as cli
from app.data.database import connect
from app.data.cache import upsert_bars

from tests.test_guarded_refresh import (
    db,
    bars,
    NOW,
)

from tests.test_reconciliation_provider import (
    FakeProvider,
)


@pytest.fixture
def registry(monkeypatch):

    monkeypatch.setattr(
        cli,
        "load_registry",
        lambda: [
            SimpleNamespace(ticker=ticker)
            for ticker in ("TEST", "SPY", "VIXY")
        ],
    )


def prepare(db):
    with connect(db) as conn:
        upsert_bars(conn, "TEST", bars())


def execute(db, tmp_path, provider, **kwargs):

    return cli.run_audit(
        db,
        tmp_path / "reports",
        scope="explicit",
        requested=["TEST"],
        now=kwargs.get("now", NOW),
        client_factory=lambda: provider,
    )


def contents(db):
    with connect(db) as conn:
        return tuple(conn.iterdump())


def test_all_scope(db, registry):
    assert cli.select_symbols(
        db, "all"
    ) == ("SPY", "TEST", "VIXY")


def test_explicit_scope_normalizes_symbols(db, registry):
    assert cli.select_symbols(
        db, "explicit", ["test", "spy"]
    ) == ("TEST", "SPY")


def test_unknown_symbol_rejected(db, registry):
    with pytest.raises(
        ValueError, match="unknown_audit_symbol"
    ):
        cli.select_symbols(
            db, "explicit", ["UNKNOWN"]
        )


def test_duplicate_normalized_symbol_rejected(
    db, registry
):
    with pytest.raises(
        ValueError, match="duplicate_audit_symbols"
    ):
        cli.select_symbols(
            db, "explicit", ["TEST", "test"]
        )


def test_critical_scope_includes_active_positions(
    tmp_path,
):
    path = tmp_path / "scope.db"

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""
            CREATE TABLE paper_positions (
                symbol TEXT,
                status TEXT
            )
        """)

        conn.executemany("""
            INSERT INTO paper_positions VALUES (?,?)
        """, [
            ("PLTR", "open"),
            ("CIBR", "partial"),
            ("NVDA", "pending"),
            ("NVDA", "pending"),
            ("OLD", "closed"),
            ("SPY", "open"),
        ])

        conn.commit()

    assert cli.select_symbols(
        path, "critical"
    ) == (
        "SPY",
        "VIXY",
        "CIBR",
        "NVDA",
        "PLTR",
    )


def test_clean_report_is_persisted_atomically(
    db, tmp_path, registry
):
    prepare(db)

    before = contents(db)

    path, report, code = execute(
        db, tmp_path, FakeProvider(bars())
    )

    assert code == 0
    assert report["outcome"] == "clean"
    assert report["scope"] == "explicit"

    assert json.loads(path.read_text()) == report

    latest = path.parent / "latest-explicit.json"

    assert json.loads(latest.read_text()) == report

    assert path.stat().st_mode & 0o777 == 0o600

    assert not list(path.parent.glob("*.tmp"))

    assert contents(db) == before


def test_unique_reports_preserve_history(
    db, tmp_path, registry
):
    prepare(db)

    first, _, _ = execute(
        db, tmp_path, FakeProvider(bars())
    )

    original = first.read_bytes()

    second, report, _ = execute(
        db, tmp_path, FakeProvider(bars())
    )

    assert first != second
    assert first.read_bytes() == original

    assert json.loads(
        (second.parent / "latest-explicit.json")
        .read_text()
    ) == report


def test_difference_exit_code(
    db, tmp_path, registry
):
    prepare(db)

    revised = bars().copy()
    revised.iloc[0, :4] *= 1.01

    path, report, code = execute(
        db, tmp_path, FakeProvider(revised)
    )

    assert code == 2
    assert report["outcome"] == "differences_detected"
    assert report["status_counts"] == {"different": 1}
    assert path.exists()


def test_stale_cache_exit_code(
    db, tmp_path, registry
):
    # The standard fixture has only five cached bars.
    _, report, code = execute(
        db, tmp_path, FakeProvider(bars())
    )

    assert code == 3
    assert report["all_histories_match"]
    assert not report["all_cached_sessions_current"]


def test_provider_failure_exit_code(
    db, tmp_path, registry
):
    prepare(db)

    class BrokenProvider:
        def fetch_daily_bars(self, *args):
            raise ConnectionError(
                "synthetic_sensitive_exception"
            )

    path, report, code = execute(
        db, tmp_path, BrokenProvider()
    )

    assert code == 3
    assert report["status_counts"] == {
        "provider_error": 1
    }

    assert "synthetic_sensitive_exception" not in (
        path.read_text()
    )


def test_provider_construction_failure_is_persisted(
    db, tmp_path, registry
):
    prepare(db)

    def unavailable():
        raise RuntimeError(
            "synthetic_private_configuration"
        )

    path, report, code = cli.run_audit(
        db,
        tmp_path / "reports",
        scope="explicit",
        requested=["TEST"],
        now=NOW,
        client_factory=unavailable,
    )

    assert code == 3

    assert report["provider_initialization_error"] == (
        "RuntimeError"
    )

    assert report["status_counts"] == {
        "provider_error": 1
    }

    assert "synthetic_private_configuration" not in (
        path.read_text()
    )


def test_overlap_lock_rejects_second_audit(
    db, tmp_path, registry
):
    directory = tmp_path / "reports"
    directory.mkdir()

    with cli.audit_lock(directory):

        with pytest.raises(cli.AuditBusy):
            execute(
                db,
                tmp_path,
                FakeProvider(bars()),
            )


def test_missing_database_is_not_created(
    tmp_path, registry
):
    missing = tmp_path / "missing.db"

    with pytest.raises(FileNotFoundError):
        cli.select_symbols(missing, "all")

    assert not missing.exists()


def test_cli_success(
    db, tmp_path, registry, monkeypatch, capsys
):
    prepare(db)

    from app.data.session_integrity import (
        completed_session,
    )

    monkeypatch.setattr(
        cli,
        "completed_session",
        lambda *_: completed_session(NOW),
    )

    monkeypatch.setattr(
        cli,
        "client_from_settings",
        lambda: FakeProvider(bars()),
    )

    code = cli.main([
        "--db", str(db),
        "--report-dir", str(tmp_path / "reports"),
        "--symbol", "TEST",
    ])

    assert code == 0

    captured = capsys.readouterr()

    assert "OUTCOME=clean" in captured.out
    assert captured.err == ""


def test_cli_execution_failure(
    tmp_path, registry, monkeypatch, capsys
):
    from app.data.session_integrity import (
        completed_session,
    )

    monkeypatch.setattr(
        cli,
        "completed_session",
        lambda *_: completed_session(NOW),
    )

    code = cli.main([
        "--db", str(tmp_path / "missing.db"),
        "--report-dir", str(tmp_path / "reports"),
        "--symbol", "TEST",
    ])

    assert code == 4

    assert (
        "HISTORY_AUDIT_ERROR=FileNotFoundError"
        in capsys.readouterr().err
    )


def test_inconclusive_takes_priority_over_difference():
    assert cli.report_exit_code({
        "results": [
            {"status": "different"},
            {"status": "provider_error"},
        ],
        "all_cached_sessions_current": True,
        "all_histories_match": False,
    }) == 3
