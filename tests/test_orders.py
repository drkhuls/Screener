import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import backend  # noqa: E402
from alerts import dispatch_order_alert  # noqa: E402
import orders as orders_mod  # noqa: E402
from orders import (  # noqa: E402
    OrderBook,
    OrderError,
    auto_be_levels,
    average_fill_price,
    bracket_order,
    build_quick,
    equity_order,
    favor_r_multiple,
    managed_market_exit,
    managed_stop_order,
    normalize_ticket,
    protect_labels,
    quick_shares,
    read_account,
    replacement_stop_price,
    scale_out_shares,
    tif_choices,
)


@pytest.fixture(autouse=True)
def _no_alert_destinations(monkeypatch):
    monkeypatch.delenv("ORDER_ALERT_EMAIL", raising=False)
    monkeypatch.delenv("ORDER_ALERT_PHONE", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)


def test_ticker_box_rejects_a_sentence_and_keeps_a_symbol():
    ticket = normalize_ticket({"symbol": "nvda", "shares": 100})
    assert ticket.symbol == "NVDA" and ticket.side == "buy"
    assert ticket.order_type == "market" and ticket.tif == "day"
    assert ticket.session == "NORMAL" and ticket.duration == "DAY"
    with pytest.raises(OrderError, match="ticker only"):
        normalize_ticket({"symbol": "buy NVDA", "shares": 100})


def test_market_and_stop_are_day_only_and_limit_has_the_full_menu():
    assert tif_choices("market") == ["day"]
    assert tif_choices("stop") == ["day"]
    assert tif_choices("limit") == ["day", "gtc", "am", "pm"]
    with pytest.raises(OrderError, match="not available"):
        normalize_ticket({"symbol": "TSLA", "order_type": "limit", "tif": "exto", "shares": 100, "price": 200})
    with pytest.raises(OrderError, match="not available"):
        normalize_ticket({"symbol": "TSLA", "order_type": "limit", "tif": "gtc_ext", "shares": 100, "price": 200})
    with pytest.raises(OrderError, match="Day only"):
        normalize_ticket({"symbol": "TSLA", "order_type": "market", "tif": "gtc", "shares": 100})
    limit = normalize_ticket({"symbol": "TSLA", "order_type": "limit", "tif": "gtc", "shares": 100, "price": 250})
    assert (limit.duration, limit.session) == ("GOOD_TILL_CANCEL", "NORMAL")


def test_limit_and_stop_orders_carry_the_schwab_session():
    built = equity_order(normalize_ticket({
        "symbol": "NVDA", "side": "sell", "order_type": "limit", "tif": "pm", "shares": 110, "price": 140.5,
    })).build()
    assert built["orderType"] == "LIMIT"
    assert built["session"] == "PM" and built["duration"] == "DAY"
    assert "EXTO" not in json.dumps(built)
    assert built["price"] == "140.50"
    assert built["orderLegCollection"][0]["instruction"] == "SELL"
    assert built["orderLegCollection"][0]["quantity"] == 110
    stop = equity_order(normalize_ticket({
        "symbol": "AMD", "order_type": "stop", "shares": 100, "price": 90,
    })).build()
    assert stop["orderType"] == "STOP" and stop["session"] == "NORMAL" and stop["stopPrice"] == "90.00"


def test_removed_tif_is_not_posted():
    for tif in ("ext", "gtc_ext", "exto", "gtc_exto"):
        with pytest.raises(OrderError, match="not available"):
            normalize_ticket({
                "symbol": "NVDA", "side": "buy", "order_type": "limit", "tif": tif, "shares": 100, "price": 180,
            })
    for tif, duration, session in (("day", "DAY", "NORMAL"), ("gtc", "GOOD_TILL_CANCEL", "NORMAL"), ("am", "DAY", "AM"), ("pm", "DAY", "PM")):
        built = equity_order(normalize_ticket({
            "symbol": "NVDA", "side": "buy", "order_type": "limit", "tif": tif, "shares": 100, "price": 180,
        })).build()
        assert built["duration"] == duration and built["session"] == session
        assert "EXTO" not in json.dumps(built) and built["session"] != "SEAMLESS"


def test_account_401_surfaces_the_schwab_error():
    class Response:
        status_code = 401
        text = '{"message":"insufficient_scope"}'

        def json(self):
            return {"message": "insufficient_scope"}

    class Client:
        def get_account_numbers(self):
            return Response()

    with pytest.raises(OrderError, match="401") as caught:
        read_account(Client())
    message = str(caught.value)
    assert "insufficient_scope" in message
    assert "Accounts and Trading Production" in message
    assert "Not a stock or ETF" not in message


