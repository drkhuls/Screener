"""Equity order ticket. Review does not call Schwab. Send is the only place_order.

The ticket is a side, an order type, a time in force, a share count, and a ticker.
Limit and stop also carry a price. Time in force is two Schwab fields: duration
and session. The public orders API has no overnight session, so EXT, GTC EXT,
EXTO, and GTC EXTO are not offered and are never posted.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

from alerts import dispatch_order_alert
from sources import TRADE_LOGIN_HINT

log = logging.getLogger("screener.orders")

PREVIEW_TTL = 15 * 60
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
HERE = Path(__file__).resolve().parent
MANAGED_PATH = Path(os.environ.get("SCREENER_MANAGED", HERE / "managed_trades.json"))
MANAGED_ACTIVE = {"pending_fill", "watching", "be_moved", "scaled_out"}
# Burst confirm after fill: ~5 × 0.35s ≈ 1.75s per phase (stop / LOD / exit).
PROTECT_CONFIRM_ATTEMPTS = 5
PROTECT_CONFIRM_INTERVAL_SEC = 0.35
# Watcher polls faster while an entry is still awaiting fill + stop confirm.
PROTECT_POLL_SEC = 1.0
WATCH_POLL_SEC = 5.0
DEAD_ORDER_STATUSES = {
    "REJECTED",
    "CANCELED",
    "CANCELLED",
    "EXPIRED",
    "REPLACED",
}
STATUS_LABEL = {
    "pending_fill": "Waiting for fill",
    "watching": "Watching",
    "be_moved": "B/E moved",
    "scaled_out": "3R partial done",
    "stop_confirmed": "Stop confirmed",
    "lod_stop_confirmed": "Stop missing - placed LOD stop",
    "liquidated": "LOD stop failed - liquidated at market",
    "done": "Done",
    "cancelled": "Cancelled",
    "error": "Error",
}

# duration, session, label shown on the details page
TIF = {
    "day": ("DAY", "NORMAL", "Day"),
    "gtc": ("GOOD_TILL_CANCEL", "NORMAL", "GTC"),
    "am": ("DAY", "AM", "AM"),
    "pm": ("DAY", "PM", "PM"),
}
REMOVED_TIF = {"ext", "gtc_ext", "exto", "gtc_exto"}
OPEN_STATUSES = {
    "WORKING",
    "QUEUED",
    "ACCEPTED",
    "PENDING_ACTIVATION",
    "NEW",
    "AWAITING_PARENT_ORDER",
    "AWAITING_CONDITION",
    "AWAITING_STOP_CONDITION",
    "AWAITING_MANUAL_REVIEW",
    "AWAITING_UR_OUT",
    "AWAITING_RELEASE_TIME",
    "PENDING_ACKNOWLEDGEMENT",
    "PENDING_REPLACE",
}
LIMIT_TIF = list(TIF)
DAY_ONLY = ["day"]
ORDER_TYPES = {"market", "limit", "stop"}


class OrderError(Exception):
    """The message is safe to show. It is not a token and not a stack trace."""


@dataclass
class OrderTicket:
    side: str
    order_type: str
    tif: str
    shares: int
    symbol: str
    price: float | None
    duration: str
    session: str
    tif_label: str
    last: float | None = None
    account_hash: str = ""
    account_number: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "order_type": self.order_type,
            "tif": self.tif,
            "tif_label": self.tif_label,
            "shares": self.shares,
            "symbol": self.symbol,
            "price": self.price,
            "duration": self.duration,
            "session": self.session,
            "last": self.last,
        }


def tif_choices(order_type: str) -> list[str]:
    """Market and stop are Day. Limit is Day, GTC, AM, and PM."""
    if order_type == "limit":
        return list(LIMIT_TIF)
    return list(DAY_ONLY)


def normalize_ticket(raw: dict[str, Any]) -> OrderTicket:
    """Validate a ticket. This never reads an account and never places an order."""
    symbol = _ticker(raw.get("symbol") if raw else "")

    side = str(raw.get("side") or "buy").strip().lower()
    if side not in {"buy", "sell"}:
        raise OrderError("Side must be buy or sell")
    order_type = str(raw.get("order_type") or "market").strip().lower()
    if order_type not in ORDER_TYPES:
        raise OrderError("Order type must be market, limit, or stop")
    tif = str(raw.get("tif") or "day").strip().lower()
    if tif in REMOVED_TIF:
        raise OrderError("Extended and overnight time in force are not available")
    if tif not in tif_choices(order_type):
        if order_type == "market":
            raise OrderError("Market orders are Day only")
        if order_type == "stop":
            raise OrderError("Stop orders are Day only")
        raise OrderError("That time in force is only available for limit orders")

    try:
        shares = int(raw.get("shares"))
    except (TypeError, ValueError):
        raise OrderError("Shares must be a whole number") from None
    if shares < 1:
        raise OrderError("Shares must be at least 1")
    if isinstance(raw.get("shares"), float) and not raw["shares"].is_integer():
        raise OrderError("Shares must be a whole number")

    price = None
    if order_type in {"limit", "stop"}:
        try:
            price = round(float(raw.get("price")), 2)
        except (TypeError, ValueError):
            raise OrderError("Enter a price") from None
        if price <= 0:
            raise OrderError("Price must be positive")
    duration, session, label = TIF[tif]
    return OrderTicket(side, order_type, tif, shares, symbol, price, duration, session, label)


def summary(ticket: OrderTicket) -> str:
    side = "Buy" if ticket.side == "buy" else "Sell"
    kind = {"market": "market", "limit": "limit", "stop": "stop"}[ticket.order_type]
    price = ""
    if ticket.order_type == "limit":
        price = f" at ${ticket.price:.2f}"
    elif ticket.order_type == "stop":
        price = f", stop ${ticket.price:.2f}"
    last = f" Last ${ticket.last:.2f}." if ticket.last is not None else ""
    return (
        f"{side} {ticket.shares} {ticket.symbol} {kind}{price}. "
        f"Time in force {ticket.tif_label}. "
        f"Schwab session {ticket.session}, duration {ticket.duration}.{last} "
        "Send this order?"
    )


QUICK_PERCENTS = {
    "1": Decimal("1"),
    "0.5": Decimal("0.5"),
    "0.33": Decimal("0.33"),
    "0.25": Decimal("0.25"),
}
STOP_OFFSET = Decimal("0.10")


@dataclass
class QuickOrder:
    side: str
    order_type: str
    tif: str
    shares: int
    symbol: str
    entry: float
    stop: float
    last: float
    duration: str
    session: str
    risk: float
    auto_be_profit: bool = False
    account_hash: str = ""
    account_number: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "order_type": self.order_type,
            "tif": self.tif,
            "shares": self.shares,
            "symbol": self.symbol,
            "entry": self.entry,
            "stop": self.stop,
            "last": self.last,
            "duration": self.duration,
            "session": self.session,
            "risk": self.risk,
            "auto_be_profit": self.auto_be_profit,
            "r": round(abs(self.entry - self.stop), 4),
        }


def _ticker(value: Any) -> str:
    symbol_text = str(value or "").strip()
    if not symbol_text:
        raise OrderError("Enter a ticker")
    if re.search(r"\s", symbol_text) or any(ch in symbol_text for ch in ",;"):
        raise OrderError("Enter a ticker only, not an order sentence")
    symbol = symbol_text.upper().lstrip("$")
    if not SYMBOL.fullmatch(symbol):
        raise OrderError("Enter a ticker only, not an order sentence")
    return symbol


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return Decimal(str(value).strip())
    except Exception:
        return None


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _quote_price(quote: dict[str, Any], key: str) -> Decimal | None:
    if not isinstance(quote, dict):
        return None
    return _decimal(quote.get(key))


def _quick_inputs(raw: dict[str, Any], quote: dict[str, Any]) -> dict[str, Any]:
    """Side, entry, and stop from the quote. Raises before any account or place call."""
    side = str((raw or {}).get("side") or "buy").strip().lower()
    if side not in {"buy", "sell"}:
        raise OrderError("Side must be buy or sell")
    order_type = str(raw.get("order_type") or "market").strip().lower()
    if order_type not in {"market", "limit"}:
        raise OrderError("Order type must be market or limit")
    tif = str(raw.get("tif") or "day").strip().lower()
    if tif in REMOVED_TIF:
        raise OrderError("Extended and overnight time in force are not available")
    if tif not in {"day", "gtc"}:
        raise OrderError("Time in force must be Day or GTC")
    last = _quote_price(quote, "lastPrice")
    if last is None:
        raise OrderError("No last price for that ticker")
    custom = _decimal(raw.get("stop"))
    if custom is not None:
        if custom <= 0:
            raise OrderError("Stop must be positive")
        stop = _cents(custom)
    elif side == "buy":
        low = _quote_price(quote, "lowPrice")
        if low is None:
            raise OrderError("No low of day for that ticker")
        stop = _cents(low - STOP_OFFSET)
    else:
        high = _quote_price(quote, "highPrice")
        if high is None:
            raise OrderError("No high of day for that ticker")
        stop = _cents(high + STOP_OFFSET)
    if order_type == "limit":
        price = _decimal(raw.get("price"))
        if price is None:
            raise OrderError("Enter a limit price")
        if price <= 0:
            raise OrderError("Price must be positive")
        entry = _cents(price)
    else:
        entry = last
    if side == "buy" and last <= stop:
        raise OrderError("Last price is already through the stop")
    if side == "sell" and last >= stop:
        raise OrderError("Last price is already through the stop")
    duration = "DAY" if tif == "day" else "GOOD_TILL_CANCEL"
    return {
        "side": side,
        "order_type": order_type,
        "tif": tif,
        "symbol": _ticker(raw.get("symbol")),
        "entry": entry,
        "stop": stop,
        "last": last,
        "duration": duration,
    }


def _quick_risk(raw: dict[str, Any], equity: Any) -> Decimal:
    """Dollar risk wins when the box has a number. Otherwise equity times the percent."""
    dollars = _decimal(raw.get("risk_dollars"))
    if dollars is not None:
        if dollars <= 0:
            raise OrderError("Risk must be positive")
        return dollars
    percent = raw.get("risk_percent")
    if isinstance(percent, str):
        percent = percent.strip().rstrip("%")
    key = None
    parsed = _decimal(percent) if percent not in (None, "") else None
    if parsed is not None:
        for name, points in QUICK_PERCENTS.items():
            if parsed == points:
                key = name
                break
        if key is None:
            raise OrderError("Choose a risk")
    if key is None:
        raise OrderError("Choose a risk")
    account = _decimal(equity)
    if account is None or account <= 0:
        raise OrderError("Account equity is missing")
    return account * QUICK_PERCENTS[key] / Decimal("100")


def quick_shares(risk: Decimal, entry: Decimal, stop: Decimal) -> int:
    """floor(risk / abs(entry - stop)). Zero shares are refused."""
    distance = abs(entry - stop)
    if distance == 0:
        raise OrderError("Share size is 0")
    shares = int((risk / distance).to_integral_value(rounding=ROUND_FLOOR))
    if shares < 1:
        raise OrderError("Share size is 0")
    return shares


def _auto_be_flag(raw: dict[str, Any] | None) -> bool:
    value = (raw or {}).get("auto_be_profit")
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def build_quick(raw: dict[str, Any], quote: dict[str, Any], equity: Any) -> QuickOrder:
    """Size a bracket. Does not look up an account and does not place an order."""
    inputs = _quick_inputs(raw, quote)
    risk = _quick_risk(raw, equity)
    shares = quick_shares(risk, inputs["entry"], inputs["stop"])
    return QuickOrder(
        side=inputs["side"],
        order_type=inputs["order_type"],
        tif=inputs["tif"],
        shares=shares,
        symbol=inputs["symbol"],
        entry=float(inputs["entry"]),
        stop=float(inputs["stop"]),
        last=float(inputs["last"]),
        duration=inputs["duration"],
        session="NORMAL",
        risk=float(risk),
        auto_be_profit=_auto_be_flag(raw),
    )


def risk_per_share(entry: float, stop: float) -> float:
    """1R in dollars per share: abs(entry - stop)."""
    return abs(float(entry) - float(stop))


def scale_out_shares(shares: int) -> int:
    """Sell ceil(33% of shares). At least 1 when shares >= 1."""
    total = int(shares)
    if total < 1:
        return 0
    return max(1, math.ceil(total * 0.33))


def favor_r_multiple(last: float, entry: float, stop: float, side: str) -> float:
    """How many R the quote has moved in the trade's favor. Negative means against."""
    one_r = risk_per_share(entry, stop)
    if one_r <= 0:
        return 0.0
    if side == "buy":
        return (float(last) - float(entry)) / one_r
    return (float(entry) - float(last)) / one_r


