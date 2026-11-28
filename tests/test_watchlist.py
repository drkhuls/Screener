import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import backend  # noqa: E402
import metrics  # noqa: E402
import watchlist  # noqa: E402

CURRENT = {
    "groups": {"Indexes": ["SPY", "QQQ"], "Focus": ["NVDA"]},
    "tickers": ["AMD"],
}


def test_parse_watchlist_accepts_comma_space_newline_header_and_junk():
    assert [s for s, _ in watchlist.parse_watchlist("aapl, mu  tsla\nSPY\n")] == [
        "AAPL",
        "MU",
        "TSLA",
        "SPY",
    ]
    assert watchlist.symbols_from_text("aapl\n# skip\nmu, tsla\nnot-a-ticker!!!\nSPY\n") == [
        "AAPL",
        "MU",
        "TSLA",
        "SPY",
    ]
    header = watchlist.symbols_from_text("ticker,group\nAMD,Focus\nTSLA,Focus\nAAPL,\n")
    assert header == ["AMD", "TSLA", "AAPL"]
    with pytest.raises(watchlist.WatchlistError):
        watchlist.parse_watchlist("   \n# nothing\n")


def test_flat_list_replaces_and_merge_keeps_existing_groups():
    replaced = watchlist.apply_watchlist(CURRENT, "aapl\n# skip\nmu, tsla\nSPY\n", "replace")
    assert replaced == {"groups": {}, "tickers": ["AAPL", "MU", "TSLA", "SPY"]}

    merged = watchlist.apply_watchlist(CURRENT, "mu\nNVDA\nBRK.B\n", "merge")
    assert merged["groups"] == CURRENT["groups"]
    assert merged["tickers"] == ["AMD", "MU", "BRK.B"]


def test_csv_group_column_is_kept_and_a_flat_csv_is_not():
    text = "ticker,group\nAMD,Liquid Leaders\nTSLA,Liquid Leaders\nAAPL,\n"
    document = watchlist.apply_watchlist({"groups": {}, "tickers": []}, text, "replace")
    assert document["groups"] == {"Liquid Leaders": ["AMD", "TSLA"]}
    assert document["tickers"] == ["AAPL"]

    flat = watchlist.apply_watchlist(CURRENT, "DIA,IWM\n", "replace")
    assert flat["groups"] == {}
    assert flat["tickers"] == ["DIA", "IWM"]


def test_add_symbol_appends_once_and_rejects_a_derivative():
    added = watchlist.add_symbol(CURRENT, " mu ")
    assert added["tickers"] == ["AMD", "MU"]
    again = watchlist.add_symbol(added, "NVDA")
    assert again["groups"]["Focus"] == ["NVDA"]
    assert "NVDA" not in again["tickers"]
    with pytest.raises(watchlist.WatchlistError):
        watchlist.add_symbol(CURRENT, "/ES")
    with pytest.raises(watchlist.WatchlistError):
        watchlist.apply_watchlist(CURRENT, "   \n# nothing\n", "merge")
    with pytest.raises(watchlist.WatchlistError):
        watchlist.apply_watchlist(CURRENT, "AAPL\n", "append")


def test_dump_round_trip_drops_empty_groups():
    text = watchlist.dump_document({"groups": {"Old": [], "Focus": ["NVDA"]}, "tickers": ["AMD"]})
    assert json.loads(text) == {"groups": {"Focus": ["NVDA"]}, "tickers": ["AMD"]}
    assert watchlist.read_document(text)["groups"] == {"Focus": ["NVDA"]}


def test_pin_and_unpin_symbols_round_trip():
    pins = watchlist.pin_symbols({}, "gapped_up", ["aapl", "TSLA"])
    assert pins == {"gapped_up": ["AAPL", "TSLA"]}
    again = watchlist.pin_symbols(pins, "gapped_up", ["AAPL", "MU"])
    assert again["gapped_up"] == ["AAPL", "TSLA", "MU"]
    removed = watchlist.unpin_symbol(again, "gapped_up", "tsla")
    assert removed["gapped_up"] == ["AAPL", "MU"]
    empty = watchlist.unpin_symbol(removed, "gapped_up", "AAPL")
    empty = watchlist.unpin_symbol(empty, "gapped_up", "MU")
    assert empty == {}
    with pytest.raises(watchlist.WatchlistError):
        watchlist.pin_symbols({}, "not_a_scan", ["AAPL"])
    with pytest.raises(watchlist.WatchlistError):
        watchlist.pin_symbols({}, "gapped_up", ["/ES"])


def test_union_scan_pins_extends_membership_and_counts():
    rows = [
        {"symbol": "AAA", "price": 102, "open": 100, "prev_close": 99, "pct_from_open": 2.0, "rvol": 1.2},
        {"symbol": "BBB", "price": 98, "open": 101, "prev_close": 100, "pct_from_open": -2.97, "rvol": 3.0},
        {"symbol": "PIN", "price": 50, "open": 51, "prev_close": 52, "pct_from_open": -2.0, "rvol": 0.5},
    ]
    members = metrics.scan_members(rows)
    assert "PIN" not in members["gapped_up"]
    unioned = metrics.union_scan_pins(members, {"gapped_up": ["PIN", "AAA", "ZZZ"]}, [r["symbol"] for r in rows])
    assert unioned["gapped_up"] == ["AAA", "BBB", "PIN"]