def test_review_does_not_place_and_send_is_the_only_schwab_call(monkeypatch):
    monkeypatch.setenv("SCREENER_MODE", "demo")
    calls = {"quotes": 0, "placed": 0}

    def quotes(_self, symbols):
        calls["quotes"] += 1
        return {symbol: {"lastPrice": 140, "lowPrice": 135} for symbol in symbols}

    def place(*_args, **_kwargs):
        calls["placed"] += 1
        raise AssertionError("demo must not place")

    monkeypatch.setattr("sources.DemoSource.get_quotes", quotes)
    monkeypatch.setattr("orders.OrderBook._place", place)
    with TestClient(backend.app) as client:
        html = client.get("/").text
        assert html.index('id="order-entry"') < html.index('id="quick-order"') < html.index('id="managed-trades"') < html.index('id="open-orders"')
        assert 'id="quick-order"' in html and "Quick order" in html and 'id="quick-send"' in html
        assert 'id="quick-toggle"' in html and "screener.quickOpen" in html
        assert 'id="quick-auto-be"' in html and "Auto B/E" in html
        assert "Stop guard" in html and "No active Quick order guards." in html
        assert 'id="chart-full-btn"' in html and "Full screen" in html
        ticket = html[html.index('id="quick-ticket"'):html.index('id="quick-type-market"')]
        assert 'id="quick-side"' in ticket and 'id="quick-symbol"' in ticket and 'id="quick-send"' in ticket
        assert 'data-risk="0.25" aria-pressed="true"' in html
        # Phone tabs: Scans → Charts → Orders (desktop CSS still puts orders under the table).
        assert 'id="mobile-tabs"' in html and 'id="tab-scans"' in html and 'id="tab-charts"' in html and 'id="tab-orders"' in html
        assert html.index('id="tab-scans"') < html.index('id="chart"') < html.index('id="order-entry"')
        assert 'id="order-send"' in html and 'id="order-cancel"' in html
        assert 'id="open-orders"' in html and 'id="chart-exit"' in html
        assert "chart-btn" not in html
        assert "selectTicker" in html
        assert 'id="token-line"' in html and 'id="token-banner"' not in html and 'id="ticker-peek"' not in html
        assert "<h1>Screener</h1>" not in html
        assert "chartSwipeActive" in html and "chart-full" in html
        assert "setupMobileSwipe" not in html and "tabs-track.dragging" not in html
        assert "Prefer horizontal when it clearly leads" not in html
        assert "EXTO" not in html and "GTC EXT" not in html and '["ext"' not in html
        preview = client.post("/api/orders/preview", json={"symbol": "NVDA", "shares": 100})
        assert preview.status_code == 200
        body = preview.json()
        assert body["placed"] is False
        assert body["plan"]["session"] == "NORMAL" and body["plan"]["shares"] == 100
        assert "Send this order?" in body["summary"]
        assert calls["placed"] == 0
        sent = client.post("/api/orders/send", json={"preview_id": body["preview_id"]})
        assert sent.status_code == 200
        payload = sent.json()
        assert payload["placed"] is False and payload["mode"] == "demo"
        assert "Demo mode: order not sent" in payload["alert"]["message"]
        assert calls["placed"] == 0


def test_send_is_the_only_place_and_a_401_stays_a_schwab_error():
    class Response:
        status_code = 201
        headers = {"Location": "https://api.schwabapi.com/trader/v1/accounts/x/orders/42"}
        text = ""

        def json(self):
            return {}

    placed = []

    def account():
        raise OrderError("Schwab accounts returned 401. This token cannot read accounts. insufficient_scope")

    def place(account_hash, order):
        placed.append(order.build())
        return Response()

    book = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: {"lastPrice": 11},
        account=account,
        place=place,
    )
    preview = book.preview({
        "symbol": "NVDA", "shares": 100, "order_type": "limit", "tif": "am", "price": 10,
    })
    assert preview["plan"]["session"] == "AM" and preview["placed"] is False
    with pytest.raises(OrderError, match="insufficient_scope") as caught:
        book.send(preview["preview_id"])
    assert "Not a stock or ETF" not in str(caught.value)
    assert placed == []
    book.account = lambda: ("hash", "123")
    sent = book.send(preview["preview_id"])
    assert sent["placed"] is True and sent["order_id"] == 42
    assert placed[0]["session"] == "AM" and placed[0]["duration"] == "DAY"
    assert "EXTO" not in json.dumps(placed[0])


def _schwab_response(status, body):
    class Response:
        status_code = status
        text = json.dumps(body)

        def json(self):
            return body

    return Response()