def auto_be_levels(fill: float, stop: float, side: str) -> dict[str, float]:
    """R and trigger prices from the actual fill. Breakeven is the fill itself."""
    fill_price = float(_cents(Decimal(str(fill))))
    one_r = risk_per_share(fill_price, stop)
    if side == "buy":
        trigger_1r = fill_price + one_r
        trigger_3r = fill_price + 3 * one_r
    else:
        trigger_1r = fill_price - one_r
        trigger_3r = fill_price - 3 * one_r
    return {
        "fill_price": fill_price,
        "r": one_r,
        "breakeven": fill_price,
        "trigger_1r": float(_cents(Decimal(str(trigger_1r)))),
        "trigger_3r": float(_cents(Decimal(str(trigger_3r)))),
    }


def average_fill_price(order: dict[str, Any]) -> float | None:
    """Quantity-weighted average fill from Schwab EXECUTION/FILL legs. None until known."""
    if not isinstance(order, dict):
        return None
    activities = order.get("orderActivityCollection")
    if not isinstance(activities, list):
        return None
    total_qty = Decimal("0")
    total_notional = Decimal("0")
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        if str(activity.get("activityType") or "").upper() != "EXECUTION":
            continue
        if str(activity.get("executionType") or "").upper() != "FILL":
            continue
        legs = activity.get("executionLegs")
        if not isinstance(legs, list):
            continue
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            qty = _decimal(leg.get("quantity"))
            price = _decimal(leg.get("price"))
            if qty is None or price is None or qty <= 0:
                continue
            total_qty += qty
            total_notional += qty * price
    if total_qty <= 0:
        return None
    return float(_cents(total_notional / total_qty))


def quick_summary(plan: QuickOrder) -> str:
    side = "Buy" if plan.side == "buy" else "Sell"
    kind = "market" if plan.order_type == "market" else f"limit ${plan.entry:.2f}"
    tif = "Day" if plan.duration == "DAY" else "GTC"
    text = f"{side} {plan.shares} {plan.symbol} {kind}, stop ${plan.stop:.2f}, {tif}."
    if plan.auto_be_profit:
        text += " Auto B/E & Profit on."
    return text


