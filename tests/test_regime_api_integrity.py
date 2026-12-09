"""API regime safety regression tests."""

from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from app.data.database import connect
from app.data.cache import load_bars, upsert_bars
from app.data.refresh_quality import begin_refresh
from app.data.session_integrity import CalendarUnavailable

from tests.history_binding_fixtures import finish_fixture_refresh

from tests.test_heatmap_integrity import (
    setup_heatmap,
    required_session,
    mutate_history,
)


@pytest.fixture
def regime_api(setup_heatmap, monkeypatch):
    db, _ = setup_heatmap

    api = import_module("app.api.main")
    sessions = import_module("app.data.session_integrity")

    required = required_session()

    monkeypatch.setattr(api, "_db", lambda: db)

    monkeypatch.setattr(
        sessions,
        "completed_session",
        lambda *_: required,
    )

    with connect(db) as conn:
        history = load_bars(conn, "SPY")
        upsert_bars(conn, "VIXY", history)

    attempt = begin_refresh(db, "VIXY", required)

    finish_fixture_refresh(
        db, "VIXY", required, attempt,
        success=True,
        reason="synthetic_regime_history",
    )

    return db, TestClient(api.app)


def test_valid_benchmarks_allow_regime_assessment(regime_api):
    db, client = regime_api

    response = client.get("/regime")

    assert response.status_code == 200

    result = response.json()

    assert result["data_integrity_ok"] is True
    assert result["data_integrity_reasons"] == []
    assert result["spy_adx"] is not None
    assert result["as_of"] == required_session().isoformat()


@pytest.mark.parametrize("ticker", ["SPY", "VIXY"])
def test_mutated_benchmark_blocks_regime(
    regime_api, ticker, monkeypatch
):
    db, client = regime_api

    mutate_history(db, ticker)

    strategy = import_module("app.strategy.regime")

    def forbidden(*args, **kwargs):
        pytest.fail("Untrusted regime was evaluated")

    monkeypatch.setattr(
        strategy, "detect_regime", forbidden
    )

    response = client.get("/regime")

    assert response.status_code == 200

    result = response.json()

    assert result["data_integrity_ok"] is False
    assert result["is_tradeable"] is False
    assert result["spy_adx"] is None
    assert result["spy_above_200ema"] is None
    assert result["vix"] is None
    assert result["as_of"] is None

    assert (
        ticker + ":history_binding_digest_mismatch"
        in result["data_integrity_reasons"]
    )


def test_missing_vixy_receipt_blocks_regime(regime_api):
    db, client = regime_api

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM history_bindings
            WHERE symbol='VIXY'
        """)

    result = client.get("/regime").json()

    assert result["is_tradeable"] is False
    assert result["data_integrity_ok"] is False

    assert "VIXY:history_binding_missing" in (
        result["data_integrity_reasons"]
    )


def test_calendar_failure_blocks_regime(
    regime_api, monkeypatch
):
    db, client = regime_api

    sessions = import_module("app.data.session_integrity")

    def unavailable(*args):
        raise CalendarUnavailable("synthetic_failure")

    monkeypatch.setattr(
        sessions,
        "completed_session",
        unavailable,
    )

    response = client.get("/regime")

    assert response.status_code == 200

    result = response.json()

    assert result["is_tradeable"] is False
    assert result["data_integrity_ok"] is False
    assert result["data_integrity_reasons"] == [
        "calendar_unavailable"
    ]