def test_cancel_payload_uses_the_trade_client_and_skips_filled_orders():
    calls = []

    class Client:
        def get_orders_for_account(self, account_hash, **_kwargs):
            calls.append(("orders", account_hash))
            return _schwab_response(200, [
                {
                    "orderId": 9,
                    "status": "WORKING",
                    "orderType": "LIMIT",
                    "price": 180.5,
                    "orderLegCollection": [{
                        "instruction": "BUY",
                        "quantity": 100,
                        "instrument": {"symbol": "NVDA", "assetType": "EQUITY"},
                    }],
                },
                {
                    "orderId": 10,
                    "status": "FILLED",
                    "orderType": "MARKET",
                    "orderLegCollection": [{
                        "instruction": "SELL",
                        "quantity": 5,
                        "instrument": {"symbol": "AMD", "assetType": "EQUITY"},
                    }],
                },
            ])

        def get_order(self, order_id, account_hash):
            calls.append(("get", order_id, account_hash))
            status = "FILLED" if order_id == 10 else "WORKING"
            return _schwab_response(200, {"orderId": order_id, "status": status})

        def cancel_order(self, order_id, account_hash):
            calls.append(("cancel", order_id, account_hash))
            return _schwab_response(200, {})

        def get_quotes(self, *_args, **_kwargs):
            raise AssertionError("pending orders must not use quotes")

    book = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: {"lastPrice": 1},
        account=lambda: ("HASH", "1"),
        place=lambda *_args, **_kwargs: None,
        client=lambda: Client(),
    )
    listed = book.working_orders()
    assert listed["orders"] == [{
        "order_id": 9,
        "symbol": "NVDA",
        "side": "BUY",
        "order_type": "LIMIT",
        "quantity": 100,
        "price": 180.5,
        "status": "WORKING",
    }]
    assert book.cancel(9) == {"canceled": True, "order_id": 9}
    assert ("cancel", 9, "HASH") in calls
    with pytest.raises(OrderError, match="filled"):
        book.cancel(10)
    assert ("cancel", 10, "HASH") not in calls


def test_missing_trade_token_and_demo_do_not_cancel_live_orders():
    from sources import TRADE_LOGIN_HINT

    missing = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: {"lastPrice": 1},
        account=lambda: (_ for _ in ()).throw(AssertionError("no account call")),
        place=lambda *_args, **_kwargs: None,
        client=lambda: None,
    )
    with pytest.raises(OrderError, match="login-trade") as caught:
        missing.working_orders()
    assert "401" not in str(caught.value)
    assert TRADE_LOGIN_HINT in str(caught.value)

    def forbidden():
        raise AssertionError("demo must not call Schwab")

    demo = OrderBook(
        mode=lambda: "demo",
        quote=lambda _symbol: {"lastPrice": 1},
        account=forbidden,
        place=forbidden,
        client=forbidden,
    )
    assert demo.working_orders() == {"orders": [], "mode": "demo"}
    with pytest.raises(OrderError, match="does not cancel"):
        demo.cancel(9)


QUICK_QUOTE = {"lastPrice": "100", "lowPrice": "90", "highPrice": "110"}


def test_quick_share_math_and_dollar_risk_replaces_percent():
    from decimal import Decimal

    assert quick_shares(Decimal("100"), Decimal("100"), Decimal("89.90")) == 9
    assert quick_shares(Decimal("50"), Decimal("100"), Decimal("89.90")) == 4
    assert quick_shares(Decimal("33"), Decimal("100"), Decimal("89.90")) == 3
    assert quick_shares(Decimal("25"), Decimal("100"), Decimal("89.90")) == 2
    with pytest.raises(OrderError, match="Share size is 0"):
        quick_shares(Decimal("5"), Decimal("100"), Decimal("89.90"))
    percent = build_quick({"symbol": "NVDA", "side": "buy", "risk_percent": "1"}, QUICK_QUOTE, 10000)
    assert percent.shares == 9 and percent.risk == 100
    dollars = build_quick(
        {"symbol": "NVDA", "side": "buy", "risk_percent": "1", "risk_dollars": "20"},
        QUICK_QUOTE,
        10000,
    )
    assert dollars.shares == 1 and dollars.risk == 20
    half = build_quick({"symbol": "NVDA", "side": "buy", "risk_percent": "0.5"}, QUICK_QUOTE, 10000)
    assert half.shares == 4 and half.risk == 50


