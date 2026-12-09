"""
BarelySwingTrade read-only API (Stage 3a).

Serves the system's state for the monitoring dashboard and JARVIS supervision.
Read-only: every endpoint here only reads the DB or computes — none mutate
state. Edit endpoints (confirm/cancel/stop) and the auto-confirm toggle arrive
in Stage 3b/3c (the toggle needs a persisted settings table).

Bound to 127.0.0.1:8421 by the systemd unit; reached only over Tailscale.
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException

log = logging.getLogger("barelyswingtrade.api")

app = FastAPI(title="BarelySwingTrade API", version="0.1.0")


def _db() -> Path:
    from app.config import get_settings
    return Path(get_settings().database_url.split("///", 1)[1]).resolve()


def _starting_capital() -> float:
    from app.config import get_settings
    return float(get_settings().account_equity)


# ─────────────────────────── health ───────────────────────────
@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "service": "barelyswingtrade-api"}


# ─────────────────────────── positions ────────────────────────
@app.get("/positions")
def positions() -> dict:
    from app.portfolio import open_positions
    db = _db()
    rows = open_positions(db)
    out = [{
        "position_id": p.position_id, "symbol": p.symbol, "status": p.status,
        "entry_price": p.entry_price, "shares_remaining": p.shares_remaining,
        "stop_loss": p.stop_loss, "current_stop": p.current_stop,
        "target_1": p.target_1, "high_water_price": p.high_water_price,
        "target_1_hit": p.target_1_hit, "bars_held": p.bars_held,
        "max_hold_bars": p.max_hold_bars, "quality": p.quality,
    } for p in rows]
    return {"count": len(out), "positions": out}


@app.get("/pendings")
def pendings() -> dict:
    from app.portfolio import pending_positions
    rows = pending_positions(_db())
    out = [{
        "position_id": p.position_id, "symbol": p.symbol,
        "zone_high": p.entry_price, "zone_low": getattr(p, "entry_zone_low", 0.0),
        "stop_loss": p.stop_loss, "target_1": p.target_1,
        "shares": p.shares, "quality": p.quality, "opened_at_bar": p.opened_at_bar,
    } for p in rows]
    return {"count": len(out), "pendings": out}


@app.get("/trades")
def trades(limit: int = 50) -> dict:
    from app.data.database import connect
    db = _db()
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT trade_id, symbol, opened_at_bar, closed_at_bar, entry_price, "
            "exit_price, shares, exit_reason, pnl_dollars, pnl_r, bars_held, quality "
            "FROM paper_trades ORDER BY closed_at_bar DESC LIMIT ?", (limit,)
        ).fetchall()
    out = [dict(r) for r in rows]
    realized = sum(r["pnl_dollars"] for r in out)
    return {"count": len(out), "realized_pnl": round(realized, 2), "trades": out}


# ─────────────────────────── regime ───────────────────────────
@app.get("/regime")
def regime() -> dict:
    from app.data.database import connect
    from app.data.cache import load_bars
    from app.data.universe import SPY_TICKER, VIX_PROXY_TICKER
    from datetime import datetime, timezone
    from app.strategy.regime import detect_regime
    from app.data.decision_safety import evaluate_regime
    from app.data.session_integrity import (
        completed_session, CalendarUnavailable,
    )

    def unavailable(required, reasons):
        return {
            "as_of": None,
            "required_session": (
                required.isoformat() if required else None
            ),
            "is_tradeable": False,
            "spy_adx": None,
            "spy_above_200ema": None,
            "vix": None,
            "notes": list(reasons),
            "data_integrity_ok": False,
            "data_integrity_reasons": list(reasons),
        }

    try:
        required = completed_session(
            datetime.now(timezone.utc)
        )
    except CalendarUnavailable:
        return unavailable(None, ["calendar_unavailable"])

    db = _db()

    with connect(db) as conn:
        safety = evaluate_regime(conn, required)

        if not safety.allowed:
            return unavailable(required, safety.reasons)

        spy = load_bars(conn, SPY_TICKER)
        vixy = load_bars(conn, VIX_PROXY_TICKER)

        # Do not let the strategy's optional VIXY path
        # silently bypass the volatility assessment.
        if len(spy) < 200 or len(vixy) < 50:
            return unavailable(
                required,
                ["insufficient_regime_history"],
            )

        r = detect_regime(spy, vixy_df=vixy)
    return {
        "as_of": spy.index[-1].date().isoformat(),
        "required_session": required.isoformat(),
        "data_integrity_ok": True,
        "data_integrity_reasons": [],
        "is_tradeable": r.is_tradeable,
        "spy_adx": round(r.spy_adx, 2),
        "spy_above_200ema": r.spy_above_200ema,
        "vix": (round(r.vix, 2) if r.vix is not None else None),
        "notes": r.notes,
    }


# ─────────────────────────── account / equity ─────────────────
@app.get("/account")
def account() -> dict:
    """Account valuation with explicit integrity status."""
    from app.api.equity_logic import live_equity

    b = live_equity(_db())

    return {
        "starting_capital": b.starting_capital,
        "realized_pnl": b.realized_pnl,
        "unrealized_pnl": b.unrealized_pnl,
        "equity": b.equity,
        "open_marks": b.open_marks,
        "warnings": b.warnings,
        "valuation_complete": b.valuation_complete,
        "equity_is_subtotal": not b.valuation_complete,
    }


# ─────────────────────────── autoconfirm toggle (Stage 3b) ────
from pydantic import BaseModel


class AutoconfirmToggle(BaseModel):
    enabled: bool


@app.get("/autoconfirm")
def autoconfirm_get() -> dict:
    """Current auto-confirm kill-switch state."""
    from app.data.settings import get_autoconfirm_enabled, get_setting_meta, AUTOCONFIRM_KEY
    db = _db()
    meta = get_setting_meta(db, AUTOCONFIRM_KEY)
    return {
        "enabled": get_autoconfirm_enabled(db),
        "explicitly_set": meta is not None,
        "updated_at": (meta["updated_at"] if meta else None),
    }


@app.post("/autoconfirm")
def autoconfirm_set(body: AutoconfirmToggle) -> dict:
    """Arm (true) or disarm (false) the auto-confirm engine. Persisted;
    scan/postclose reads this at runtime."""
    from app.data.settings import set_autoconfirm_enabled, get_autoconfirm_enabled
    db = _db()
    ts = set_autoconfirm_enabled(db, body.enabled)
    return {"enabled": get_autoconfirm_enabled(db), "updated_at": ts}

# ─────────────────────────── edit endpoints (Stage 3c) ────────
from datetime import date as _date
from pydantic import BaseModel as _BaseModel


def _position_status(db, position_id: int):
    from app.data.database import connect
    with connect(db) as conn:
        row = conn.execute(
            "SELECT status FROM paper_positions WHERE position_id=?", (position_id,)
        ).fetchone()
    return row["status"] if row else None


class ConfirmBody(_BaseModel):
    fill_price: float
    fill_date: str | None = None  # ISO date; defaults to today


class CancelBody(_BaseModel):
    reason: str | None = "manual cancel via API"


class StopBody(_BaseModel):
    new_stop: float


@app.post("/pending/{position_id}/confirm")
def pending_confirm(position_id: int, body: ConfirmBody) -> dict:
    """Manually confirm a pending entry filled at fill_price. Pending-only."""
    from app.portfolio import confirm_entry
    db = _db()
    status = _position_status(db, position_id)
    if status is None:
        raise HTTPException(404, f"position {position_id} not found")
    if status != "pending":
        raise HTTPException(409, f"position {position_id} is '{status}', not pending")
    from math import isfinite

    if not isfinite(body.fill_price) or body.fill_price <= 0:
        raise HTTPException(422, "fill_price must be finite and positive")

    try:
        fd = (
            _date.fromisoformat(body.fill_date)
            if body.fill_date else _date.today()
        )
    except ValueError:
        raise HTTPException(422, "invalid_fill_date")

    try:
        confirm_entry(db, position_id, body.fill_price, fd)
    except ValueError as exc:
        message = str(exc)
        code = (
            404 if "not found" in message
            else 422 if message == "invalid_fill_price"
            else 409
        )
        raise HTTPException(code, message) from exc
    return {"position_id": position_id, "status": "open",
            "fill_price": body.fill_price, "fill_date": fd.isoformat()}


@app.post("/pending/{position_id}/cancel")
def pending_cancel(position_id: int, body: CancelBody) -> dict:
    """Cancel a pending position. Pending-only (cancelling an open position
    would be a close, a different operation — rejected here)."""
    from app.portfolio import cancel_position
    db = _db()
    status = _position_status(db, position_id)
    if status is None:
        raise HTTPException(404, f"position {position_id} not found")
    if status != "pending":
        raise HTTPException(409, f"position {position_id} is '{status}', not pending")
    try:
        cancel_position(
            db, position_id,
            body.reason or "manual cancel via API",
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"position_id": position_id, "status": "cancelled", "reason": body.reason}


@app.post("/position/{position_id}/stop")
def position_stop(position_id: int, body: StopBody) -> dict:
    """Raise the stop on an open/partial position. RAISE-ONLY: rejects a
    new_stop at or below the current stop (lowering widens risk)."""
    from app.portfolio.position_manager import adjust_stop
    db = _db()
    try:
        new_stop = adjust_stop(db, position_id, body.new_stop)
    except ValueError as e:
        msg = str(e)
        code = 404 if "not found" in msg else 409
        raise HTTPException(code, msg)
    return {"position_id": position_id, "current_stop": new_stop}

# ─────────────────────────── dashboard (Stage 4) ──────────────
from fastapi.responses import HTMLResponse
from pathlib import Path as _Path

_DASH = (_Path(__file__).parent / "dashboard.html")


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    """Serve the monitoring console (single self-contained HTML page)."""
    try:
        return _DASH.read_text()
    except FileNotFoundError:
        raise HTTPException(500, "dashboard.html not found beside api/main.py")

# ─────────────────────────── engine tuning (Stage 5) ──────────
from pydantic import BaseModel as _BM


class SettingUpdate(_BM):
    key: str
    value: float


@app.get("/settings")
def settings_get() -> dict:
    from app.data.engine_settings import settings_with_meta
    return settings_with_meta(_db())


@app.post("/settings")
def settings_set(body: SettingUpdate) -> dict:
    from app.data.engine_settings import validate_and_set, settings_with_meta
    db = _db()
    try:
        stored = validate_and_set(db, body.key, body.value)
    except KeyError:
        raise HTTPException(404, f"unknown setting '{body.key}'")
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"key": body.key, "stored": stored, "all": settings_with_meta(db)}


@app.post("/settings/reset")
def settings_reset() -> dict:
    from app.data.engine_settings import reset_defaults, settings_with_meta
    reset_defaults(_db())
    return settings_with_meta(_db())

# ─────────────────────────── universe (Stage 6) ───────────────
@app.get("/universe")
def universe_endpoint() -> dict:
    """Watched universe grouped by tier. Static per deploy; safe to cache."""
    from app.data.universe import load_registry
    UNIVERSE = load_registry()
    tiers: dict[str, list[dict]] = {"CORE": [], "THEME": [], "SPEC": []}
    non_tradeable: list[dict] = []
    for s in UNIVERSE:
        entry = {"ticker": s.ticker, "sector": s.sector.value,
                 "is_etf": s.is_etf, "notes": s.notes,
                 "enabled": s.enabled,
                 "pending_history": s.pending_history}
        if not s.is_tradeable:
            non_tradeable.append(entry)
        else:
            tiers[s.tier.value].append(entry)
    counts = {k: len(v) for k, v in tiers.items()}
    return {"count": sum(counts.values()), "counts": counts,
            "tiers": tiers, "non_tradeable": non_tradeable}


# Universe Management API
from fastapi import Header
from pydantic import StrictBool, StrictInt, ConfigDict


class UniverseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: StrictInt
    tier: str | None = None
    sector: str | None = None
    is_etf: StrictBool | None = None
    enabled: StrictBool | None = None
    notes: str | None = None


@app.get("/universe/manage")
def universe_manage():
    from app.data.universe_manager import snapshot, PROTECTED
    from app.data.universe import Sector, Tier

    payload = snapshot()

    return {
        **payload,
        "protected": sorted(PROTECTED),
        "sectors": [
            s.value for s in Sector
            if s != Sector.REGIME_ONLY
        ],
        "tiers": [t.value for t in Tier],
    }


@app.get("/universe/history")
def universe_history():
    from app.data.universe_manager import snapshot

    payload = snapshot()

    return {
        "revision": payload["revision"],
        "history": payload.get("history", []),
    }


@app.put("/universe/manage/{ticker}")
def universe_update(
    ticker: str,
    body: UniverseUpdate,
    x_universe_edit: str = Header(default=""),
    tailscale_user_login: str = Header(default="", alias="Tailscale-User-Login"),
):
    from app.data.universe_manager import (
        update_symbol, RevisionConflict,
    )
    from app.portfolio import open_positions, pending_positions

    if tailscale_user_login != 'bgamache79@gmail.com':
        raise HTTPException(
            403, "Universe editing requires owner authorization"
        )

    if x_universe_edit != "1":
        raise HTTPException(403, "Missing universe edit header")

    db = _db()

    def held():
        from app.data.database import connect

        with connect(db) as conn:
            rows = conn.execute(
                "SELECT DISTINCT symbol "
                "FROM paper_positions "
                "WHERE status IN ('pending','open','partial')"
            ).fetchall()

        return {r["symbol"] for r in rows}

    changes = body.model_dump(
        exclude={"revision"},
        exclude_none=True,
    )

    try:
        return update_symbol(
            ticker,
            changes,
            body.revision,
            held_tickers=held,
        )
    except RevisionConflict as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.get("/universe/readiness")
def universe_readiness():
    from app.data.universe import load_registry
    from app.data.database import connect

    symbols = load_registry()

    with connect(_db()) as conn:
        rows = conn.execute(
            "SELECT symbol, COUNT(*) AS bars, "
            "MAX(bar_date) AS latest_bar "
            "FROM ohlcv GROUP BY symbol"
        ).fetchall()

    counts = {r["symbol"]: dict(r) for r in rows}
    results = []

    for s in symbols:
        data = counts.get(s.ticker, {})
        bars = int(data.get("bars", 0))
        latest = data.get("latest_bar")

        if not s.is_tradeable:
            status = "regime_only"
        elif not s.enabled:
            status = "disabled"
        elif bars == 0:
            status = "no_cache"
        elif bars < 200:
            status = "warming"
        else:
            status = "history_ready"

        results.append({
            "ticker": s.ticker,
            "enabled": s.enabled,
            "bars": bars,
            "required_bars": 200,
            "latest_bar": latest,
            "history_ready": bars >= 200,
            "status": status,
        })

    return {"symbols": results}


@app.get("/market/heatmap")
def market_heatmap_endpoint() -> dict:
    """Read-only completed-session SwingMap data."""
    from app.data.market_heatmap import build_heatmap
    from app.data.universe import load_registry

    from app.data.session_integrity import CalendarUnavailable

    try:
        return build_heatmap(_db(), load_registry())
    except CalendarUnavailable:
        raise HTTPException(
            503, "Authoritative session calendar unavailable"
        )
