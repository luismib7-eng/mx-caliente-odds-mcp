"""Tests for the Caliente.mx odds MCP Actor.

Offline tests replay real pages captured from sports.caliente.mx on 2026-12-14 (tests/fixtures).
Live tests (marker `live`) call the real site and are skipped automatically when it is unreachable
(the cloud CI used to build this Actor cannot reach the host; run them on a PC or in Apify).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from src import scraper
from src.models import Market, Selection
from src.scraper import (
    TZ_MX,
    BlockedError,
    CalienteClient,
    CalienteOdds,
    NotFoundError,
    QueryError,
    apply_probabilities,
    event_path,
    infer_datetime,
    parse_coupon,
    parse_event,
    parse_market_content,
    parse_nav,
    parse_search,
    utc_to_mx,
)

FX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 14, 0, 40, tzinfo=TZ_MX)


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


EMPTY_SEARCH = (
    '<html><body><div id="main-area"><div class="fragment search_results" data-src_code="SEARCH_RES">'
    "<div class=\"search-header\"><h2>Buscar</h2></div><p>Lo sentimos, no hay resultados para tu búsqueda.</p>"
    "</div></div></body></html>"
)
NOT_FOUND = '<html><body><div id="main-area"><div class="fragment error">ERROR 404 - NO SE HA ENCONTRADO EL ARCHIVO</div></div></body></html>'


# ----------------------------------------------------------------- helpers and odds math


def test_infer_datetime_wraps_year():
    dec = datetime(2026, 12, 30, 12, 0, tzinfo=TZ_MX)
    assert infer_datetime(3, 1, 19, 0, dec).isoformat() == "2027-01-03T19:00:00-06:00"
    jan = datetime(2027, 1, 2, 12, 0, tzinfo=TZ_MX)
    assert infer_datetime(31, 12, 20, 0, jan).isoformat() == "2026-12-31T20:00:00-06:00"


def test_utc_to_mx_and_event_path():
    assert utc_to_mx("2026-12-14 20:00:00") == "2026-12-14T14:00:00-06:00"
    assert utc_to_mx("2026-12-15 01:15:00") == "2026-12-14T19:15:00-06:00"
    assert event_path("34297412") == "/es_MX/e/34297412/x"
    assert event_path("https://sports.caliente.mx/es_MX/e/34297412/Hull-City-vs-Tottenham") == "/es_MX/e/34297412/x"
    assert (
        event_path("https://sports.caliente.mx/es_MX/Premier-League/2026-12-14/Hull-City-vs-Tottenham")
        == "/es_MX/Premier-League/2026-12-14/Hull-City-vs-Tottenham"
    )
    with pytest.raises(QueryError):
        event_path("Hull City")
    with pytest.raises(QueryError):
        event_path("https://example.com/es_MX/e/123456/x")


def test_probabilities_and_incomplete_market():
    m = apply_probabilities(
        Market(market_id="1", name="1X2", selections=[
            Selection(selection_id="a", name="A", odds_decimal=4.10),
            Selection(selection_id="d", name="Empate", odds_decimal=3.60),
            Selection(selection_id="b", name="B", odds_decimal=1.85),
        ])
    )
    assert m.overround_pct == 6.22
    assert [s.implied_probability for s in m.selections] == [0.2439, 0.2778, 0.5405]
    assert round(sum(s.fair_probability for s in m.selections), 3) == 1.0
    assert m.selections[2].fair_odds == pytest.approx(1.965, abs=0.002)
    partial = apply_probabilities(
        Market(market_id="2", name="CS", selections=[
            Selection(selection_id="x", name="1-0", odds_decimal=10.0),
            Selection(selection_id="y", name="2-0", odds_decimal=17.0),
        ])
    )
    assert partial.overround_pct is None and partial.selections[0].fair_probability is None
    assert partial.selections[0].implied_probability == 0.1


# ----------------------------------------------------------------- page parsers (real fixtures)


def test_parse_coupon_us_layout_nfl():
    res = parse_coupon(fx("coupon_nfl.html"), "https://sports.caliente.mx/es_MX/NFL", NOW)
    assert (res.competition, res.sport, res.region, res.total_events) == ("NFL", "Fútbol Americano", "EE.UU", 2)
    ev = res.events[0]
    assert ev.event_id == "34322973" and ev.name == "Pittsburgh Steelers @ Jacksonville Jaguars"
    assert ev.start_time == "2026-12-14T19:15:00-06:00" and ev.total_markets == 333 and ev.is_live is False
    assert ev.url.endswith("/es_MX/NFL/2026-12-14/Pittsburgh-Steelers-vs-Jacksonville-Jaguars")
    spread, total, ml = ev.markets
    assert spread.name == "Hándicap" and [(s.name, s.line, s.odds_american) for s in spread.selections] == [
        ("Pittsburgh Steelers", "+6", "-110"), ("Jacksonville Jaguars", "-6", "-110")]
    assert spread.line is None and spread.overround_pct == 4.77
    assert total.name == "Totales" and total.line == "37.5"
    assert [s.name for s in total.selections] == ["Over", "Under"]
    assert ml.name == "A Ganar" and [s.odds_decimal for s in ml.selections] == [3.30, 1.37]
    assert ml.selections[1].fair_probability == 0.7066
    assert res.events[1].markets[0].selections[0].line == "-12.5"


def test_parse_coupon_1x2_premier_league():
    res = parse_coupon(fx("coupon_epl.html"), "https://sports.caliente.mx/es_MX/Premier-League", NOW)
    assert res.competition == "Inglaterra - Premier League" and res.region == "Reino Unido"
    assert res.market_view == "Partidos" and res.other_market_views["Doble Oportunidad"] == "DBLC"
    assert [e.name for e in res.events] == ["Hull City vs Tottenham", "Brentford vs Newcastle", "Leeds United vs Fulham"]
    ev = res.events[0]
    assert ev.participants == ["Hull City", "Tottenham"] and ev.start_time == "2026-12-14T14:00:00-06:00"
    m = ev.markets[0]
    assert m.name == "Resultado Final (Tiempo Regular)" and m.market_id == "968198939"
    assert [(s.name, s.odds_decimal, s.odds_fractional) for s in m.selections] == [
        ("Hull City", 4.20, "16/5"), ("Empate", 3.50, "5/2"), ("Tottenham", 1.85, "17/20")]
    assert m.overround_pct == 6.44
    assert res.events[1].start_time == "2026-12-19T06:30:00-06:00"


def test_parse_event_soccer_all_market_shapes():
    ev = parse_event(fx("event_soccer.html"), "https://sports.caliente.mx/es_MX/Premier-League/2026-12-14/Hull-City-vs-Tottenham")
    assert ev.event_id == "34297412" and ev.name == "Hull City vs Tottenham" and ev.participants == ["Hull City", "Tottenham"]
    assert ev.sport == "Fútbol" and ev.competition == "Inglaterra - Premier League"
    assert ev.path == ["Fútbol", "Reino Unido", "Inglaterra - Premier League"]
    assert ev.start_time == "2026-12-14T14:00:00-06:00"
    assert ev.market_groups == {"TOPFT": "Apuestas Principales", "TMWIN": "Resultado del Partido", "GLSCR": "Goles"}
    names = [m.name for m in ev.markets]
    assert names[:2] == ["Resultado Final (Tiempo Regular)", "Ambos Equipos Anotan"]
    totals = [m for m in ev.markets if m.name == "Total Goles Over/Under"]
    assert [m.line for m in totals] == ["0.5", "1.5", "2.5", "3.5", "4.5"]
    t25 = totals[2]
    assert [(s.name, s.line, s.odds_decimal) for s in t25.selections] == [("Más de", "2.5", 1.87), ("Menos de", "2.5", 1.90)]
    assert t25.market_id == "968218351" and t25.overround_pct == 6.11
    hcp = [m for m in ev.markets if m.name == "Hándicap Resultado de Partido"]
    assert len(hcp) == 5 and [(s.name, s.line) for s in hcp[0].selections] == [("Hull City", "+1"), ("Empate", "+1"), ("Tottenham", "-1")]
    assert ev.total_markets == 12
    assert [(u.market_id, u.name) for u in ev.unloaded_markets] == [("968198914", "Marcador Correcto")]
    ids = [s.selection_id for m in ev.markets for s in m.selections]
    assert len(ids) == len(set(ids))


def test_parse_event_nfl_game_lines():
    ev = parse_event(fx("event_nfl.html"), "https://sports.caliente.mx/es_MX/NFL/2026-12-14/Pittsburgh-Steelers-vs-Jacksonville-Jaguars")
    assert ev.name == "Pittsburgh Steelers @ Jacksonville Jaguars"
    assert ev.participants == ["Pittsburgh Steelers", "Jacksonville Jaguars"]
    assert ev.start_time == "2026-12-14T19:15:00-06:00" and ev.competition == "NFL"
    assert [m.name for m in ev.markets] == ["Lineas del Juego - Hándicap", "Lineas del Juego - Totales", "Lineas del Juego - A Ganar"]
    assert ev.market_groups == {"TOPAF": "Principales apuestas"}


def test_parse_event_without_markets_is_not_found():
    with pytest.raises(NotFoundError):
        parse_event(NOT_FOUND, "u")


def test_parse_search_and_empty_search():
    res = parse_search(fx("search_tottenham.html"), "Tottenham", NOW)
    assert res.total_events == 2
    e0, e1 = res.events
    assert (e0.event_id, e0.name, e0.sport, e0.competition) == ("34297412", "Hull City vs Tottenham", "Fútbol", "Inglaterra - Premier League")
    assert e0.start_time == "2026-12-14T14:00:00-06:00" and e1.start_time == "2026-12-19T11:30:00-06:00"
    assert e1.participants == ["Liverpool", "Tottenham"] and e1.url.endswith("/2026-12-19/Liverpool-vs-Tottenham")
    assert e0.markets[0].name == "Resultado Final (Tiempo Regular)" and e0.markets[0].overround_pct == 6.22
    empty = parse_search(EMPTY_SEARCH, "zzqxqzz", NOW)
    assert empty.total_events == 0 and empty.events == []


def test_parse_market_content_correct_score():
    markets = parse_market_content(fx("mkt_content_cs.json"), "Marcador Correcto")
    assert len(markets) == 1
    m = markets[0]
    assert m.market_id == "968198914" and m.name == "Marcador Correcto"
    assert [(s.name, s.odds_decimal, s.odds_american) for s in m.selections][:3] == [
        ("1-0", 10.0, "+900"), ("2-0", 17.0, "+1600"), ("2-1", 11.0, "+1000")]
    assert m.overround_pct is None  # only 6 of the scores are listed in this excerpt
    assert parse_market_content({"html": ""}, "x") == []


def test_parse_nav():
    comps = parse_nav(fx("nav.html"))
    assert len(comps) == 19
    nfl = next(c for c in comps if c.name == "NFL")
    assert (nfl.sport_code, nfl.sport, nfl.region, nfl.type_id, nfl.url) == (
        "AMFO", "Fútbol Americano", "EE.UU", "1611", "https://sports.caliente.mx/es_MX/NFL")
    assert any(c.name == "México - Liga MX Femenil" and c.region == "México" for c in comps)
    assert not any(c.sport_code == "HORS" for c in comps)  # race meetings are not competitions


# ----------------------------------------------------------------- client + service with a mock transport


ROUTES = {
    "/es_MX": ("nav.html", 200),
    "/es_MX/NFL": ("coupon_nfl.html", 200),
    "/es_MX/Premier-League": ("coupon_epl.html", 200),
    "/es_MX/Champions-League": ("coupon_epl.html", 200),
    "/es_MX/e/34297412/x": ("event_soccer.html", 200),
    "/es_MX/e/34322973/x": ("event_nfl.html", 200),
    "/web_nr": ("mkt_content_cs.json", 200),
}


def router(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/es_MX/search":
        q = parse_qs(urlsplit(str(request.url)).query).get("s", [""])[0]
        body = fx("search_tottenham.html") if q.lower() == "tottenham" else EMPTY_SEARCH
        return httpx.Response(200, text=body)
    if path in ROUTES:
        name, status = ROUTES[path]
        return httpx.Response(status, text=fx(name))
    return httpx.Response(404, text=NOT_FOUND)


@pytest.fixture
def service():
    return CalienteOdds(CalienteClient(transport=httpx.MockTransport(router), min_interval=0))


async def _nosleep(*_a, **_k):
    return None


async def test_client_sends_tz_cookie_and_caches():
    seen = []

    def handler(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, text=fx("nav.html"))

    client = CalienteClient(transport=httpx.MockTransport(handler), min_interval=0)
    await client.get("/es_MX")
    await client.get("/es_MX")
    assert seen == ["GN_TZ_MODE=A-6"] and client.requests_made == 1
    await client.aclose()


async def test_client_404_and_retry(monkeypatch):
    monkeypatch.setattr(scraper.asyncio, "sleep", _nosleep)
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        return httpx.Response(500, text="oops") if calls["n"] < 3 else httpx.Response(200, text="<html>ok</html>")

    client = CalienteClient(transport=httpx.MockTransport(flaky), min_interval=0)
    page = await client.get("/es_MX/x")
    assert page.text == "<html>ok</html>" and calls["n"] == 3
    with pytest.raises(NotFoundError):
        await CalienteClient(transport=httpx.MockTransport(lambda r: httpx.Response(404, text=NOT_FOUND)), min_interval=0).get("/es_MX/e/1/x")


async def test_client_blocked_falls_back_then_errors(monkeypatch):
    monkeypatch.setattr(scraper.asyncio, "sleep", _nosleep)
    client = CalienteClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(403, text="<title>Just a moment...</title>")), min_interval=0
    )
    used = []

    async def fake_browser(path):
        used.append(path)
        return scraper.Page(403, "u", "<title>Just a moment...</title>")

    monkeypatch.setattr(client, "_fetch_browser_tls", fake_browser)
    with pytest.raises(BlockedError, match="residential proxy"):
        await client.get("/es_MX/NFL")
    assert used  # switched to browser TLS after the first refusal


async def test_resolve_competition(service):
    assert await service.resolve_competition("NFL") == "/es_MX/NFL"
    assert await service.resolve_competition("champions league") == "/es_MX/Champions-League"
    assert await service.resolve_competition("Liga MX Femenil") == "/es_MX/Liga-MX-Femenil"
    assert await service.resolve_competition("1611") == "/es_MX/t/1611/x"
    assert await service.resolve_competition("https://sports.caliente.mx/es_MX/NBA") == "/es_MX/NBA"
    with pytest.raises(QueryError, match="list_competitions"):
        await service.resolve_competition("Liga de Marte")


async def test_service_event_filters_and_collapsed(service):
    ev = await service.event("34297412", market_query="marcador", load_collapsed=True)
    assert [m.name for m in ev.markets] == ["Marcador Correcto"] and ev.unloaded_markets == []
    assert ev.markets[0].selections[0].name == "1-0"
    ev2 = await service.event("https://sports.caliente.mx/es_MX/e/34297412/x", max_markets=3)
    assert ev2.total_markets == 3 and ev2.unloaded_markets[0].name == "Marcador Correcto"
    with pytest.raises(NotFoundError):
        await service.event("99999999")


# ----------------------------------------------------------------- MCP tools end to end (in-process)


@pytest.fixture
def mcp_server(service, monkeypatch):
    from src import main

    charges: list[tuple[str, int]] = []

    async def fake_charge(event_name, count=1, **_kw):
        charges.append((event_name, count))
        limit = int(os.environ.get("TEST_CHARGE_CAP", "1000"))
        return SimpleNamespace(charged_count=min(count, limit), event_charge_limit_reached=count > limit)

    monkeypatch.setattr(main, "svc", service)
    monkeypatch.setattr(main.Actor, "charge", fake_charge)
    monkeypatch.setattr(main, "memory", main.OddsMemory())
    return main.get_server(), charges


async def call(server, tool, args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool(tool, args)).structured_content


async def test_tool_search_events(mcp_server):
    server, charges = mcp_server
    out = await call(server, "search_events", {"query": "Tottenham"})
    assert out["total_events"] == 2 and out["events"][0]["event_id"] == "34297412"
    assert out["events"][0]["markets"][0]["selections"][2]["odds_decimal"] == 1.85
    assert out["checked_at"].endswith("-06:00") and charges == [("event-search", 1)]
    none = await call(server, "search_events", {"query": "zzqxqzz"})
    assert none["total_events"] == 0


async def test_tool_competition_odds_charges_per_event(mcp_server):
    server, charges = mcp_server
    out = await call(server, "get_competition_odds", {"competition": "Champions League", "limit": 2})
    assert out["total_events"] == 3 and len(out["events"]) == 2
    assert charges == [("competition-odds", 2)]


async def test_tool_event_odds_and_line_movement(mcp_server):
    from src import main

    server, charges = mcp_server
    out = await call(server, "get_event_odds", {"event": "34322973"})
    assert out["total_markets"] == 3 and out["markets"][2]["selections"][0]["fair_probability"] == 0.2934
    # Pretend the moneyline was 3.50 for the Steelers earlier: the line shortened to 3.30.
    main.memory.put("34322973", "3123094599", 3.50, "2026-12-13T10:00:00-06:00")
    mv = await call(server, "track_line_movement", {"events": ["34322973", "99999999"]})
    assert mv["events_checked"] == 1 and mv["events_not_found"] == ["99999999"]
    assert mv["selections_compared"] == 6 and mv["first_seen"] == 0
    move = mv["moves"][0]
    assert (move["selection"], move["previous_odds"], move["current_odds"], move["direction"]) == (
        "Pittsburgh Steelers", 3.5, 3.3, "shortened")
    assert move["implied_probability_change"] == pytest.approx(0.0173, abs=1e-4)
    ref = await call(server, "track_line_movement", {"events": ["34322973"], "reference_odds": {"3142788328": 2.0}})
    assert [m["selection"] for m in ref["moves"]] == ["Over"]
    assert charges == [("event-odds", 1), ("line-check", 2), ("line-check", 1)]


async def test_tool_budget_exhausted(mcp_server, monkeypatch):
    server, _ = mcp_server
    monkeypatch.setenv("TEST_CHARGE_CAP", "0")
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="maximum charge"):
        await call(server, "get_event_odds", {"event": "34297412"})


async def test_tool_free_tools(mcp_server):
    server, charges = mcp_server
    comps = await call(server, "list_competitions", {"sport": "Básquetbol"})
    assert comps["total"] == 8 and comps["competitions"][0]["name"] == "NBA"
    info = await call(server, "get_server_info", {})
    assert "event-odds" in info["pricing"] and charges == []


async def test_tool_unknown_competition_is_clear(mcp_server):
    server, _ = mcp_server
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="No competition"):
        await call(server, "get_competition_odds", {"competition": "Liga de Marte"})


async def test_batch_rows_and_charge_limit(service, monkeypatch):
    from src import main

    pushed = []

    async def fake_push(item, charged_event_name=None):
        pushed.append((item, charged_event_name))
        return SimpleNamespace(event_charge_limit_reached=len(pushed) >= 10)

    monkeypatch.setattr(main, "svc", service)
    monkeypatch.setattr(main.Actor, "push_data", fake_push)
    await main.run_batch({"competitions": ["NFL", "Liga de Marte"]})
    assert len(pushed) == 10 and all(ev == "odds-row" for _, ev in pushed)
    row = pushed[0][0]
    assert row["event_id"] == "34322973" and row["market_name"] == "Hándicap" and row["selection"] == "Pittsburgh Steelers"
    assert row["line"] == "+6" and row["odds_decimal"] == 1.909 and row["start_time"] == "2026-12-14T19:15:00-06:00"
    assert set(row) == set(main.OddsRow.model_fields)


# ----------------------------------------------------------------- live (real site)


def _site_reachable() -> bool:
    if os.environ.get("CALIENTE_SKIP_LIVE") == "1":
        return False
    try:
        r = httpx.get(scraper.BASE_URL + "/robots.txt", timeout=8, headers=scraper.HEADERS)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


live = pytest.mark.skipif(not _site_reachable(), reason="sports.caliente.mx not reachable from this network")


@pytest.mark.live
@live
async def test_live_nav_competition_and_event():
    svc = CalienteOdds(CalienteClient())
    try:
        comps = await svc.nav()
        assert len(comps) > 50 and any(c.name == "NFL" for c in comps)
        res = await svc.competition("NFL")
        assert res.total_events >= 1
        ev0 = res.events[0]
        assert ev0.start_time and ev0.start_time.endswith("-06:00")
        assert any(m.selections and m.selections[0].odds_decimal for m in ev0.markets)
        ev = await svc.event(ev0.event_id, max_markets=300)
        assert ev.event_id == ev0.event_id and ev.total_markets >= 3
        assert all(1.0 < s.odds_decimal < 2000 for m in ev.markets for s in m.selections if s.odds_decimal)
        assert any(m.overround_pct and 0 < m.overround_pct < 40 for m in ev.markets)
    finally:
        await svc.client.aclose()


@pytest.mark.live
@live
async def test_live_search_and_not_found():
    svc = CalienteOdds(CalienteClient())
    try:
        res = await svc.search("Real Madrid")
        assert res.total_events >= 1 and res.events[0].event_id.isdigit()
        empty = await svc.search("zzqxqzzqx")
        assert empty.total_events == 0
        with pytest.raises(NotFoundError):
            await svc.event("12345")
    finally:
        await svc.client.aclose()