def test_default_stops_and_custom_stop_override():
    buy = build_quick({"symbol": "NVDA", "side": "buy", "risk_percent": "1"}, QUICK_QUOTE, 10000)
    sell = build_quick({"symbol": "NVDA", "side": "sell", "risk_percent": "1"}, QUICK_QUOTE, 10000)
    custom = build_quick(
        {"symbol": "NVDA", "side": "buy", "risk_percent": "1", "stop": "95"},
        QUICK_QUOTE,
        10000,
    )
    assert buy.stop == 89.9 and buy.entry == 100
    assert sell.stop == 110.1 and sell.entry == 100
    assert custom.stop == 95 and custom.shares == 20
    built = bracket_order(buy).build()
    assert built == {
        "session": "NORMAL",
        "duration": "DAY",
        "orderType": "MARKET",
        "orderLegCollection": [{
            "instruction": "BUY",
            "instrument": {"assetType": "EQUITY", "symbol": "NVDA"},
            "quantity": 9,
        }],
        "orderStrategyType": "TRIGGER",
        "childOrderStrategies": [{
            "session": "NORMAL",
            "duration": "DAY",
            "orderType": "STOP",
            "stopPrice": "89.90",
            "orderLegCollection": [{
                "instruction": "SELL",
                "instrument": {"assetType": "EQUITY", "symbol": "NVDA"},
                "quantity": 9,
            }],
            "orderStrategyType": "SINGLE",
        }],
    }
    assert "EXTO" not in json.dumps(built)
    sell_built = bracket_order(sell).build()
    assert sell_built["childOrderStrategies"][0]["orderLegCollection"][0]["instruction"] == "BUY"
    assert sell_built["childOrderStrategies"][0]["stopPrice"] == "110.10"
    gtc = build_quick({"symbol": "NVDA", "side": "buy", "tif": "gtc", "risk_percent": "1"}, QUICK_QUOTE, 10000)
    gtc_built = bracket_order(gtc).build()
    assert gtc_built["duration"] == "GOOD_TILL_CANCEL"
    assert gtc_built["childOrderStrategies"][0]["duration"] == "GOOD_TILL_CANCEL"
    assert gtc_built["session"] == "NORMAL"


def test_quick_send_refuses_when_last_is_through_the_stop_and_places_nothing():
    placed = []

    def place(*_args, **_kwargs):
        placed.append(True)
        raise AssertionError("refused order must not be placed")

    book = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: {"lastPrice": "80", "lowPrice": "90", "highPrice": "110"},
        account=lambda: ("HASH", "1"),
        place=place,
        equity=lambda: 10000,
    )
    with pytest.raises(OrderError, match="through the stop"):
        book.quick_send({"symbol": "NVDA", "side": "buy", "risk_percent": "1"})
    with pytest.raises(OrderError, match="through the stop"):
        book.quick_send({"symbol": "NVDA", "side": "sell", "risk_percent": "1", "stop": "70"})
    with pytest.raises(OrderError, match="limit price"):
        book.quick_send({"symbol": "NVDA", "side": "buy", "order_type": "limit", "risk_percent": "1"})
    with pytest.raises(OrderError, match="ticker"):
        book.quick_send({"symbol": "", "risk_percent": "1"})
    assert placed == []

    def capture(account_hash, order):
        placed.append((account_hash, order.build()))

        class Response:
            status_code = 201
            headers = {"Location": "https://api.schwabapi.com/trader/v1/accounts/HASH/orders/55"}

        return Response()

    live = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: QUICK_QUOTE,
        account=lambda: ("HASH", "1"),
        place=capture,
        equity=lambda: 10000,
    )
    reads = {"equity": 0}

    def equity():
        reads["equity"] += 1
        return 10000 if reads["equity"] == 1 else 1

    live.equity = equity
    preview = live.quick_send({"symbol": "nvda", "side": "buy", "risk_percent": "1"})
    assert preview["placed"] is False
    assert preview["plan"]["shares"] == 9 and preview["plan"]["stop"] == 89.9
    assert "9 NVDA" in preview["summary"] and "89.90" in preview["summary"]
    assert placed == []
    sent = live.send(preview["preview_id"])
    assert sent["placed"] is True and sent["plan"]["shares"] == 9
    assert reads["equity"] == 1
    assert placed[0][0] == "HASH"
    assert placed[0][1]["orderStrategyType"] == "TRIGGER"
    assert placed[0][1]["childOrderStrategies"][0]["stopPrice"] == "89.90"
    assert "EXTO" not in json.dumps(placed[0][1])


def test_demo_quick_order_does_not_call_schwab():
    def forbidden(*_args, **_kwargs):
        raise AssertionError("demo must not call Schwab")

    book = OrderBook(
        mode=lambda: "demo",
        quote=lambda _symbol: QUICK_QUOTE,
        account=forbidden,
        place=forbidden,
        client=forbidden,
        equity=forbidden,
    )
    result = book.quick_send({"symbol": "NVDA", "side": "buy", "risk_percent": "1"})
    assert result["placed"] is False and result["mode"] == "demo"
    assert "89.90" in result["summary"] and result["plan"]["stop"] == 89.9
    confirmed = book.send(result["preview_id"])
    assert confirmed["placed"] is False and "not sent" in confirmed["summary"]


def test_email_logs_when_smtp_is_unset_and_sms_is_a_placeholder(caplog, monkeypatch):
    monkeypatch.setenv("ORDER_ALERT_EMAIL", "trader@example.com")
    monkeypatch.setenv("ORDER_ALERT_PHONE", "555-0100")
    with caplog.at_level("INFO"):
        dispatch_order_alert("submit", "Buy 1 TEST at market")
    assert "SMTP unset" in caplog.text
    assert "SMS placeholder" in caplog.text