@pytest.fixture
def demo_client(monkeypatch):
    monkeypatch.setenv("SCREENER_MODE", "demo")
    with TestClient(backend.app) as client:
        yield client


def test_page_has_scan_add_menu_not_upload_controls(demo_client):
    html = demo_client.get("/").text
    assert 'id="watchlist-file"' not in html
    assert 'id="watchlist-replace"' not in html
    assert 'id="watchlist-merge"' not in html
    assert 'id="add-ticker"' not in html
    assert 'id="scan-add"' in html and 'id="scan-add-menu"' in html
    assert 'id="scan-toggle"' in html and 'id="scan-rows"' in html
    assert 'id="scan-clear"' in html and "Show all" in html
    assert "screener.scansOpen" in html
    assert 'id="bw"' in html and ">B&amp;W<" in html
    assert ">Dark mode<" in html and "Dark chart" not in html
    assert 'class="ma-type"' in html and "Show or hide" in html
    assert 'id="order-entry"' in html and 'id="order-side"' in html and 'id="order-send"' in html
    assert "order-mic" not in html
    assert 'id="quick-order"' in html and "Quick order" in html and 'data-risk="0.5"' in html
    assert 'id="quick-toggle"' in html and "screener.quickOpen" in html
    assert 'id="pager"' in html and "PAGE_SIZE = 20" in html
    assert "pageWindow" in html and "pager-label" in html
    assert "Paced RVOL" not in html and "rvol_pace" not in html


def test_scan_additions_pin_persist_and_universe_add(demo_client, tmp_path, monkeypatch):
    universe = tmp_path / "universe.json"
    additions = tmp_path / "scan_additions.json"
    universe.write_text(json.dumps({"groups": {"Indexes": ["SPY"]}, "tickers": ["AMD"]}))
    original_universe = backend.UNIVERSE_PATH
    original_additions = backend.SCAN_ADDITIONS_PATH
    screener = backend.screener
    monkeypatch.setattr(backend, "UNIVERSE_PATH", universe)
    monkeypatch.setattr(backend, "SCAN_ADDITIONS_PATH", additions)
    screener.universe_mtime = 0
    screener.reload_universe()
    try:
        pinned = demo_client.post(
            "/api/scan-additions",
            json={"scan": "gapped_up", "symbol": "mu"},
        )
        assert pinned.status_code == 200
        body = pinned.json()
        assert body["symbols"] == ["MU"]
        assert body["scan"] == "gapped_up"
        assert body["universe_count"] >= 3
        assert "MU" in screener.universe
        assert json.loads(additions.read_text()) == {"gapped_up": ["MU"]}

        imported = demo_client.post(
            "/api/scan-additions",
            json={"scan": "topd_moved_up_since_open", "text": "tsla, aapl\n# skip\n!!!\n12345\n"},
        )
        assert imported.status_code == 200
        assert imported.json()["symbols"] == ["TSLA", "AAPL"]
        assert json.loads(additions.read_text())["topd_moved_up_since_open"] == ["TSLA", "AAPL"]

        data = demo_client.get("/api/screener-data").json()
        assert "MU" in data["summary"]["scans"]["gapped_up"]
        assert data["summary"]["scan_additions"]["gapped_up"] == ["MU"]
        assert data["summary"]["gapped_up"] == len(data["summary"]["scans"]["gapped_up"])

        # No scan selected → universe only; pins file unchanged.
        before_pins = json.loads(additions.read_text())
        fresh = demo_client.post("/api/scan-additions", json={"scan": "", "symbol": "ibm"})
        assert fresh.status_code == 200
        assert fresh.json()["scan"] is None
        assert "IBM" in screener.universe
        assert any(row["symbol"] == "IBM" for row in demo_client.get("/api/screener-data").json()["stocks"])
        assert json.loads(additions.read_text()) == before_pins

        bad = demo_client.post("/api/scan-additions", json={"scan": "gapped_up", "symbol": "/ES"})
        assert bad.status_code == 400 and "ticker" in bad.json()["detail"].lower()

        empty = demo_client.post("/api/scan-additions", json={"scan": "gapped_up", "text": "# none\n"})
        assert empty.status_code == 400

        removed = demo_client.post(
            "/api/scan-additions/remove",
            json={"scan": "gapped_up", "symbol": "mu"},
        )
        assert removed.status_code == 200
        assert "gapped_up" not in json.loads(additions.read_text())
        # Universe entry stays.
        assert "MU" in screener.universe
    finally:
        backend.UNIVERSE_PATH = original_universe
        backend.SCAN_ADDITIONS_PATH = original_additions
        screener.universe_mtime = 0
        screener.reload_universe()


def test_old_universe_replace_endpoint_is_gone(demo_client):
    res = demo_client.post("/api/universe", json={"mode": "replace", "text": "AAPL\n"})
    assert res.status_code == 404
    res = demo_client.post("/api/universe/symbol", json={"symbol": "AAPL"})
    assert res.status_code == 404
