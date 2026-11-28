"""Breadth monitor + screener API (FastAPI, Charles Schwab Trader API via schwab-py).

    python backend.py            # serve on http://127.0.0.1:8000
    python backend.py login      # Schwab OAuth in the browser, writes the token file (--manual: paste flow)
    SCREENER_MODE=demo python backend.py   # fake data, no credentials
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import metrics
import token_status
import watchlist
from orders import OrderBook, OrderError
from market_calendar import holiday_set
from sources import (
    ET,
    HERE,
    TradeUnavailable,
    load_trade_client,
    make_source,
    token_path,
    trade_callback_url,
    trade_credentials,
    trade_token_path,
)

log = logging.getLogger("screener")

CONFIG_PATH = HERE / "config.json"
UNIVERSE_PATH = Path(os.environ.get("SCREENER_UNIVERSE", HERE / "universe.json"))
SCAN_ADDITIONS_PATH = Path(os.environ.get("SCREENER_SCAN_ADDITIONS", HERE / "scan_additions.json"))
SESSION_OPEN, SESSION_CLOSE = dtime(9, 30), dtime(16, 0)


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text())


def load_universe(path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """Flat, de-duplicated ticker list plus symbol -> group.

    Accepts a plain list, {"tickers": [...]}, or {"groups": {"Name": [...]}} (or both keys).
    """
    path = UNIVERSE_PATH if path is None else path
    raw = json.loads(path.read_text())
    groups: dict[str, list[str]] = {}
    if isinstance(raw, list):
        groups[""] = raw
    else:
        groups.update(raw.get("groups") or {})
        if raw.get("tickers"):
            groups.setdefault("", []).extend(raw["tickers"])
    symbols: list[str] = []
    group_of: dict[str, str] = {}
    for group, tickers in groups.items():
        for ticker in tickers:
            symbol = str(ticker).strip().upper()
            if symbol and symbol not in group_of:
                symbols.append(symbol)
                group_of[symbol] = group
    return symbols, group_of


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in holiday_set(day.year)


def market_open(now: datetime) -> bool:
    return is_trading_day(now.date()) and SESSION_OPEN <= now.time() < SESSION_CLOSE


def market_session(now: datetime) -> str:
    """regular, pre, post, or closed (weekends and holidays)."""
    if not is_trading_day(now.date()):
        return "closed"
    if now.time() < SESSION_OPEN:
        return "pre"
    return "regular" if now.time() < SESSION_CLOSE else "post"


def poll_interval(config: dict[str, Any], now: datetime, mode: str) -> float:
    """Fast polling in the regular session; slower outside it so extended-hours prices still update."""
    if mode == "demo" or market_session(now) == "regular":
        return config["poll_seconds"]
    return config["off_hours_poll_seconds"]


def session_fraction(now: datetime) -> float | None:
    """Share of the regular session elapsed, for the time-of-day-paced RVOL."""
    if not is_trading_day(now.date()) or now.time() < SESSION_OPEN:
        return None
    minutes = (now.hour * 60 + now.minute + now.second / 60) - (9 * 60 + 30)
    return min(1.0, max(minutes, 1) / 390)


class Screener:
    def __init__(self, config: dict[str, Any], mode: str):
        self.config = config
        self.mode = mode
        self.source = None
        self.source_login_at: datetime | None = None
        self.trade_client = None
        self.trade_login_at: datetime | None = None
        self.lock = threading.Lock()
        self.universe: list[str] = []
        self.groups: dict[str, str] = {}
        self.universe_mtime = 0.0
        self.stats: dict[str, dict[str, Any]] = {}
        self.stats_loaded_at: datetime | None = None
        self.quotes: dict[str, dict[str, Any]] = {}
        self.quotes_at: datetime | None = None
        self.last_poll: float | None = None
        self.errors: dict[str, str] = {}
        self.chart_cache: dict[str, tuple[date, list[dict[str, Any]]]] = {}
        self.token_logged: tuple[str, float] = ("", 0.0)
        self.demo_login_at: datetime | None = None
        demo_age = os.environ.get("SCREENER_DEMO_TOKEN_AGE_HOURS")
        if mode == "demo" and demo_age:
            self.demo_login_at = datetime.now(ET) - timedelta(hours=float(demo_age))
        self.stop = threading.Event()
        self.ensure_source()
        self.ensure_trade()
        self.reload_universe()
        self.orders = OrderBook.for_screener(self)

    def ensure_source(self) -> None:
        """Reload the quote client when a new market-data login replaces token.json."""
        if self.mode == "demo":
            if self.source is None:
                self.source = make_source("demo", 0, 0)
            return
        login_at = token_status.read_login_time(token_path())
        if login_at is None:
            if self.source is None:
                self.errors["schwab"] = f"No Schwab token at {token_path()}. Run: python backend.py login"
            return
        if self.source is not None and login_at == self.source_login_at:
            return
        try:
            source = make_source(
                "schwab", self.config["quote_chunk_size"], self.config["history_requests_per_minute"]
            )
        except Exception as exc:
            self.errors["schwab"] = "Schwab quotes could not be loaded. Run: python backend.py login"
            log.warning("Schwab quotes: %s", type(exc).__name__)
            return
        self.source = source
        self.source_login_at = login_at
        self.last_poll = None
        self.errors.pop("schwab", None)
        self.errors.pop("quotes", None)
        log.info("Market-data client loaded")

    def ensure_trade(self) -> None:
        """Reload the trading client when token-trade.json changes. Never touches quotes."""
        if self.mode == "demo":
            return
        try:
            login_at = token_status.read_login_time(trade_token_path())
            if login_at is None or trade_credentials() is None:
                self.trade_client = None
                self.trade_login_at = None
                return
            if self.trade_client is not None and login_at == self.trade_login_at:
                return
            self.trade_client = load_trade_client()
            self.trade_login_at = login_at
            log.info("Trading client loaded")
        except TradeUnavailable:
            self.trade_client = None
            self.trade_login_at = None
        except Exception as exc:
            self.trade_client = None
            self.trade_login_at = None
            log.warning("Trading client: %s", type(exc).__name__)

    def reload_universe(self) -> bool:
        mtime = UNIVERSE_PATH.stat().st_mtime
        if mtime == self.universe_mtime:
            return False
        symbols, groups = load_universe()
        with self.lock:
            self.universe, self.groups, self.universe_mtime = symbols, groups, mtime
        log.info("Universe: %d symbols", len(symbols))
        return True

    def load_stats(self, symbols: list[str]) -> None:
        if self.source is None:
            return
        today = datetime.now(ET).date()
        for symbol in symbols:
            try:
                candles = self.source.get_daily_history(symbol, self.config["stats_history_days"])
                stats = metrics.daily_stats(candles, today)
                with self.lock:
                    self.stats[symbol] = stats
                    self.errors.pop(f"history:{symbol}", None)
            except Exception as exc:
                log.warning("History %s: %s", symbol, exc)
                with self.lock:
                    self.errors[f"history:{symbol}"] = str(exc)

    def history_loop(self) -> None:
        """Daily init at the configured ET time; also on startup and when new tickers appear."""
        hour, minute = map(int, self.config["history_init_time_et"].split(":"))
        while not self.stop.is_set():
            now = datetime.now(ET)
            init_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            due = self.stats_loaded_at is None or (now >= init_at > self.stats_loaded_at)
            if due:
                self.load_stats(list(self.universe))
                self.stats_loaded_at = now
                self.chart_cache.clear()
            else:
                missing = [s for s in self.universe if s not in self.stats]
                if missing:
                    self.load_stats(missing)
            self.stop.wait(15)

    def token(self) -> dict[str, Any] | None:
        """Refresh-token expiry; None in demo mode unless SCREENER_DEMO_TOKEN_AGE_HOURS is set."""
        if self.mode == "demo" and self.demo_login_at is None:
            return None
        login_at = self.demo_login_at if self.mode == "demo" else token_status.read_login_time(token_path())
        return token_status.token_status(
            login_at,
            datetime.now(ET),
            self.config.get("token_lifetime_days", 7),
            self.config.get("token_warn_days", 2),
            self.config.get("token_urgent_days", 1),
        )

    def check_token(self) -> None:
        """Log a warning when the level changes, then hourly while it is not ok."""
        status = self.token()
        if status is None or status["level"] == "ok":
            self.token_logged = (status["level"] if status else "", 0.0)
            return
        level, logged_at = self.token_logged
        if level != status["level"] or time.monotonic() - logged_at >= 3600:
            log.warning(token_status.describe(status))
            self.token_logged = (status["level"], time.monotonic())

    def quote_loop(self) -> None:
        tick = self.config["poll_seconds"]
        while not self.stop.is_set():
            now = datetime.now(ET)
            try:
                self.reload_universe()
            except Exception as exc:
                self.errors["universe"] = f"universe.json: {exc}"
            try:
                self.ensure_source()
            except Exception as exc:
                log.warning("Schwab quotes: %s", type(exc).__name__)
            try:
                self.ensure_trade()
            except Exception as exc:
                log.warning("Trading client: %s", type(exc).__name__)
            self.check_token()
            interval = poll_interval(self.config, now, self.mode)
            if self.last_poll is None or time.monotonic() - self.last_poll >= interval - tick / 2:
                self.poll_quotes()
            self.stop.wait(tick)

    def poll_quotes(self) -> None:
        self.last_poll = time.monotonic()
        if self.source is None:
            return
        try:
            quotes = self.source.get_quotes(list(self.universe))
        except Exception as exc:
            log.warning("Quotes: %s", exc)
            self.errors["quotes"] = str(exc)
            return
        with self.lock:
            self.quotes = quotes
            self.quotes_at = datetime.now(ET)
            self.errors.pop("quotes", None)

    def clock(self) -> datetime:
        """Wall clock in ET; in demo mode SCREENER_DEMO_TIME=HH:MM pins the time of day."""
        now = datetime.now(ET)
        pinned = os.environ.get("SCREENER_DEMO_TIME") if self.mode == "demo" else None
        if pinned:
            hour, minute = map(int, pinned.split(":"))
            now = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return now

    def rows(self) -> list[dict[str, Any]]:
        fraction = session_fraction(self.clock())
        with self.lock:
            out = []
            for symbol in self.universe:
                row = metrics.stock_row(symbol, self.quotes.get(symbol), self.stats.get(symbol), fraction)
                row["group"] = self.groups.get(symbol, "")
                out.append(row)
            return out

    def snapshot(self) -> dict[str, Any]:
        rows = self.rows()
        excluded = set(self.config.get("exclude_groups_from_breadth") or [])
        counted = [row for row in rows if row["group"] not in excluded]
        pins = _load_scan_additions()
        members = metrics.union_scan_pins(
            metrics.scan_members(
                counted,
                self.config["topd_min_pct_from_open"],
                self.config["topd_min_rvol"],
            ),
            pins,
            (row["symbol"] for row in counted),
        )
        summary = metrics.breadth_summary(
            counted,
            len(counted),
            self.config["topd_min_pct_from_open"],
            self.config["topd_min_rvol"],
        )
        for key in metrics.SCAN_KEYS:
            summary[key] = len(members[key])
        summary["scans"] = members
        summary["scan_additions"] = pins
        now = self.clock()
        return {
            "summary": summary,
            "stocks": rows,
            "meta": {
                "mode": self.mode,
                "market_open": market_open(now),
                "session": market_session(now),
                "poll_seconds": poll_interval(self.config, now, self.mode),
                "session_date": now.date().isoformat(),
                "quotes_at": self.quotes_at.isoformat() if self.quotes_at else None,
                "stats_loaded_at": self.stats_loaded_at.isoformat() if self.stats_loaded_at else None,
                "thresholds": {
                    "topd_min_pct_from_open": self.config["topd_min_pct_from_open"],
                    "topd_min_rvol": self.config["topd_min_rvol"],
                },
                "breadth_excluded_groups": sorted(excluded),
                "token": self.token(),
                "errors": dict(self.errors),
            },
        }

    def candles(self, symbol: str) -> dict[str, Any]:
        today = datetime.now(ET).date()
        cached = self.chart_cache.get(symbol)
        if cached and cached[0] == today:
            history = cached[1]
        else:
            history = self.source.get_daily_history(symbol, self.config["chart_history_days"])
            self.chart_cache[symbol] = (today, history)
        live = next((r for r in self.rows() if r["symbol"] == symbol), None)
        if live and is_trading_day(today) and datetime.now(ET).time() >= SESSION_OPEN:
            history = metrics.merge_live_bar(history, live, today)
        return metrics.chart_payload(symbol, history)


def resolve_mode() -> str:
    mode = os.environ.get("SCREENER_MODE", "").lower()
    if mode in ("demo", "schwab"):
        return mode
    return "schwab" if os.environ.get("SCHWAB_APP_KEY") else "demo"


screener: Screener | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global screener
    screener = Screener(load_config(), resolve_mode())
    log.info("Mode: %s", screener.mode)
    threads = [
        threading.Thread(target=screener.history_loop, daemon=True, name="history"),
        threading.Thread(target=screener.quote_loop, daemon=True, name="quotes"),
        threading.Thread(target=screener.orders.watch_loop, args=(screener.stop,), daemon=True, name="orders"),
    ]
    for thread in threads:
        thread.start()
    yield
    screener.stop.set()


app = FastAPI(title="Screener", lifespan=lifespan)


def _api_secret() -> str:
    return os.environ.get("SCREENER_API_SECRET", "").strip()


def _api_mode() -> str:
    if screener is not None:
        return screener.mode
    return resolve_mode()


@app.middleware("http")
async def require_api_secret(request, call_next):
    """Every /api/ route needs X-Screener-Secret. Live mode with no secret fails closed."""
    path = request.url.path
    if path.startswith("/api/"):
        secret = _api_secret()
        header = request.headers.get("x-screener-secret", "")
        if not secret:
            if _api_mode() != "demo":
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        elif not hmac.compare_digest(header, secret):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(HERE / "index.html")


@app.get("/api/screener-data")
def screener_data() -> dict[str, Any]:
    return screener.snapshot()


class ScanAdditionUpdate(BaseModel):
    """Add one symbol and/or import file text. Empty ``scan`` adds to the universe only."""

    scan: str = ""
    symbol: str = ""
    text: str = ""


class ScanAdditionRemove(BaseModel):
    scan: str = ""
    symbol: str = ""


def _read_universe() -> dict[str, Any]:
    try:
        raw = json.loads(UNIVERSE_PATH.read_text())
    except FileNotFoundError:
        raw = {"groups": {}, "tickers": []}
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "universe.json is not valid JSON") from exc
    return watchlist.read_document(raw)


def _write_universe(document: dict[str, Any]) -> dict[str, Any]:
    temporary = UNIVERSE_PATH.with_name(UNIVERSE_PATH.name + ".tmp")
    temporary.write_text(watchlist.dump_document(document))
    os.replace(temporary, UNIVERSE_PATH)
    screener.universe_mtime = 0.0
    screener.reload_universe()
    return {"symbols": list(screener.universe), "count": len(screener.universe)}


def _load_scan_additions() -> dict[str, list[str]]:
    try:
        raw = json.loads(SCAN_ADDITIONS_PATH.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "scan_additions.json is not valid JSON") from exc
    try:
        return watchlist.read_scan_additions(raw)
    except watchlist.WatchlistError as exc:
        raise HTTPException(400, str(exc)) from exc


def _write_scan_additions(document: dict[str, list[str]]) -> dict[str, list[str]]:
    temporary = SCAN_ADDITIONS_PATH.with_name(SCAN_ADDITIONS_PATH.name + ".tmp")
    temporary.write_text(watchlist.dump_scan_additions(document))
    os.replace(temporary, SCAN_ADDITIONS_PATH)
    return watchlist.read_scan_additions(document)


def _normalize_scan_key(scan: str) -> str | None:
    key = (scan or "").strip()
    if not key or key in ("universe_count", "universe", "my_universe"):
        return None
    if key not in metrics.SCAN_KEYS:
        raise HTTPException(400, "Choose a scan")
    return key


def _add_symbols_to_universe(symbols: list[str]) -> dict[str, Any]:
    document = _read_universe()
    for symbol in symbols:
        document = watchlist.add_symbol(document, symbol)
    return _write_universe(document)


@app.post("/api/scan-additions")
def add_scan_additions(body: ScanAdditionUpdate) -> dict[str, Any]:
    """Add a ticker or import symbols into the selected scan (or the universe when none)."""
    scan = _normalize_scan_key(body.scan)
    try:
        symbols: list[str] = []
        if (body.symbol or "").strip():
            cleaned = watchlist.clean_symbol(body.symbol)
            if not cleaned:
                raise watchlist.WatchlistError("Enter a stock or ETF ticker")
            symbols.append(cleaned)
        if (body.text or "").strip():
            symbols.extend(watchlist.symbols_from_text(body.text))
        # de-dupe while keeping order
        seen: set[str] = set()
        unique: list[str] = []
        for symbol in symbols:
            if symbol not in seen:
                unique.append(symbol)
                seen.add(symbol)
        if not unique:
            raise watchlist.WatchlistError("No tickers found")
        universe = _add_symbols_to_universe(unique)
        pins = _load_scan_additions()
        if scan:
            pins = _write_scan_additions(watchlist.pin_symbols(pins, scan, unique))
        return {
            "symbols": unique,
            "count": len(unique),
            "scan": scan,
            "universe_count": universe["count"],
            "scan_additions": pins,
        }
    except watchlist.WatchlistError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/scan-additions/remove")
def remove_scan_addition(body: ScanAdditionRemove) -> dict[str, Any]:
    """Drop a user pin from a scan. Does not rewrite universe.json."""
    scan = _normalize_scan_key(body.scan)
    if not scan:
        raise HTTPException(400, "Choose a scan")
    try:
        pins = _write_scan_additions(watchlist.unpin_symbol(_load_scan_additions(), scan, body.symbol))
    except watchlist.WatchlistError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"scan": scan, "symbol": watchlist.clean_symbol(body.symbol), "scan_additions": pins}


class PreviewRequest(BaseModel):
    side: str = "buy"
    order_type: str = "market"
    tif: str = "day"
    shares: Any = 100
    symbol: str = ""
    price: Any = None


class SendRequest(BaseModel):
    preview_id: str


class CancelRequest(BaseModel):
    order_id: int


class QuickRequest(BaseModel):
    side: str = "buy"
    order_type: str = "market"
    tif: str = "day"
    symbol: str = ""
    risk_percent: Any = None
    risk_dollars: Any = None
    stop: Any = None
    price: Any = None
    auto_be_profit: bool = False


class ManagedCancelRequest(BaseModel):
    id: str = ""


def _order_call(method, *args):
    book = screener.orders
    try:
        return method(*args)
    except OrderError as exc:
        book.notify("error", str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("Order request failed")
        book.notify("error", "Order failed")
        raise HTTPException(status_code=502, detail="Order failed") from exc


@app.post("/api/orders/preview")
def preview_order(body: PreviewRequest) -> dict[str, Any]:
    """Check the ticket and read a quote. Does not call Schwab place_order or the accounts API."""
    return _order_call(screener.orders.preview, body.model_dump())


@app.post("/api/orders/send")
def send_order(body: SendRequest) -> dict[str, Any]:
    """Place the reviewed order. Demo mode returns it and does not call Schwab."""
    return _order_call(screener.orders.send, body.preview_id)


@app.post("/api/orders/quick")
def quick_order(body: QuickRequest) -> dict[str, Any]:
    """Size a bracket for the confirm screen. Does not place. Demo mode does not call Schwab."""
    return _order_call(screener.orders.quick_send, body.model_dump())


@app.get("/api/orders/alerts")
def order_alerts() -> dict[str, Any]:
    return {"alerts": screener.orders.drain_alerts()}


@app.get("/api/orders/open")
def open_orders() -> dict[str, Any]:
    """Working orders on the trading account. Demo mode returns none and does not call Schwab."""
    return _order_call(screener.orders.working_orders)


@app.post("/api/orders/cancel")
def cancel_order(body: CancelRequest) -> dict[str, Any]:
    """Cancel one working order. A filled order is not canceled. Demo mode does not call Schwab."""
    return _order_call(screener.orders.cancel, body.order_id)


@app.get("/api/orders/managed")
def managed_orders() -> dict[str, Any]:
    """Auto B/E & Profit watchers. No Schwab calls."""
    return screener.orders.list_managed()


@app.post("/api/orders/managed/cancel")
def cancel_managed_order(body: ManagedCancelRequest) -> dict[str, Any]:
    """Turn off one Auto B/E watcher. Leaves working stop orders on Schwab alone."""
    return _order_call(screener.orders.cancel_managed, body.id)


@app.get("/api/candles")
def candles(symbol: str = Query(..., min_length=1, max_length=12)) -> dict[str, Any]:
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-/$^]+", symbol):
        raise HTTPException(400, "Bad symbol")
    try:
        return screener.candles(symbol)
    except Exception as exc:
        raise HTTPException(502, f"{symbol}: {exc}") from exc


def _run_login(path: Path, api_key: str, app_secret: str, callback_url: str, manual: bool) -> None:
    """Write one token file. The other app's token is not opened."""
    from schwab import auth

    path.parent.mkdir(parents=True, exist_ok=True)
    args = (api_key, app_secret, callback_url, str(path))
    if manual:
        auth.client_from_manual_flow(*args)
    else:
        auth.client_from_login_flow(*args, callback_timeout=1800.0, interactive=False)
    os.chmod(path, 0o600)
    status = token_status.token_status(token_status.read_login_time(path), datetime.now(ET))
    print(f"Token written to {path}; refresh token expires {status['expires_at']}")
    print("A running screener process picks this file up within a few seconds.")


