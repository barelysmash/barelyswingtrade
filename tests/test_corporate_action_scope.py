import hashlib
import sqlite3

from contextlib import closing
from types import SimpleNamespace

import pytest

from app.scripts import history_audit


@pytest.fixture
def database(tmp_path, monkeypatch):

    path = tmp_path / "history.db"

    with closing(sqlite3.connect(path)) as conn:

        conn.execute("""
            CREATE TABLE paper_positions (
                position_id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                status TEXT NOT NULL
            )
        """)

        conn.executemany("""
            INSERT INTO paper_positions
            VALUES (?,?,?)
        """, (
            (1, "PLTR", "open"),
            (2, "FORMER", "open"),
            (3, "PENDING", "pending"),
            (4, "PARTIAL", "partial"),
            (5, "CLOSED", "closed"),
            (6, "FORMER", "partial"),
        ))

        conn.commit()

    monkeypatch.setattr(
        history_audit,
        "load_registry",
        lambda: [
            SimpleNamespace(ticker="PLTR"),
            SimpleNamespace(ticker="NVDA"),
            SimpleNamespace(ticker="ANT"),
        ],
    )

    return path


def test_scope_includes_all_required_symbols(database):

    scope = history_audit.corporate_action_scope(
        database
    )

    assert set(scope) == {
        "PLTR",
        "NVDA",
        "ANT",
        "FORMER",
        "PENDING",
        "PARTIAL",
        "SPY",
        "VIXY",
    }

    assert scope == tuple(sorted(set(scope)))


def test_active_unregistered_symbol_auditable(database):

    for ticker in (
        "FORMER", "PENDING", "PARTIAL"
    ):

        assert history_audit.select_symbols(
            database,
            "explicit",
            (ticker,),
        ) == (ticker,)


def test_closed_unregistered_symbol_rejected(database):

    with pytest.raises(
        ValueError,
        match="unknown_audit_symbol",
    ):

        history_audit.select_symbols(
            database,
            "explicit",
            ("CLOSED",),
        )


def test_unregistered_benchmarks_auditable(database):

    assert history_audit.select_symbols(
        database,
        "explicit",
        ("SPY", "VIXY"),
    ) == ("SPY", "VIXY")


def test_scope_is_read_only(database):

    before = hashlib.sha256(
        database.read_bytes()
    ).hexdigest()

    history_audit.corporate_action_scope(database)

    history_audit.select_symbols(
        database,
        "explicit",
        ("FORMER",),
    )

    after = hashlib.sha256(
        database.read_bytes()
    ).hexdigest()

    assert before == after