def _fill_activity(price: float, quantity: float = 9) -> dict:
    return {
        "activityType": "EXECUTION",
        "executionType": "FILL",
        "quantity": quantity,
        "executionLegs": [{"legId": 1, "price": price, "quantity": quantity, "mismarkedQuantity": 0}],
    }


def test_auto_be_math_and_scale_out_rounds_up():
    assert scale_out_shares(1) == 1
    assert scale_out_shares(2) == 1
    assert scale_out_shares(3) == 1
    assert scale_out_shares(4) == 2
    assert scale_out_shares(9) == 3
    assert favor_r_multiple(110.1, 100, 89.9, "buy") == pytest.approx(1.0)
    assert favor_r_multiple(130.3, 100, 89.9, "buy") == pytest.approx(3.0)
    assert favor_r_multiple(89.9, 100, 110.1, "sell") == pytest.approx(1.0)
    levels = auto_be_levels(101.5, 89.9, "buy")
    assert levels["fill_price"] == pytest.approx(101.5)
    assert levels["r"] == pytest.approx(11.6)
    assert levels["breakeven"] == pytest.approx(101.5)
    assert levels["trigger_1r"] == pytest.approx(113.1)
    assert levels["trigger_3r"] == pytest.approx(136.3)
    short_levels = auto_be_levels(98.5, 110.1, "sell")
    assert short_levels["r"] == pytest.approx(11.6)
    assert short_levels["trigger_1r"] == pytest.approx(86.9)
    assert short_levels["trigger_3r"] == pytest.approx(63.7)
    assert average_fill_price({"status": "FILLED"}) is None
    assert average_fill_price({
        "status": "FILLED",
        "orderActivityCollection": [_fill_activity(101.25, 4), _fill_activity(100.75, 6)],
    }) == pytest.approx(100.95)
    auto = build_quick(
        {"symbol": "NVDA", "side": "buy", "risk_percent": "1", "auto_be_profit": True},
        QUICK_QUOTE,
        10000,
    )
    assert auto.auto_be_profit is True and auto.public()["r"] == pytest.approx(10.1)
    stop = managed_stop_order("NVDA", "buy", 6, 100).build()
    assert stop["orderType"] == "STOP" and stop["stopPrice"] == "100.00"
    assert stop["orderLegCollection"][0]["quantity"] == 6
    assert stop["duration"] == "GOOD_TILL_CANCEL"
    exit_order = managed_market_exit("NVDA", "buy", 3).build()
    assert exit_order["orderType"] == "MARKET"
    assert exit_order["orderLegCollection"][0]["instruction"] == "SELL"
    assert exit_order["orderLegCollection"][0]["quantity"] == 3