def login(manual: bool = False) -> None:
    """Market-data app. Browser flow by default; --manual pastes the redirect."""
    key = os.environ.get("SCHWAB_APP_KEY", "").strip()
    secret = os.environ.get("SCHWAB_APP_SECRET", "").strip()
    if not key or not secret:
        raise SystemExit("Set SCHWAB_APP_KEY and SCHWAB_APP_SECRET before python backend.py login")
    callback = os.environ.get("SCHWAB_CALLBACK_URL", "").strip() or "https://127.0.0.1:8182"
    print("This login is the market-data app only. It writes the quote token and does not place orders.")
    _run_login(token_path(), key, secret, callback, manual)


def login_trade(manual: bool = False) -> None:
    """Accounts and Trading app. Writes token-trade.json and leaves the quote token alone."""
    creds = trade_credentials()
    if creds is None:
        raise SystemExit(
            "Set SCHWAB_TRADE_APP_KEY and SCHWAB_TRADE_APP_SECRET before python backend.py login-trade"
        )
    print(
        "This login is the Accounts and Trading app. It writes only the trading token. "
        "Wait until that app is Ready For Use. The quote token is not changed."
    )
    _run_login(trade_token_path(), creds[0], creds[1], trade_callback_url(), manual)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    manual = "--manual" in sys.argv[2:]
    if command == "login":
        login(manual=manual)
    elif command == "login-trade":
        login_trade(manual=manual)
    elif command:
        raise SystemExit(f"Unknown command {command}. Use login, login-trade, or no command to serve.")
    else:
        import uvicorn

        uvicorn.run(
            app,
            host=os.environ.get("SCREENER_HOST", "127.0.0.1"),
            port=int(os.environ.get("SCREENER_PORT", "8000")),
        )