def quick_confirm(plan: QuickOrder | None, inputs: dict[str, Any], *, auto_be_profit: bool = False) -> str:
    """Details for the confirm screen. Shares and stop are the numbers just calculated."""
    auto = bool(plan.auto_be_profit) if plan is not None else bool(auto_be_profit)
    if plan is not None:
        return quick_summary(plan) + " Send this order?"
    side = "Buy" if inputs["side"] == "buy" else "Sell"
    kind = "market" if inputs["order_type"] == "market" else f"limit ${float(inputs['entry']):.2f}"
    tif = "Day" if inputs["duration"] == "DAY" else "GTC"
    extra = " Auto B/E & Profit on." if auto else ""
    return f"{side} {inputs['symbol']} {kind}, stop ${float(inputs['stop']):.2f}, {tif}.{extra} Send this order?"


def bracket_order(plan: QuickOrder):
    """Entry parent plus a stop-market child. Session is NORMAL. No EXTO."""
    from schwab.orders.common import Duration, EquityInstruction, OrderStrategyType, OrderType, Session
    from schwab.orders.common import first_triggers_second
    from schwab.orders.generic import OrderBuilder

    duration = Duration.DAY if plan.duration == "DAY" else Duration.GOOD_TILL_CANCEL
    parent_side = EquityInstruction.BUY if plan.side == "buy" else EquityInstruction.SELL
    child_side = EquityInstruction.SELL if plan.side == "buy" else EquityInstruction.BUY
    parent_type = OrderType.MARKET if plan.order_type == "market" else OrderType.LIMIT

    def leg(instruction, order_type, *, price: float | None = None, stop: float | None = None):
        builder = OrderBuilder()
        builder.set_session(Session.NORMAL)
        builder.set_duration(duration)
        builder.set_order_type(order_type)
        builder.set_order_strategy_type(OrderStrategyType.SINGLE)
        if price is not None:
            builder.set_price(f"{price:.2f}")
        if stop is not None:
            builder.set_stop_price(f"{stop:.2f}")
        builder.add_equity_leg(instruction, plan.symbol, int(plan.shares))
        return builder

    parent = leg(parent_side, parent_type, price=plan.entry if plan.order_type == "limit" else None)
    child = leg(child_side, OrderType.STOP, stop=plan.stop)
    return first_triggers_second(parent, child)


def managed_stop_order(symbol: str, side: str, shares: int, stop: float):
    """Replacement stop for Auto B/E. GTC so it survives the session while the watcher runs."""
    from schwab.orders.common import Duration, EquityInstruction, OrderStrategyType, OrderType, Session
    from schwab.orders.generic import OrderBuilder

    instruction = EquityInstruction.SELL if side == "buy" else EquityInstruction.BUY
    builder = OrderBuilder()
    builder.set_session(Session.NORMAL)
    builder.set_duration(Duration.GOOD_TILL_CANCEL)
    builder.set_order_type(OrderType.STOP)
    builder.set_order_strategy_type(OrderStrategyType.SINGLE)
    builder.set_stop_price(f"{float(stop):.2f}")
    builder.add_equity_leg(instruction, symbol, int(shares))
    return builder


def managed_market_exit(symbol: str, side: str, shares: int):
    """Partial profit take at +3R."""
    from schwab.orders.common import Duration, EquityInstruction, OrderStrategyType, OrderType, Session
    from schwab.orders.generic import OrderBuilder

    instruction = EquityInstruction.SELL if side == "buy" else EquityInstruction.BUY
    builder = OrderBuilder()
    builder.set_session(Session.NORMAL)
    builder.set_duration(Duration.DAY)
    builder.set_order_type(OrderType.MARKET)
    builder.set_order_strategy_type(OrderStrategyType.SINGLE)
    builder.add_equity_leg(instruction, symbol, int(shares))
    return builder


def _child_stop_id(order: dict[str, Any]) -> int | None:
    """Stop child id nested under a TRIGGER bracket."""
    children = order.get("childOrderStrategies") if isinstance(order, dict) else None
    if not isinstance(children, list):
        return None
    for child in children:
        if not isinstance(child, dict):
            continue
        if str(child.get("orderType") or "").upper() == "STOP":
            try:
                return int(child.get("orderId"))
            except (TypeError, ValueError):
                continue
        nested = _child_stop_id(child)
        if nested is not None:
            return nested
    return None


def order_state(order: dict[str, Any] | None) -> str:
    """Classify a Schwab order: ``live``, ``filled``, ``dead``, or ``unknown``."""
    if not isinstance(order, dict):
        return "unknown"
    status = str(order.get("status") or "").upper()
    if status in OPEN_STATUSES:
        return "live"
    if status == "FILLED":
        return "filled"
    if status in DEAD_ORDER_STATUSES:
        return "dead"
    return "unknown"


def replacement_stop_price(quote: dict[str, Any], side: str) -> float:
    """Protective replacement: LOD for longs, HOD for shorts (at that moment)."""
    if side == "buy":
        low = _quote_price(quote, "lowPrice")
        if low is None:
            raise OrderError("No low of day for that ticker")
        return float(_cents(low))
    high = _quote_price(quote, "highPrice")
    if high is None:
        raise OrderError("No high of day for that ticker")
    return float(_cents(high))