def test_auto_be_watcher_moves_stop_then_scales_with_mocks(tmp_path):
    placed = []
    next_id = {"value": 500}
    orders = {}
    quotes = {"lastPrice": "100", "lowPrice": "90", "highPrice": "110"}
    # Planned entry is 100; real fill is worse so R / triggers must follow 101.50.
    fill_price = 101.50
    stop_price = 89.90
    levels = auto_be_levels(fill_price, stop_price, "buy")

    class Client:
        def get_order(self, order_id, account_hash):
            assert account_hash == "HASH"
            return _schwab_response(200, orders[int(order_id)])

        def cancel_order(self, order_id, account_hash):
            orders[int(order_id)] = {"orderId": int(order_id), "status": "CANCELED", "orderType": "STOP"}
            return _schwab_response(200, {})

    def place(account_hash, order):
        built = order.build()
        order_id = next_id["value"]
        next_id["value"] += 1
        placed.append((account_hash, built))
        if built.get("orderStrategyType") == "TRIGGER":
            child_id = next_id["value"]
            next_id["value"] += 1
            child = built["childOrderStrategies"][0]
            orders[order_id] = {
                "orderId": order_id,
                "status": "WORKING",
                "orderType": built["orderType"],
                "childOrderStrategies": [{
                    "orderId": child_id,
                    "status": "WORKING",
                    "orderType": child["orderType"],
                    "stopPrice": child.get("stopPrice"),
                }],
            }
            orders[child_id] = {
                "orderId": child_id,
                "status": "WORKING",
                "orderType": child["orderType"],
                "stopPrice": child.get("stopPrice"),
            }
        else:
            orders[order_id] = {
                "orderId": order_id,
                "status": "WORKING",
                "orderType": built["orderType"],
                "stopPrice": built.get("stopPrice"),
                "orderLegCollection": built.get("orderLegCollection"),
            }

        class Response:
            status_code = 201
            headers = {"Location": f"https://api.schwabapi.com/trader/v1/accounts/HASH/orders/{order_id}"}

        return Response()

    book = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: quotes,
        account=lambda: ("HASH", "1"),
        place=place,
        equity=lambda: 10000,
        client=lambda: Client(),
        managed_path=tmp_path / "managed_trades.json",
    )
    preview = book.quick_send({"symbol": "NVDA", "side": "buy", "risk_percent": "1", "auto_be_profit": True})
    assert preview["placed"] is False
    assert "Auto B/E & Profit on" in preview["summary"]
    assert preview["plan"]["auto_be_profit"] is True
    assert placed == []
    sent = book.send(preview["preview_id"])
    assert sent["placed"] is True and sent["order_id"] == 500
    registered = book.list_managed()["trades"][0]
    assert registered["status"] == "pending_fill"
    assert registered["fill_price"] is None and registered["entry"] is None and registered["r"] is None
    assert registered["planned_entry"] == pytest.approx(100.0)
    assert placed[0][1]["orderStrategyType"] == "TRIGGER"

    orders[500]["status"] = "FILLED"
    book.poll_managed()
    assert book.list_managed()["trades"][0]["status"] == "pending_fill"

    orders[500]["orderActivityCollection"] = [_fill_activity(fill_price, 9)]
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["status"] == "watching"
    assert trade["stop_order_id"] == 501
    assert trade["fill_price"] == pytest.approx(fill_price)
    assert trade["entry"] == pytest.approx(fill_price)
    assert trade["r"] == pytest.approx(levels["r"])
    assert trade["trigger_1r"] == pytest.approx(levels["trigger_1r"])
    assert trade["trigger_3r"] == pytest.approx(levels["trigger_3r"])

    quotes["lastPrice"] = f"{levels['trigger_1r']:.2f}"
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["status"] == "be_moved" and trade["be_done"] is True
    assert orders[501]["status"] == "CANCELED"
    be_stop = placed[1][1]
    assert be_stop["orderType"] == "STOP" and be_stop["stopPrice"] == "101.50"
    assert be_stop["orderLegCollection"][0]["quantity"] == 9

    quotes["lastPrice"] = f"{levels['trigger_3r']:.2f}"
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["status"] == "scaled_out" and trade["scale_done"] is True
    assert trade["remaining_shares"] == 6
    scale = placed[2][1]
    assert scale["orderType"] == "MARKET" and scale["orderLegCollection"][0]["quantity"] == 3
    resized = placed[3][1]
    assert resized["orderType"] == "STOP" and resized["stopPrice"] == "101.50"
    assert resized["orderLegCollection"][0]["quantity"] == 6
    assert any("+1R" in line for line in trade["log"])
    assert any("+3R" in line for line in trade["log"])
    assert any("101.50" in line for line in trade["log"])

    canceled = book.cancel_managed(trade["id"])
    assert canceled["canceled"] is True
    assert book.list_managed()["trades"][0]["status"] == "cancelled"
    restored = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: quotes,
        account=lambda: ("HASH", "1"),
        place=place,
        equity=lambda: 10000,
        client=lambda: Client(),
        managed_path=tmp_path / "managed_trades.json",
    )
    assert restored.list_managed()["trades"][0]["status"] == "cancelled"


def test_demo_auto_be_confirm_does_not_call_schwab(tmp_path):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("demo must not call Schwab")

    book = OrderBook(
        mode=lambda: "demo",
        quote=lambda _symbol: QUICK_QUOTE,
        account=forbidden,
        place=forbidden,
        client=forbidden,
        equity=forbidden,
        managed_path=tmp_path / "managed_trades.json",
    )
    preview = book.quick_send({"symbol": "NVDA", "side": "buy", "risk_percent": "1", "auto_be_profit": True})
    assert "Auto B/E & Profit on" in preview["summary"]
    assert preview["plan"]["auto_be_profit"] is True
    confirmed = book.send(preview["preview_id"])
    assert confirmed["placed"] is False
    assert book.list_managed()["trades"] == []