def protect_labels(side: str) -> dict[str, str]:
    """User-facing safety-net phrases. Shorts say HOD instead of LOD."""
    extreme = "LOD" if side == "buy" else "HOD"
    return {
        "stop_confirmed": "Stop confirmed",
        "lod_placed": f"Stop missing - placed {extreme} stop",
        "liquidated": f"{extreme} stop failed - liquidated at market",
        "stopped_out": "Protective stop already filled",
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def equity_order(ticket: OrderTicket):
    """One single-leg equity order. Session and duration come from the time in force."""
    from schwab.orders.common import EquityInstruction, OrderStrategyType, OrderType
    from schwab.orders.generic import OrderBuilder

    instruction = EquityInstruction.BUY if ticket.side == "buy" else EquityInstruction.SELL
    order_type = {"market": OrderType.MARKET, "limit": OrderType.LIMIT, "stop": OrderType.STOP}[ticket.order_type]
    builder = OrderBuilder()
    builder.set_enforce_enums(False)
    builder.set_order_strategy_type(OrderStrategyType.SINGLE)
    builder.set_order_type(order_type)
    builder.set_duration(ticket.duration)
    builder.set_session(ticket.session)
    if ticket.order_type == "limit":
        builder.set_price(f"{ticket.price:.2f}")
    elif ticket.order_type == "stop":
        builder.set_stop_price(f"{ticket.price:.2f}")
    builder.add_equity_leg(instruction, ticket.symbol, int(ticket.shares))
    return builder


def schwab_detail(response: Any) -> str:
    """Schwab's own error text, trimmed. Empty when the body is blank."""
    text = str(getattr(response, "text", "") or "").strip()
    if not text:
        return ""
    try:
        body = response.json()
    except Exception:
        return text[:400]
    if isinstance(body, dict):
        for key in ("message", "error_description", "error", "detail"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:400]
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                for key in ("message", "detail", "title"):
                    value = first.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()[:400]
            if isinstance(first, str) and first.strip():
                return first.strip()[:400]
    return text[:400]


def _check(response: Any, what: str) -> None:
    status = getattr(response, "status_code", 200)
    if status < 400:
        return
    detail = schwab_detail(response)
    if status == 401:
        message = (
            "Schwab accounts returned 401. This trading token cannot read accounts. "
            "The trading app needs Accounts and Trading Production and Ready For Use. "
            + TRADE_LOGIN_HINT
        )
        if detail:
            message = f"{message} {detail}"
        raise OrderError(message)
    message = f"{what} failed ({status})"
    if detail:
        message = f"{message}: {detail}"
    raise OrderError(message)


def read_account(client: Any) -> tuple[str, str]:
    """Account hash for place_order. A 401 is Schwab's error, not a bad ticker."""
    try:
        numbers = client.get_account_numbers()
    except Exception as exc:
        raise OrderError(f"Schwab accounts failed: {exc}") from exc
    _check(numbers, "Schwab accounts")
    try:
        accounts = numbers.json()
    except Exception as exc:
        raise OrderError(f"Schwab accounts failed: {exc}") from exc
    if not isinstance(accounts, list) or not accounts:
        raise OrderError("No Schwab account on this login")
    chosen = accounts[0] if isinstance(accounts[0], dict) else {}
    account_hash = str(chosen.get("hashValue") or "")
    account_number = str(chosen.get("accountNumber") or "")
    if not account_hash:
        raise OrderError("Schwab account hash is missing")
    return account_hash, account_number


def read_equity(client: Any, account_hash: str) -> float:
    """Account equity from the trading client. Used only to size a quick order."""
    try:
        response = client.get_account(account_hash)
    except Exception as exc:
        raise OrderError(f"Schwab accounts failed: {exc}") from exc
    _check(response, "Schwab accounts")
    try:
        body = response.json()
    except Exception as exc:
        raise OrderError(f"Schwab accounts failed: {exc}") from exc
    account = body.get("securitiesAccount") if isinstance(body, dict) else None
    balances = account.get("currentBalances") if isinstance(account, dict) else None
    equity = _decimal((balances or {}).get("equity") if isinstance(balances, dict) else None)
    if equity is None or equity <= 0:
        raise OrderError("Account equity is missing")
    return float(equity)


def order_event(order: dict[str, Any]) -> str | None:
    """``filled`` or ``rejected`` once Schwab finishes the order, else wait."""
    if not isinstance(order, dict):
        return None
    status = order.get("status")
    if status == "FILLED":
        return "filled"
    if status == "REJECTED":
        return "rejected"
    return None


class OrderBook:
    def __init__(
        self,
        *,
        mode: Callable[[], str],
        quote: Callable[[str], dict[str, Any]],
        account: Callable[[], tuple[str, str]],
        place: Callable[[str, Any], Any],
        client: Callable[[], Any] | None = None,
        equity: Callable[[], Any] | None = None,
        managed_path: Path | None = None,
    ):
        self.mode = mode
        self.quote = quote
        self.account = account
        self.place = place
        self.client = client or (lambda: None)
        self.equity = equity or (lambda: (_ for _ in ()).throw(OrderError("Account equity is missing")))
        self.managed_path = Path(managed_path) if managed_path is not None else MANAGED_PATH
        self.lock = threading.Lock()
        self.previews: dict[str, dict[str, Any]] = {}
        self.pending: list[dict[str, str]] = []
        self.watched: list[dict[str, Any]] = []
        self.managed: list[dict[str, Any]] = self._load_managed()

    @classmethod
    def for_screener(cls, screener: Any) -> "OrderBook":
        def quote(symbol: str) -> dict[str, Any]:
            source = screener.source
            if source is None:
                raise OrderError(screener.errors.get("schwab") or "Schwab is not connected")
            try:
                found = source.get_quotes([symbol])
            except Exception as exc:
                raise OrderError(f"Quote for {symbol} failed: {exc}") from exc
            row = found.get(symbol) if isinstance(found, dict) else None
            if not row:
                raise OrderError(f"No quote for {symbol}")
            return row

        def trade_client() -> Any:
            if screener.mode == "demo":
                raise OrderError("Demo mode does not place orders")
            screener.ensure_trade()
            client = screener.trade_client
            if client is None:
                raise OrderError(TRADE_LOGIN_HINT)
            return client

        def account() -> tuple[str, str]:
            if screener.mode == "demo":
                return "demo", "demo"
            return read_account(trade_client())

        def place(account_hash: str, order: Any):
            return trade_client().place_order(account_hash, order)

        def current_trade() -> Any:
            if screener.mode == "demo":
                return None
            screener.ensure_trade()
            return screener.trade_client

        def equity() -> float:
            client = trade_client()
            account_hash, _account_number = read_account(client)
            return read_equity(client, account_hash)

        return cls(
            mode=lambda: screener.mode,
            quote=quote,
            account=account,
            place=place,
            client=current_trade,
            equity=equity,
        )

    def preview(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Check the ticket and read a quote. Does not look up an account or place an order."""
        ticket = normalize_ticket(raw)
        quote = self.quote(ticket.symbol)
        last = quote.get("lastPrice")
        try:
            ticket.last = round(float(last), 2) if last is not None else None
        except (TypeError, ValueError):
            ticket.last = None
        preview_id = secrets.token_hex(8)
        with self.lock:
            self.previews[preview_id] = {"ticket": ticket, "at": time.monotonic()}
        return {
            "preview_id": preview_id,
            "placed": False,
            "summary": summary(ticket),
            "plan": ticket.public(),
        }

    def send(self, preview_id: str) -> dict[str, Any]:
        """Place the reviewed ticket. Demo mode describes it and does not call Schwab."""
        with self.lock:
            item = self.previews.pop(str(preview_id), None)
        if item is None or time.monotonic() - item["at"] > PREVIEW_TTL:
            raise OrderError("Review an order first. Nothing was sent.")
        if item.get("quick"):
            return self._send_quick(preview_id, item)
        ticket: OrderTicket = item["ticket"]
        if self.mode() == "demo":
            message = "Demo mode: order not sent. " + summary(ticket)
            return self._view(ticket, placed=False, mode="demo", alert=self.notify("submit", message))
        try:
            account_hash, account_number = self.account()
        except Exception:
            self._restore(preview_id, item)
            raise
        ticket.account_hash = account_hash
        ticket.account_number = account_number
        try:
            return self._place(ticket)
        except OrderError:
            self._restore(preview_id, item)
            raise

    def quick_send(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Size the bracket and open a confirm. Does not place. Demo mode does not call Schwab."""
        symbol = _ticker((raw or {}).get("symbol"))
        quote = self.quote(symbol)
        inputs = _quick_inputs(raw, quote)
        auto = _auto_be_flag(raw)
        if self.mode() == "demo":
            plan = None
        else:
            plan = build_quick(raw, quote, self.equity())
        summary = quick_confirm(plan, inputs, auto_be_profit=auto)
        preview_id = secrets.token_hex(8)
        with self.lock:
            self.previews[preview_id] = {
                "quick": True,
                "plan": plan,
                "summary": summary,
                "auto_be_profit": auto if plan is None else bool(plan.auto_be_profit),
                "at": time.monotonic(),
            }
        plan_public = plan.public() if plan is not None else {
            "side": inputs["side"],
            "order_type": inputs["order_type"],
            "symbol": symbol,
            "stop": float(inputs["stop"]),
            "entry": float(inputs["entry"]),
            "shares": None,
            "duration": inputs["duration"],
            "session": "NORMAL",
            "auto_be_profit": auto,
            "r": round(abs(float(inputs["entry"]) - float(inputs["stop"])), 4),
        }
        return {
            "preview_id": preview_id,
            "placed": False,
            "mode": "demo" if plan is None else "schwab",
            "summary": summary,
            "plan": plan_public,
        }

    def _send_quick(self, preview_id: str, item: dict[str, Any]) -> dict[str, Any]:
        """Place the bracket whose size and stop were fixed on the confirm screen."""
        plan: QuickOrder | None = item.get("plan")
        if self.mode() == "demo" or plan is None:
            message = "Demo mode: order not sent. " + item["summary"]
            return {
                "placed": False,
                "mode": "demo",
                "order_id": None,
                "summary": message,
                "plan": None if plan is None else plan.public(),
                "alert": self.notify("submit", message),
            }
        try:
            account_hash, account_number = self.account()
        except Exception:
            self._restore(preview_id, item)
            raise
        plan.account_hash = account_hash
        plan.account_number = account_number
        order = bracket_order(plan)
        try:
            response = self.place(account_hash, order)
        except OrderError:
            self._restore(preview_id, item)
            raise
        except Exception as exc:
            self._restore(preview_id, item)
            raise OrderError(f"Schwab order failed: {exc}") from exc
        status = getattr(response, "status_code", 0)
        if status >= 400:
            self._restore(preview_id, item)
            _check(response, "Schwab order")
        order_id = _order_id(getattr(response, "headers", {}) or {})
        if order_id is not None:
            side = "Buy" if plan.side == "buy" else "Sell"
            with self.lock:
                self.watched.append({
                    "order_id": order_id,
                    "account_hash": account_hash,
                    "done": False,
                    "fill_message": f"Filled: {side} {plan.shares} {plan.symbol}.",
                    "reject_message": f"Schwab rejected the {plan.symbol} order.",
                })
            # Every Quick order gets a server-side stop guard (works if the phone closes).
            self._register_managed(plan, order_id)
        message = "Order sent. " + quick_summary(plan)
        if order_id is None:
            message += " Schwab did not return an order id."
        else:
            message += f" Order id {order_id}."
        return {
            "placed": True,
            "mode": "schwab",
            "order_id": order_id,
            "summary": quick_summary(plan),
            "plan": plan.public(),
            "alert": self.notify("submit", message),
        }

    def notify(self, kind: str, message: str, *, enqueue: bool = False) -> dict[str, str]:
        dispatch_order_alert(kind, message)
        alert = {"kind": kind, "message": message}
        if enqueue:
            with self.lock:
                self.pending.append(alert)
        return alert

    def working_orders(self) -> dict[str, Any]:
        """Open orders on the trading account. Demo mode does not call Schwab."""
        if self.mode() == "demo":
            return {"orders": [], "mode": "demo"}
        client = self.client()
        if client is None:
            raise OrderError(TRADE_LOGIN_HINT)
        account_hash, _account_number = self.account()
        try:
            response = client.get_orders_for_account(account_hash, max_results=50)
        except OrderError:
            raise
        except Exception as exc:
            raise OrderError(f"Schwab orders failed: {exc}") from exc
        _check(response, "Schwab orders")
        try:
            body = response.json()
        except Exception as exc:
            raise OrderError(f"Schwab orders failed: {exc}") from exc
        orders = []
        for item in body if isinstance(body, list) else []:
            if not isinstance(item, dict) or item.get("status") not in OPEN_STATUSES:
                continue
            public = _public_order(item)
            if public is not None:
                orders.append(public)
        return {"orders": orders, "mode": "schwab"}

    def cancel(self, order_id: int) -> dict[str, Any]:
        """Cancel one working order. A filled order is left alone. Demo mode does not call Schwab."""
        if self.mode() == "demo":
            raise OrderError("Demo mode does not cancel live orders")
        client = self.client()
        if client is None:
            raise OrderError(TRADE_LOGIN_HINT)
        account_hash, _account_number = self.account()
        try:
            current = client.get_order(int(order_id), account_hash)
        except OrderError:
            raise
        except Exception as exc:
            raise OrderError(f"Schwab order failed: {exc}") from exc
        _check(current, "Schwab order")
        try:
            body = current.json()
        except Exception as exc:
            raise OrderError(f"Schwab order failed: {exc}") from exc
        status = body.get("status") if isinstance(body, dict) else ""
        if status == "FILLED":
            raise OrderError("That order is already filled")
        if status not in OPEN_STATUSES:
            raise OrderError("That order is no longer working")
        try:
            response = client.cancel_order(int(order_id), account_hash)
        except OrderError:
            raise
        except Exception as exc:
            raise OrderError(f"Schwab cancel failed: {exc}") from exc
        if getattr(response, "status_code", 200) >= 400:
            _check(response, "Schwab cancel")
        return {"canceled": True, "order_id": int(order_id)}

    def drain_alerts(self) -> list[dict[str, str]]:
        with self.lock:
            items = list(self.pending)
            self.pending.clear()
        return items

    def watch_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                if self.mode() == "schwab":
                    self.poll_orders()
                    self.poll_managed()
            except Exception as exc:
                log.warning("Order status: %s", exc)
            stop.wait(self._watch_interval())

    def _watch_interval(self) -> float:
        """Poll faster while a Quick entry still needs fill + stop confirmation."""
        with self.lock:
            urgent = any(item.get("status") == "pending_fill" for item in self.managed)
        return PROTECT_POLL_SEC if urgent else WATCH_POLL_SEC

    def poll_orders(self) -> None:
        client = self.client()
        if client is None:
            return
        with self.lock:
            open_orders = [item for item in self.watched if not item["done"]]
        for item in open_orders:
            try:
                response = client.get_order(item["order_id"], item["account_hash"])
            except Exception as exc:
                log.warning("Order %s status: %s", item["order_id"], exc)
                continue
            if getattr(response, "status_code", 200) >= 400:
                continue
            try:
                body = response.json()
            except Exception:
                continue
            event = order_event(body if isinstance(body, dict) else {})
            if event is None:
                continue
            with self.lock:
                if item["done"]:
                    continue
                item["done"] = True
            if event == "filled":
                self.notify("submit", item["fill_message"], enqueue=True)
            else:
                self.notify("error", item["reject_message"], enqueue=True)

    def list_managed(self) -> dict[str, Any]:
        with self.lock:
            trades = [dict(item) for item in self.managed]
        return {"trades": trades, "mode": self.mode()}

    def cancel_managed(self, trade_id: str) -> dict[str, Any]:
        """Stop the position guard / Auto B/E. Leaves working Schwab stop orders alone."""
        with self.lock:
            trade = next((item for item in self.managed if item.get("id") == str(trade_id)), None)
            if trade is None:
                raise OrderError("Position guard not found")
            if trade.get("status") in {"done", "cancelled"}:
                return {"canceled": True, "id": trade["id"], "trade": dict(trade)}
            self._managed_log(trade, "Position guard turned off by user.")
            trade["status"] = "cancelled"
            trade["updated_at"] = _utc_now()
            self._save_managed_locked()
            snapshot = dict(trade)
        self.notify("submit", f"Position guard off for {snapshot['symbol']}.", enqueue=True)
        return {"canceled": True, "id": snapshot["id"], "trade": snapshot}

    def poll_managed(self) -> None:
        """Advance Auto B/E watchers. Safe to call with mock clients in tests."""
        if self.mode() != "schwab":
            return
        client = self.client()
        if client is None:
            return
        with self.lock:
            active = [item for item in self.managed if item.get("status") in MANAGED_ACTIVE]
        for trade in active:
            try:
                self._tick_managed(trade, client)
            except Exception as exc:
                log.warning("Auto B/E %s: %s", trade.get("id"), exc)
                with self.lock:
                    live = self._managed_by_id(trade["id"])
                    if live is None or live.get("status") not in MANAGED_ACTIVE:
                        continue
                    self._managed_log(live, f"Error: {exc}")
                    live["status"] = "error"
                    live["updated_at"] = _utc_now()
                    self._save_managed_locked()
                self.notify("error", f"Auto B/E error on {trade.get('symbol')}: {exc}", enqueue=True)

    def _tick_managed(self, trade: dict[str, Any], client: Any) -> None:
        with self.lock:
            live = self._managed_by_id(trade["id"])
            if live is None or live.get("status") not in MANAGED_ACTIVE:
                return
            status = live["status"]
            snapshot = dict(live)
        if status == "pending_fill":
            self._managed_await_fill(snapshot, client)
            return
        quote = self.quote(snapshot["symbol"])
        last = _quote_price(quote, "lastPrice")
        if last is None:
            return
        fill = snapshot.get("fill_price", snapshot.get("entry"))
        if fill is None:
            # Watching without a real fill price: keep waiting, do not use planned entry.
            return
        multiple = favor_r_multiple(float(last), float(fill), snapshot["stop"], snapshot["side"])
        if not snapshot.get("be_done") and multiple >= 1.0:
            self._managed_move_be(snapshot, client, float(last))
            with self.lock:
                live = self._managed_by_id(snapshot["id"])
                snapshot = dict(live) if live else snapshot
        if snapshot.get("be_done") and not snapshot.get("scale_done") and multiple >= 3.0:
            self._managed_scale_out(snapshot, client, float(last))

    def _managed_await_fill(self, trade: dict[str, Any], client: Any) -> None:
        try:
            response = client.get_order(int(trade["entry_order_id"]), trade["account_hash"])
        except Exception as exc:
            raise OrderError(f"entry status failed: {exc}") from exc
        if getattr(response, "status_code", 200) >= 400:
            return
        try:
            body = response.json()
        except Exception as exc:
            raise OrderError(f"entry status failed: {exc}") from exc
        if not isinstance(body, dict):
            return
        event = order_event(body)
        if event == "rejected":
            with self.lock:
                live = self._managed_by_id(trade["id"])
                if live is None:
                    return
                self._managed_log(live, "Entry rejected; position guard stopped.")
                live["status"] = "error"
                live["protect_status"] = "error"
                live["protect_message"] = "Entry rejected"
                live["updated_at"] = _utc_now()
                self._save_managed_locked()
            return
        if event != "filled":
            return
        fill = average_fill_price(body)
        if fill is None:
            # Status is FILLED but Schwab has not published execution legs yet.
            # Keep waiting; never fall back to the planned entry for R.
            return
        # Confirm the protective stop is live; replace at LOD/HOD or liquidate if not.
        self._protect_after_fill(trade, client, body, float(fill))

    def _protect_after_fill(
        self,
        trade: dict[str, Any],
        client: Any,
        entry_body: dict[str, Any],
        fill: float,
    ) -> None:
        """After entry fill: confirm stop live → LOD/HOD replace → market liquidate."""
        labels = protect_labels(trade["side"])
        account_hash = trade["account_hash"]
        symbol = trade["symbol"]
        side = trade["side"]
        shares = int(trade["shares"])
        planned_stop = float(trade["stop"])
        stop_id = _child_stop_id(entry_body)

        with self.lock:
            live = self._managed_by_id(trade["id"])
            if live is None or live.get("status") != "pending_fill":
                return
            live["fill_price"] = float(_cents(Decimal(str(fill))))
            live["entry"] = live["fill_price"]
            if stop_id is not None:
                live["stop_order_id"] = stop_id
            self._managed_log(live, f"Entry filled at ${live['fill_price']:.2f}; confirming protective stop.")
            live["updated_at"] = _utc_now()
            self._save_managed_locked()
            fill_price = float(live["fill_price"])

        # 1) Confirm bracket child stop is actually working.
        if stop_id is not None:
            state = self._poll_order_state(client, account_hash, int(stop_id))
            log.info("Stop guard %s: child stop %s state=%s", symbol, stop_id, state)
            if state == "live":
                self._complete_protect(
                    trade["id"],
                    fill=fill_price,
                    stop_price=planned_stop,
                    stop_order_id=int(stop_id),
                    protect_status="stop_confirmed",
                    protect_message=labels["stop_confirmed"],
                )
                return
            if state == "filled":
                self._complete_protect(
                    trade["id"],
                    fill=fill_price,
                    stop_price=planned_stop,
                    stop_order_id=int(stop_id),
                    protect_status="stop_confirmed",
                    protect_message=labels["stopped_out"],
                    remaining_shares=0,
                    force_status="done",
                )
                return
            reason = "rejected/canceled" if state == "dead" else "not working"
            self._protect_log(trade["id"], f"Protective stop {reason}; placing day-extreme replacement.")
        else:
            self._protect_log(trade["id"], "Protective stop missing; placing day-extreme replacement.")

        # 2) Replacement stop at LOD (long) or HOD (short).
        try:
            quote = self.quote(symbol)
            replace_price = replacement_stop_price(quote, side)
        except Exception as exc:
            log.warning("Stop guard %s: day extreme quote failed: %s", symbol, exc)
            self._protect_log(trade["id"], f"Could not read day extreme ({exc}); liquidating.")
            self._liquidate_protect(trade["id"], client, account_hash, symbol, side, shares, labels)
            return

        try:
            order = managed_stop_order(symbol, side, shares, replace_price)
            response = self.place(account_hash, order)
        except Exception as exc:
            log.warning("Stop guard %s: LOD/HOD place failed: %s", symbol, exc)
            self._protect_log(trade["id"], f"Replacement stop place failed ({exc}); liquidating.")
            self._liquidate_protect(trade["id"], client, account_hash, symbol, side, shares, labels)
            return
        if getattr(response, "status_code", 0) >= 400:
            detail = schwab_detail(response) or f"HTTP {getattr(response, 'status_code', '?')}"
            self._protect_log(trade["id"], f"Replacement stop rejected ({detail}); liquidating.")
            self._liquidate_protect(trade["id"], client, account_hash, symbol, side, shares, labels)
            return

        new_id = _order_id(getattr(response, "headers", {}) or {})
        if new_id is None:
            self._protect_log(trade["id"], "Replacement stop had no order id; liquidating.")
            self._liquidate_protect(trade["id"], client, account_hash, symbol, side, shares, labels)
            return

        self._protect_log(
            trade["id"],
            f"Placed replacement stop ${replace_price:.2f} (order {new_id}); confirming.",
        )
        state = self._poll_order_state(client, account_hash, int(new_id))
        log.info("Stop guard %s: replacement stop %s state=%s", symbol, new_id, state)
        if state == "live":
            self._complete_protect(
                trade["id"],
                fill=fill_price,
                stop_price=float(replace_price),
                stop_order_id=int(new_id),
                protect_status="lod_stop_confirmed",
                protect_message=labels["lod_placed"],
            )
            return
        if state == "filled":
            self._complete_protect(
                trade["id"],
                fill=fill_price,
                stop_price=float(replace_price),
                stop_order_id=int(new_id),
                protect_status="lod_stop_confirmed",
                protect_message=labels["stopped_out"],
                remaining_shares=0,
                force_status="done",
            )
            return

        self._protect_log(trade["id"], f"Replacement stop not live ({state}); liquidating at market.")
        self._liquidate_protect(trade["id"], client, account_hash, symbol, side, shares, labels)

    def _liquidate_protect(
        self,
        trade_id: str,
        client: Any,
        account_hash: str,
        symbol: str,
        side: str,
        shares: int,
        labels: dict[str, str],
    ) -> None:
        try:
            order = managed_market_exit(symbol, side, shares)
            response = self.place(account_hash, order)
        except Exception as exc:
            self._fail_protect(trade_id, f"Market liquidation failed to send: {exc}")
            return
        if getattr(response, "status_code", 0) >= 400:
            detail = schwab_detail(response) or f"HTTP {getattr(response, 'status_code', '?')}"
            self._fail_protect(trade_id, f"Market liquidation rejected: {detail}")
            return
        exit_id = _order_id(getattr(response, "headers", {}) or {})
        if exit_id is None:
            self._fail_protect(trade_id, "Market liquidation sent but Schwab returned no order id.")
            return
        self._protect_log(trade_id, f"Liquidation market order {exit_id} sent; confirming.")
        state = self._poll_exit_state(client, account_hash, int(exit_id))
        log.info("Stop guard %s: liquidation %s state=%s", symbol, exit_id, state)
        if state in {"filled", "accepted"}:
            with self.lock:
                live = self._managed_by_id(trade_id)
                fill = float(live.get("fill_price") or live.get("entry") or 0) if live else 0.0
                stop = float(live["stop"]) if live and live.get("stop") is not None else fill
            self._complete_protect(
                trade_id,
                fill=fill,
                stop_price=stop,
                stop_order_id=None,
                protect_status="liquidated",
                protect_message=labels["liquidated"],
                remaining_shares=0,
                force_status="liquidated",
                exit_order_id=int(exit_id),
            )
            return
        self._fail_protect(
            trade_id,
            f"Liquidation order {exit_id} not accepted ({state}). Check the position manually.",
        )

    def _poll_order_state(self, client: Any, account_hash: str, order_id: int) -> str:
        """Burst-poll until live/filled/dead, or unknown after short retries."""
        last = "unknown"
        for attempt in range(PROTECT_CONFIRM_ATTEMPTS):
            try:
                response = client.get_order(int(order_id), account_hash)
            except Exception as exc:
                log.warning("Stop guard order %s: %s", order_id, exc)
                last = "unknown"
            else:
                if getattr(response, "status_code", 200) >= 400:
                    last = "unknown"
                else:
                    try:
                        body = response.json()
                    except Exception:
                        body = None
                    last = order_state(body if isinstance(body, dict) else None)
                    if last in {"live", "filled", "dead"}:
                        return last
            if attempt + 1 < PROTECT_CONFIRM_ATTEMPTS:
                time.sleep(PROTECT_CONFIRM_INTERVAL_SEC)
        return last

    def _poll_exit_state(self, client: Any, account_hash: str, order_id: int) -> str:
        """Confirm liquidation accepted or filled within the short window."""
        saw_accepted = False
        for attempt in range(PROTECT_CONFIRM_ATTEMPTS):
            try:
                response = client.get_order(int(order_id), account_hash)
            except Exception as exc:
                log.warning("Stop guard exit %s: %s", order_id, exc)
            else:
                if getattr(response, "status_code", 200) < 400:
                    try:
                        body = response.json()
                    except Exception:
                        body = None
                    state = order_state(body if isinstance(body, dict) else None)
                    if state == "filled":
                        return "filled"
                    if state == "dead":
                        return "rejected"
                    if state == "live":
                        saw_accepted = True
            if attempt + 1 < PROTECT_CONFIRM_ATTEMPTS:
                time.sleep(PROTECT_CONFIRM_INTERVAL_SEC)
        return "accepted" if saw_accepted else "unknown"

    def _complete_protect(
        self,
        trade_id: str,
        *,
        fill: float,
        stop_price: float,
        stop_order_id: int | None,
        protect_status: str,
        protect_message: str,
        remaining_shares: int | None = None,
        force_status: str | None = None,
        exit_order_id: int | None = None,
    ) -> None:
        """Persist fill, live stop (for R), protect status; start Auto B/E when enabled."""
        with self.lock:
            live = self._managed_by_id(trade_id)
            if live is None or live.get("status") != "pending_fill":
                return
            side = live["side"]
            levels = auto_be_levels(fill, stop_price, side)
            live["fill_price"] = levels["fill_price"]
            live["entry"] = levels["fill_price"]
            # R / Auto B/E triggers follow the stop that is actually live.
            live["stop"] = float(stop_price)
            live["r"] = levels["r"]
            live["trigger_1r"] = levels["trigger_1r"]
            live["trigger_3r"] = levels["trigger_3r"]
            live["stop_order_id"] = stop_order_id
            if exit_order_id is not None:
                live["exit_order_id"] = exit_order_id
            if remaining_shares is not None:
                live["remaining_shares"] = int(remaining_shares)
            live["protect_status"] = protect_status
            live["protect_message"] = protect_message
            self._managed_log(live, protect_message + ".")
            if force_status is not None:
                live["status"] = force_status
            elif levels["r"] <= 0:
                live["status"] = "error"
                self._managed_log(live, f"Fill ${levels['fill_price']:.2f} equals stop; guard stopped.")
            elif live.get("auto_be_profit"):
                live["status"] = "watching"
                self._managed_log(
                    live,
                    (
                        f"1R=${levels['r']:.2f}; watching +1R ${levels['trigger_1r']:.2f} "
                        f"/ +3R ${levels['trigger_3r']:.2f}."
                    ),
                )
            elif protect_status == "liquidated":
                live["status"] = "liquidated"
            elif protect_status == "lod_stop_confirmed":
                live["status"] = "lod_stop_confirmed"
            else:
                live["status"] = "stop_confirmed"
            live["updated_at"] = _utc_now()
            self._save_managed_locked()
            symbol = live["symbol"]
            auto = bool(live.get("auto_be_profit"))
            status = live["status"]
        alert_kind = "error" if protect_status == "liquidated" else "submit"
        self.notify(alert_kind, f"{symbol}: {protect_message}.", enqueue=True)
        if auto and status == "watching":
            self.notify("submit", f"Auto B/E watching {symbol}.", enqueue=True)
        log.info("Stop guard %s: %s (status=%s)", symbol, protect_message, status)

    def _protect_log(self, trade_id: str, message: str) -> None:
        with self.lock:
            live = self._managed_by_id(trade_id)
            if live is None:
                return
            self._managed_log(live, message)
            live["updated_at"] = _utc_now()
            self._save_managed_locked()

    def _fail_protect(self, trade_id: str, message: str) -> None:
        with self.lock:
            live = self._managed_by_id(trade_id)
            if live is None:
                return
            self._managed_log(live, message)
            live["status"] = "error"
            live["protect_status"] = "error"
            live["protect_message"] = message
            live["updated_at"] = _utc_now()
            self._save_managed_locked()
            symbol = live.get("symbol") or "?"
        self.notify("error", f"{symbol}: {message}", enqueue=True)

    def _lookup_stop_id(self, trade: dict[str, Any], client: Any) -> int | None:
        if trade.get("stop_order_id") is not None:
            try:
                return int(trade["stop_order_id"])
            except (TypeError, ValueError):
                pass
        try:
            response = client.get_order(int(trade["entry_order_id"]), trade["account_hash"])
            body = response.json() if getattr(response, "status_code", 200) < 400 else {}
        except Exception:
            return None
        return _child_stop_id(body if isinstance(body, dict) else {})

    def _managed_move_be(self, trade: dict[str, Any], client: Any, last: float) -> None:
        stop_id = self._lookup_stop_id(trade, client)
        if stop_id is not None:
            self._cancel_working(client, trade["account_hash"], int(stop_id))
        breakeven = float(trade.get("fill_price", trade["entry"]))
        order = managed_stop_order(trade["symbol"], trade["side"], int(trade["remaining_shares"]), breakeven)
        response = self.place(trade["account_hash"], order)
        if getattr(response, "status_code", 0) >= 400:
            _check(response, "Auto B/E stop")
        new_id = _order_id(getattr(response, "headers", {}) or {})
        with self.lock:
            live = self._managed_by_id(trade["id"])
            if live is None or live.get("be_done") or live.get("status") not in MANAGED_ACTIVE:
                return
            live["stop_order_id"] = new_id
            live["be_done"] = True
            live["status"] = "be_moved"
            self._managed_log(
                live,
                f"+1R at ${last:.2f}: stop moved to breakeven ${breakeven:.2f}.",
            )
            live["updated_at"] = _utc_now()
            self._save_managed_locked()
            message = live["log"][-1]
            symbol = live["symbol"]
        log.info("Auto B/E %s: %s", symbol, message)
        self.notify("submit", f"{symbol}: {message}", enqueue=True)

    def _managed_scale_out(self, trade: dict[str, Any], client: Any, last: float) -> None:
        sell_qty = scale_out_shares(int(trade["shares"]))
        remaining = max(0, int(trade["shares"]) - sell_qty)
        # Keep stop at breakeven (actual fill) for the leftover (clearer than trailing).
        breakeven = float(trade.get("fill_price", trade["entry"]))
        stop_id = self._lookup_stop_id(trade, client)
        if stop_id is not None:
            self._cancel_working(client, trade["account_hash"], int(stop_id))
        exit_order = managed_market_exit(trade["symbol"], trade["side"], sell_qty)
        response = self.place(trade["account_hash"], exit_order)
        if getattr(response, "status_code", 0) >= 400:
            _check(response, "Auto B/E scale-out")
        new_stop_id = None
        if remaining > 0:
            stop = managed_stop_order(trade["symbol"], trade["side"], remaining, breakeven)
            stop_response = self.place(trade["account_hash"], stop)
            if getattr(stop_response, "status_code", 0) >= 400:
                _check(stop_response, "Auto B/E resized stop")
            new_stop_id = _order_id(getattr(stop_response, "headers", {}) or {})
        with self.lock:
            live = self._managed_by_id(trade["id"])
            if live is None or live.get("scale_done") or live.get("status") not in MANAGED_ACTIVE:
                return
            live["remaining_shares"] = remaining
            live["scale_done"] = True
            live["stop_order_id"] = new_stop_id
            live["status"] = "done" if remaining == 0 else "scaled_out"
            self._managed_log(
                live,
                f"+3R at ${last:.2f}: sold {sell_qty}, stop covers {remaining} at breakeven.",
            )
            live["updated_at"] = _utc_now()
            self._save_managed_locked()
            message = live["log"][-1]
            symbol = live["symbol"]
        log.info("Auto B/E %s: %s", symbol, message)
        self.notify("submit", f"{symbol}: {message}", enqueue=True)

    def _cancel_working(self, client: Any, account_hash: str, order_id: int) -> None:
        try:
            current = client.get_order(int(order_id), account_hash)
        except Exception as exc:
            raise OrderError(f"stop status failed: {exc}") from exc
        if getattr(current, "status_code", 200) >= 400:
            _check(current, "Auto B/E stop status")
        try:
            body = current.json()
        except Exception as exc:
            raise OrderError(f"stop status failed: {exc}") from exc
        status = body.get("status") if isinstance(body, dict) else ""
        if status == "FILLED":
            raise OrderError("Stop already filled")
        if status not in OPEN_STATUSES:
            return
        try:
            response = client.cancel_order(int(order_id), account_hash)
        except Exception as exc:
            raise OrderError(f"stop cancel failed: {exc}") from exc
        if getattr(response, "status_code", 200) >= 400:
            _check(response, "Auto B/E stop cancel")

    def _register_managed(self, plan: QuickOrder, entry_order_id: int) -> None:
        auto = bool(plan.auto_be_profit)
        kind = "Auto B/E + stop guard" if auto else "stop guard"
        trade = {
            "id": secrets.token_hex(8),
            "symbol": plan.symbol,
            "side": plan.side,
            "planned_entry": float(plan.entry),
            "entry": None,
            "fill_price": None,
            "planned_stop": float(plan.stop),
            "stop": float(plan.stop),
            "r": None,
            "trigger_1r": None,
            "trigger_3r": None,
            "shares": int(plan.shares),
            "remaining_shares": int(plan.shares),
            "account_hash": plan.account_hash,
            "entry_order_id": int(entry_order_id),
            "stop_order_id": None,
            "status": "pending_fill",
            "protect_status": "pending",
            "protect_message": "Waiting for fill",
            "auto_be_profit": auto,
            "be_done": False,
            "scale_done": False,
            "log": [f"Registered {kind} for {plan.shares} {plan.symbol}; waiting for fill."],
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        with self.lock:
            self.managed.append(trade)
            self._save_managed_locked()
        log.info("Stop guard registered %s entry=%s auto_be=%s", plan.symbol, entry_order_id, auto)

    def _managed_by_id(self, trade_id: str) -> dict[str, Any] | None:
        return next((item for item in self.managed if item.get("id") == trade_id), None)

    def _managed_log(self, trade: dict[str, Any], message: str) -> None:
        trade.setdefault("log", []).append(message)
        log.info("Auto B/E %s: %s", trade.get("symbol"), message)

    def _load_managed(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.managed_path.read_text())
        except FileNotFoundError:
            return []
        except Exception as exc:
            log.warning("managed_trades.json: %s", exc)
            return []
        trades = raw.get("trades") if isinstance(raw, dict) else None
        if not isinstance(trades, list):
            return []
        return [item for item in trades if isinstance(item, dict)]

    def _save_managed_locked(self) -> None:
        path = self.managed_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps({"trades": self.managed}, indent=2) + "\n")
        os.replace(temporary, path)

    def _restore(self, preview_id: str, item: dict[str, Any]) -> None:
        with self.lock:
            self.previews[str(preview_id)] = item

    def _view(self, ticket: OrderTicket, *, placed: bool, mode: str, alert: dict | None = None) -> dict[str, Any]:
        return {
            "placed": placed,
            "mode": mode,
            "order_id": None,
            "summary": summary(ticket),
            "plan": ticket.public(),
            "alert": alert,
        }

    def _place(self, ticket: OrderTicket) -> dict[str, Any]:
        order = equity_order(ticket)
        try:
            response = self.place(ticket.account_hash, order)
        except OrderError:
            raise
        except Exception as exc:
            raise OrderError(f"Schwab order failed: {exc}") from exc
        status = getattr(response, "status_code", 0)
        if status >= 400:
            _check(response, "Schwab order")
        order_id = _order_id(getattr(response, "headers", {}) or {})
        if order_id is not None:
            self._watch(ticket, order_id)
        message = "Order sent. " + summary(ticket)
        if order_id is None:
            message += " Schwab did not return an order id."
        else:
            message += f" Order id {order_id}."
        body = self._view(ticket, placed=True, mode="schwab", alert=self.notify("submit", message))
        body["order_id"] = order_id
        return body

    def _watch(self, ticket: OrderTicket, order_id: int) -> None:
        side = "Buy" if ticket.side == "buy" else "Sell"
        with self.lock:
            self.watched.append(
                {
                    "order_id": order_id,
                    "account_hash": ticket.account_hash,
                    "done": False,
                    "fill_message": f"Filled: {side} {ticket.shares} {ticket.symbol}.",
                    "reject_message": f"Schwab rejected the {ticket.symbol} order.",
                }
            )


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _public_order(order: dict[str, Any]) -> dict[str, Any] | None:
    """Fields shown under order entry. No account hash and no token."""
    legs = order.get("orderLegCollection") or []
    leg = legs[0] if isinstance(legs, list) and legs and isinstance(legs[0], dict) else {}
    instrument = leg.get("instrument") if isinstance(leg.get("instrument"), dict) else {}
    symbol = str(instrument.get("symbol") or "").upper()
    try:
        order_id = int(order.get("orderId"))
    except (TypeError, ValueError):
        return None
    if not symbol:
        return None
    quantity = leg.get("quantity", order.get("quantity"))
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
        quantity = None
    price = _number(order.get("price"))
    if price is None:
        price = _number(order.get("stopPrice"))
    return {
        "order_id": order_id,
        "symbol": symbol,
        "side": str(leg.get("instruction") or ""),
        "order_type": str(order.get("orderType") or ""),
        "quantity": quantity,
        "price": price,
        "status": str(order.get("status") or ""),
    }


def _order_id(headers: Any) -> int | None:
    if not headers:
        return None
    location = headers.get("Location") or headers.get("location") or ""
    match = re.search(r"/orders/(\d+)", str(location))
    return int(match.group(1)) if match else None