def _protect_book(tmp_path, *, quotes, orders, placed, next_id, side="buy", auto_be=False):
    """OrderBook + fake Schwab client for stop-guard scenarios."""

    class Client:
        def get_order(self, order_id, account_hash):
            assert account_hash == "HASH"
            return _schwab_response(200, orders[int(order_id)])

        def cancel_order(self, order_id, account_hash):
            orders[int(order_id)] = {"orderId": int(order_id), "status": "CANCELED", "orderType": "STOP"}
            return _schwab_response(200, {})

    def place(account_hash, order):
        built = order.build()
        order_id = next_id["value"]
        next_id["value"] += 1
        placed.append((account_hash, built))
        if built.get("orderStrategyType") == "TRIGGER":
            child_id = next_id["value"]
            next_id["value"] += 1
            child = built["childOrderStrategies"][0]
            orders[order_id] = {
                "orderId": order_id,
                "status": "WORKING",
                "orderType": built["orderType"],
                "childOrderStrategies": [{
                    "orderId": child_id,
                    "status": "WORKING",
                    "orderType": child["orderType"],
                    "stopPrice": child.get("stopPrice"),
                }],
            }
            orders[child_id] = {
                "orderId": child_id,
                "status": "WORKING",
                "orderType": child["orderType"],
                "stopPrice": child.get("stopPrice"),
            }
        else:
            orders[order_id] = {
                "orderId": order_id,
                "status": "WORKING",
                "orderType": built["orderType"],
                "stopPrice": built.get("stopPrice"),
                "orderLegCollection": built.get("orderLegCollection"),
            }

        class Response:
            status_code = 201
            headers = {"Location": f"https://api.schwabapi.com/trader/v1/accounts/HASH/orders/{order_id}"}

        return Response()

    book = OrderBook(
        mode=lambda: "schwab",
        quote=lambda _symbol: quotes,
        account=lambda: ("HASH", "1"),
        place=place,
        equity=lambda: 10000,
        client=lambda: Client(),
        managed_path=tmp_path / "managed_trades.json",
    )
    raw = {"symbol": "NVDA", "side": side, "risk_percent": "1"}
    if auto_be:
        raw["auto_be_profit"] = True
    preview = book.quick_send(raw)
    sent = book.send(preview["preview_id"])
    return book, sent


def test_stop_guard_confirms_working_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(orders_mod, "PROTECT_CONFIRM_INTERVAL_SEC", 0)
    placed = []
    next_id = {"value": 700}
    orders = {}
    quotes = dict(QUICK_QUOTE)
    book, sent = _protect_book(tmp_path, quotes=quotes, orders=orders, placed=placed, next_id=next_id)
    assert sent["placed"] is True
    trade = book.list_managed()["trades"][0]
    assert trade["status"] == "pending_fill"
    assert trade["auto_be_profit"] is False
    assert trade["protect_status"] == "pending"

    entry_id = sent["order_id"]
    child_id = entry_id + 1
    orders[entry_id]["status"] = "FILLED"
    orders[entry_id]["orderActivityCollection"] = [_fill_activity(100.0, trade["shares"])]
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["protect_status"] == "stop_confirmed"
    assert trade["protect_message"] == "Stop confirmed"
    assert trade["status"] == "stop_confirmed"
    assert trade["stop_order_id"] == child_id
    assert trade["fill_price"] == pytest.approx(100.0)
    assert any("Stop confirmed" in line for line in trade["log"])
    alerts = book.drain_alerts()
    assert any(a["message"] == "NVDA: Stop confirmed." for a in alerts)


def test_stop_guard_missing_stop_places_lod_and_confirms(tmp_path, monkeypatch):
    monkeypatch.setattr(orders_mod, "PROTECT_CONFIRM_INTERVAL_SEC", 0)
    placed = []
    next_id = {"value": 800}
    orders = {}
    quotes = {"lastPrice": "100", "lowPrice": "91.25", "highPrice": "110"}
    book, sent = _protect_book(tmp_path, quotes=quotes, orders=orders, placed=placed, next_id=next_id)
    entry_id = sent["order_id"]
    child_id = entry_id + 1
    shares = book.list_managed()["trades"][0]["shares"]
    # Entry filled but protective child never went live.
    orders[entry_id]["status"] = "FILLED"
    orders[entry_id]["orderActivityCollection"] = [_fill_activity(100.0, shares)]
    orders[entry_id]["childOrderStrategies"] = []
    orders[child_id]["status"] = "CANCELED"
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["protect_status"] == "lod_stop_confirmed"
    assert trade["protect_message"] == "Stop missing - placed LOD stop"
    assert trade["status"] == "lod_stop_confirmed"
    assert trade["stop"] == pytest.approx(91.25)
    levels = auto_be_levels(100.0, 91.25, "buy")
    assert trade["r"] == pytest.approx(levels["r"])
    assert trade["trigger_1r"] == pytest.approx(levels["trigger_1r"])
    lod = placed[1][1]
    assert lod["orderType"] == "STOP" and lod["stopPrice"] == "91.25"
    assert lod["orderLegCollection"][0]["instruction"] == "SELL"
    assert lod["orderLegCollection"][0]["quantity"] == shares
    assert trade["stop_order_id"] == 802
    alerts = book.drain_alerts()
    assert any("Stop missing - placed LOD stop" in a["message"] for a in alerts)


def test_stop_guard_lod_rejected_liquidates_at_market(tmp_path, monkeypatch):
    monkeypatch.setattr(orders_mod, "PROTECT_CONFIRM_INTERVAL_SEC", 0)
    placed = []
    next_id = {"value": 900}
    orders = {}
    # Entry uses a normal quote; replacement stop is then rejected (e.g. price already through).
    quotes = {"lastPrice": "100", "lowPrice": "90", "highPrice": "110"}
    book, sent = _protect_book(tmp_path, quotes=quotes, orders=orders, placed=placed, next_id=next_id)
    entry_id = sent["order_id"]
    child_id = entry_id + 1
    shares = book.list_managed()["trades"][0]["shares"]
    orders[entry_id]["status"] = "FILLED"
    orders[entry_id]["orderActivityCollection"] = [_fill_activity(100.0, shares)]
    orders[entry_id]["childOrderStrategies"] = []
    orders[child_id]["status"] = "REJECTED"

    # First non-bracket place is the LOD stop → mark rejected when polled.
    original_place = book.place

    def place_and_reject(account_hash, order):
        response = original_place(account_hash, order)
        built = order.build()
        if built.get("orderType") == "STOP":
            oid = int(response.headers["Location"].rsplit("/", 1)[-1])
            orders[oid]["status"] = "REJECTED"
        return response

    book.place = place_and_reject
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["protect_status"] == "liquidated"
    assert trade["status"] == "liquidated"
    assert trade["remaining_shares"] == 0
    assert trade["protect_message"] == "LOD stop failed - liquidated at market"
    assert placed[1][1]["orderType"] == "STOP"
    assert placed[2][1]["orderType"] == "MARKET"
    assert placed[2][1]["orderLegCollection"][0]["instruction"] == "SELL"
    assert placed[2][1]["orderLegCollection"][0]["quantity"] == shares
    alerts = book.drain_alerts()
    assert any(a["kind"] == "error" and "liquidated at market" in a["message"] for a in alerts)


def test_stop_guard_short_mirrors_hod_then_buy_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(orders_mod, "PROTECT_CONFIRM_INTERVAL_SEC", 0)
    placed = []
    next_id = {"value": 1000}
    orders = {}
    quotes = {"lastPrice": "100", "lowPrice": "90", "highPrice": "108.5"}
    book, sent = _protect_book(
        tmp_path, quotes=quotes, orders=orders, placed=placed, next_id=next_id, side="sell"
    )
    entry_id = sent["order_id"]
    child_id = entry_id + 1
    shares = book.list_managed()["trades"][0]["shares"]
    orders[entry_id]["status"] = "FILLED"
    orders[entry_id]["orderActivityCollection"] = [_fill_activity(100.0, shares)]
    del orders[entry_id]["childOrderStrategies"]
    orders[child_id]["status"] = "CANCELED"
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["side"] == "sell"
    assert trade["protect_status"] == "lod_stop_confirmed"
    assert trade["protect_message"] == "Stop missing - placed HOD stop"
    assert trade["stop"] == pytest.approx(108.5)
    assert replacement_stop_price(quotes, "sell") == pytest.approx(108.5)
    assert protect_labels("sell")["lod_placed"] == "Stop missing - placed HOD stop"
    hod = placed[1][1]
    assert hod["orderType"] == "STOP" and hod["stopPrice"] == "108.50"
    assert hod["orderLegCollection"][0]["instruction"] == "BUY"
    levels = auto_be_levels(100.0, 108.5, "sell")
    assert trade["r"] == pytest.approx(levels["r"])
    assert trade["trigger_1r"] == pytest.approx(levels["trigger_1r"])


def test_stop_guard_with_auto_be_uses_lod_stop_for_r(tmp_path, monkeypatch):
    monkeypatch.setattr(orders_mod, "PROTECT_CONFIRM_INTERVAL_SEC", 0)
    placed = []
    next_id = {"value": 1100}
    orders = {}
    quotes = {"lastPrice": "100", "lowPrice": "92", "highPrice": "110"}
    book, sent = _protect_book(
        tmp_path, quotes=quotes, orders=orders, placed=placed, next_id=next_id, auto_be=True
    )
    entry_id = sent["order_id"]
    child_id = entry_id + 1
    shares = book.list_managed()["trades"][0]["shares"]
    fill_price = 101.0
    orders[entry_id]["status"] = "FILLED"
    orders[entry_id]["orderActivityCollection"] = [_fill_activity(fill_price, shares)]
    orders[entry_id]["childOrderStrategies"] = []
    orders[child_id]["status"] = "REJECTED"
    book.poll_managed()
    trade = book.list_managed()["trades"][0]
    assert trade["auto_be_profit"] is True
    assert trade["status"] == "watching"
    assert trade["protect_status"] == "lod_stop_confirmed"
    assert trade["stop"] == pytest.approx(92.0)
    levels = auto_be_levels(fill_price, 92.0, "buy")
    assert trade["r"] == pytest.approx(levels["r"])
    assert trade["trigger_1r"] == pytest.approx(levels["trigger_1r"])
    assert trade["trigger_3r"] == pytest.approx(levels["trigger_3r"])
