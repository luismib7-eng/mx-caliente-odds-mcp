"""Apify Actor entry point: Caliente.mx sportsbook odds MCP server (Standby) + batch export (normal run).

* Standby (MCP) mode: FastMCP Streamable-HTTP server at /mcp, stateless so any Standby run can
  serve any request (multi-tenant). Paid tools are charged with Actor.charge() using the request
  id from the X-Actor-Request-ID header, before the work is done; when the caller's budget is
  spent the tool refuses with a clear error.
* Normal run (batch) mode: competitions / events / a search from the input -> one flat dataset row
  per outcome, each pushed with Actor.push_data(item, charged_event_name="odds-row"); the loop stops
  as soon as charge_result.event_charge_limit_reached is True.

Read-only: public, logged-out odds pages only. No login, no bet slip, no bets.
"""

from __future__ import annotations

import asyncio
import os
from typing import Annotated

import uvicorn
from apify import Actor
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .models import (
    CompetitionList,
    CompetitionOdds,
    EventOdds,
    EventSummary,
    LineMovementResult,
    Market,
    OddsRow,
    PriceMove,
    SearchResult,
    ServerInfo,
)
from .scraper import (
    CalienteClient,
    CalienteError,
    CalienteOdds,
    QueryError,
    fold,
    now_mx,
)

SERVER_NAME = "mexico-caliente-odds-mcp"
EV_SEARCH = "event-search"
EV_COMP = "competition-odds"
EV_EVENT = "event-odds"
EV_LINE = "line-check"
EV_ROW = "odds-row"
PRICING = {
    EV_SEARCH: "USD 0.003 per search_events call",
    EV_COMP: "USD 0.002 per event returned by get_competition_odds (main lines of each match)",
    EV_EVENT: "USD 0.01 per get_event_odds call (all markets of one match)",
    EV_LINE: "USD 0.003 per event checked by track_line_movement",
    EV_ROW: "USD 0.001 per dataset row (one outcome) in batch runs",
    "list_competitions, get_server_info": "free",
}
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
MEMORY_STORE = "caliente-odds-memory"
MEMORY_KEY = "PRICES"

svc = CalienteOdds(CalienteClient(proxy_url=os.environ.get("CALIENTE_PROXY_URL") or None))


class OddsMemory:
    """Last decimal price this server saw for each (event, selection). Shared by all callers (public
    market data) and persisted to a named key-value store so line movement survives Standby restarts."""

    MAX = 200_000

    def __init__(self) -> None:
        self.data: dict[str, list] = {}
        self.dirty = False

    def get(self, event_id: str, selection_id: str) -> tuple[float | None, str | None]:
        v = self.data.get(f"{event_id}:{selection_id}")
        return (v[0], v[1]) if v else (None, None)

    def put(self, event_id: str, selection_id: str, odds: float | None, at: str) -> None:
        if odds is None:
            return
        key = f"{event_id}:{selection_id}"
        prev = self.data.get(key)
        if prev and prev[0] == odds:
            return
        self.data[key] = [odds, at]
        self.dirty = True
        if len(self.data) > self.MAX:
            for k in list(self.data)[: len(self.data) - self.MAX]:
                del self.data[k]

    def remember(self, event_id: str, markets: list[Market], at: str) -> None:
        for m in markets:
            for s in m.selections:
                self.put(event_id, s.selection_id, s.odds_decimal, at)

    async def load(self) -> None:
        try:
            kv = await Actor.open_key_value_store(name=MEMORY_STORE)
            saved = await kv.get_value(MEMORY_KEY)
            if isinstance(saved, dict):
                self.data = {**saved, **self.data}
        except Exception as exc:  # noqa: BLE001 - memory is best effort
            Actor.log.warning("Odds memory not loaded: %s", exc)

    async def save(self) -> None:
        if not self.dirty:
            return
        try:
            kv = await Actor.open_key_value_store(name=MEMORY_STORE)
            saved = await kv.get_value(MEMORY_KEY)
            merged = {**(saved if isinstance(saved, dict) else {}), **self.data}
            await kv.set_value(MEMORY_KEY, merged)
            self.data, self.dirty = merged, False
        except Exception as exc:  # noqa: BLE001
            Actor.log.warning("Odds memory not saved: %s", exc)


memory = OddsMemory()


async def charge(event: str, count: int = 1) -> int:
    """Charge `count` events for the current MCP request; returns how many were charged (fewer when
    the caller's budget runs out). Raises ToolError when nothing could be charged."""
    if count <= 0:
        return 0
    headers = get_http_headers(include={"x-actor-request-id"})
    request_id = headers.get("x-actor-request-id")
    kwargs = {"count": count}
    if request_id:
        kwargs["request_id"] = request_id
    result = await Actor.charge(event, **kwargs)
    charged = result.charged_count if result.charged_count is not None else count
    if result.event_charge_limit_reached and charged == 0:
        raise ToolError("Your maximum charge for this Actor has been reached. Raise the spending limit in Apify to keep querying.")
    return charged


async def _run(coro):
    try:
        return await coro
    except CalienteError as exc:
        raise ToolError(str(exc)) from exc


def compare(event_id: str, event_name: str, markets: list[Market], refs: dict[str, float], at: str, min_change: float):
    moves: list[PriceMove] = []
    compared = first = 0
    for m in markets:
        for s in m.selections:
            prev, prev_at = memory.get(event_id, s.selection_id)
            if s.selection_id in refs:
                prev, prev_at = refs[s.selection_id], None
            compared += 1
            if prev is None:
                first += 1
            elif s.odds_decimal is not None and abs(s.odds_decimal - prev) >= max(min_change, 1e-9):
                moves.append(
                    PriceMove(
                        event_id=event_id,
                        event_name=event_name,
                        market=m.name,
                        selection=s.name,
                        line=s.line,
                        previous_odds=prev,
                        previous_seen_at=prev_at,
                        current_odds=s.odds_decimal,
                        change=round(s.odds_decimal - prev, 3),
                        implied_probability_change=round(1 / s.odds_decimal - 1 / prev, 4) if prev > 0 and s.odds_decimal > 0 else None,
                        direction="shortened" if s.odds_decimal < prev else "drifted",
                    )
                )
            memory.put(event_id, s.selection_id, s.odds_decimal, at)
    return moves, compared, first


def get_server() -> FastMCP:
    mcp = FastMCP(
        SERVER_NAME,
        version="1.0.0",
        instructions=(
            "Read-only public betting odds (momios) from Caliente.mx, Mexico's largest sportsbook: Liga MX, NFL, NBA, MLB, "
            "Premier League, Champions League, La Liga, boxing, UFC, tennis and more. Every price comes with implied "
            "probability, bookmaker margin (overround) and no-vig fair odds. Start with search_events (team name) or "
            "get_competition_odds (league), then get_event_odds for all markets of one match, and track_line_movement "
            "to see how lines moved. Times are ISO 8601 in Mexico City time (UTC-6). This server cannot place bets."
        ),
    )

    @mcp.custom_route("/", methods=["GET"])
    async def root(request: Request):
        if "x-apify-container-server-readiness-probe" in request.headers:
            return PlainTextResponse("ok")
        return JSONResponse({"server": SERVER_NAME, "mcp_endpoint": "/mcp", "pricing": PRICING})

    @mcp.tool(annotations=READ_ONLY)
    async def search_events(
        query: Annotated[str, Field(min_length=3, description="Team, player or competition, e.g. 'América', 'Chivas', 'Cowboys', 'Real Madrid', 'Canelo'.")],
        limit: Annotated[int, Field(ge=1, le=50, description="Max events returned.")] = 20,
    ) -> SearchResult:
        """Find upcoming and live matches on Caliente.mx by team or player name, with kick-off time (UTC-6),
        competition and the main market (1X2 / moneyline) odds plus implied and fair probabilities."""
        await charge(EV_SEARCH)

        async def work():
            res = await svc.search(query)
            at = now_mx()
            for e in res.events:
                memory.remember(e.event_id, e.markets, at)
            res.events = res.events[:limit]
            return res

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def get_competition_odds(
        competition: Annotated[
            str,
            Field(description="League name (e.g. 'NFL', 'NBA', 'Premier League', 'Champions League', 'Liga MX', 'La Liga'), a Caliente competition id or URL."),
        ],
        market_view: Annotated[
            str | None,
            Field(description="Optional list view code from other_market_views, e.g. DBLC (double chance), BTSC (both teams score), HCTG (total goals)."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=60, description="Max events (each one is charged).")] = 20,
        live_only: Annotated[bool, Field(description="Only matches being played now.")] = False,
    ) -> CompetitionOdds:
        """Odds board of one competition on Caliente.mx: every match with kick-off time and the main lines
        (1X2 for soccer; spread, total and moneyline for US sports) with implied probability, margin and
        no-vig fair odds. Charged per event returned."""

        async def work():
            res = await svc.competition(competition, market_view)
            events = [e for e in res.events if e.is_live] if live_only else res.events
            n = await charge(EV_COMP, min(len(events), limit))
            at = now_mx()
            for e in res.events:
                memory.remember(e.event_id, e.markets, at)
            res.events = events[:n]
            return res

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def get_event_odds(
        event: Annotated[str, Field(description="Event id (e.g. 34297412) or event URL from search_events / get_competition_odds.")],
        market_group: Annotated[
            str | None,
            Field(description="Optional market tab code from market_groups, e.g. TOPFT (main), TMWIN (result), GLSCR (goals), CRNRS (corners), PLAYR (players)."),
        ] = None,
        market_query: Annotated[str | None, Field(description="Keep only markets whose name contains this text, e.g. 'Over/Under', 'Hándicap', 'Ambos'.")] = None,
        load_collapsed: Annotated[bool, Field(description="Also load markets the site fetches on demand (e.g. correct score), up to 10.")] = False,
        max_markets: Annotated[int, Field(ge=1, le=300, description="Max markets returned.")] = 60,
    ) -> EventOdds:
        """All betting markets of one match on Caliente.mx (result, double chance, totals, handicaps, Asian lines,
        both teams to score, player props...) with each outcome's decimal/American/fractional odds, implied
        probability, bookmaker margin and no-vig fair odds."""
        await charge(EV_EVENT)

        async def work():
            ev = await svc.event(event, market_group, market_query, max_markets, load_collapsed)
            memory.remember(ev.event_id, ev.markets, ev.checked_at)
            return ev

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def track_line_movement(
        events: Annotated[list[str], Field(min_length=1, max_length=10, description="1-10 event ids or URLs.")],
        market_group: Annotated[str | None, Field(description="Optional market tab code (default: the event page's main markets).")] = None,
        market_query: Annotated[str | None, Field(description="Only compare markets whose name contains this text.")] = None,
        reference_odds: Annotated[
            dict[str, float] | None,
            Field(description="Optional {selection_id: decimal_odds_you_saw}; otherwise the last price this server saw is used."),
        ] = None,
        min_change: Annotated[float, Field(ge=0, description="Ignore moves smaller than this many decimal-odds points.")] = 0.0,
    ) -> LineMovementResult:
        """Line movement (cambio de momios) on Caliente.mx: re-reads the odds of 1-10 matches and lists every
        outcome whose price shortened or drifted since your reference or since this server last saw it, with
        the change in implied probability. The first call stores a baseline. Charged per event checked."""

        async def work():
            ids = list(dict.fromkeys(str(e).strip() for e in events if str(e).strip()))
            if not ids:
                raise QueryError("Pass at least one event id or URL.")
            n = await charge(EV_LINE, len(ids))
            refs = {str(k): float(v) for k, v in (reference_odds or {}).items()}
            moves: list[PriceMove] = []
            compared = first = checked = 0
            missing: list[str] = []
            for ref in ids[:n]:
                try:
                    ev = await svc.event(ref, market_group, market_query, 300, False)
                except CalienteError:
                    missing.append(ref)
                    continue
                checked += 1
                mv, c, f = compare(ev.event_id, ev.name, ev.markets, refs, ev.checked_at, min_change)
                moves.extend(mv)
                compared += c
                first += f
            moves.sort(key=lambda m: -abs(m.implied_probability_change or 0))
            return LineMovementResult(
                events_checked=checked, events_not_found=missing, selections_compared=compared, moves=moves,
                first_seen=first, checked_at=now_mx(),
            )

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def list_competitions(
        sport: Annotated[str | None, Field(description="Filter by sport, e.g. Fútbol, Fútbol Americano, Básquetbol, Béisbol, Box, UFC, Tenis.")] = None,
        query: Annotated[str | None, Field(description="Words in the competition or country name, e.g. 'México', 'Premier', 'NBA'.")] = None,
        limit: Annotated[int, Field(ge=1, le=400, description="Max competitions returned.")] = 100,
    ) -> CompetitionList:
        """Free. Competitions that currently have open markets on Caliente.mx (sport, country/region, name, id, URL)."""

        async def work():
            comps = await svc.nav()
            rows = comps
            if sport:
                s = fold(sport)
                rows = [c for c in rows if s in fold(c.sport) or s == fold(c.sport_code)]
            if query:
                q = fold(query)
                rows = [c for c in rows if q in fold(f"{c.region} {c.name}")]
            return CompetitionList(total=len(rows), sports=sorted({c.sport for c in comps}), competitions=rows[:limit])

        return await _run(work())

    @mcp.tool(annotations=READ_ONLY)
    async def get_server_info() -> ServerInfo:
        """Free. Data source, price of each tool and how the numbers are computed."""
        return ServerInfo(
            source="Public, logged-out odds pages of sports.caliente.mx (Caliente / Tecnología en Entretenimiento Caliplay), read live with short caching.",
            pricing=PRICING,
            notes=[
                "Odds can change or be suspended at any moment; always confirm on the bookmaker before acting.",
                "implied_probability = 1 / decimal odds; overround_pct = sum of implied probabilities - 1 over the outcomes listed;"
                " fair_probability removes the margin proportionally.",
                "Times are ISO 8601 in UTC-6 (Mexico City). Coupon dates have no year: the closest year to today is used.",
                "Read-only: this server cannot log in, build bet slips or place bets.",
                "Not affiliated with or endorsed by Caliente. Gambling is for adults (18+); play responsibly.",
            ],
            checked_at=now_mx(),
        )

    return mcp


# --------------------------------------------------------------------------- batch mode


def rows_for(e: EventSummary | EventOdds, markets: list[Market], at: str) -> list[OddsRow]:
    rows = []
    for m in markets:
        for s in m.selections:
            rows.append(
                OddsRow(
                    event_id=e.event_id,
                    event_name=e.name,
                    sport=e.sport,
                    competition=e.competition,
                    start_time=e.start_time,
                    is_live=getattr(e, "is_live", False),
                    market_id=m.market_id,
                    market_name=m.name,
                    selection_id=s.selection_id,
                    selection=s.name,
                    line=s.line,
                    odds_decimal=s.odds_decimal,
                    odds_american=s.odds_american,
                    implied_probability=s.implied_probability,
                    fair_probability=s.fair_probability,
                    overround_pct=m.overround_pct,
                    event_url=e.url,
                    checked_at=at,
                )
            )
    return rows


async def run_batch(inp: dict) -> None:
    events_in = [str(e) for e in inp.get("events") or [] if str(e).strip()]
    query = (inp.get("searchQuery") or "").strip()
    mode = inp.get("mode") or ("events" if events_in else "search" if query else "competitions")
    max_rows = int(inp.get("maxRows") or 500)
    rows: list[OddsRow] = []
    at = now_mx()
    if mode == "events":
        for ref in events_in:
            try:
                ev = await svc.event(
                    ref, inp.get("marketGroup"), inp.get("marketQuery"), int(inp.get("maxMarketsPerEvent") or 60),
                    bool(inp.get("loadCollapsed")),
                )
            except CalienteError as exc:
                Actor.log.warning("Event %s skipped: %s", ref, exc)
                continue
            rows.extend(rows_for(ev, ev.markets, ev.checked_at))
            if len(rows) >= max_rows:
                break
    elif mode == "search":
        res = await svc.search(query or "America")
        for e in res.events:
            rows.extend(rows_for(e, e.markets, at))
    else:
        for comp in inp.get("competitions") or ["NFL", "NBA", "Premier League"]:
            try:
                res = await svc.competition(comp, inp.get("marketView"))
            except CalienteError as exc:
                Actor.log.warning("Competition %s skipped: %s", comp, exc)
                continue
            for e in res.events:
                if inp.get("liveOnly") and not e.is_live:
                    continue
                rows.extend(rows_for(e, e.markets, at))
            if len(rows) >= max_rows:
                break
    pushed = 0
    for row in rows[:max_rows]:
        charge_result = await Actor.push_data(row.model_dump(), charged_event_name=EV_ROW)
        pushed += 1
        if charge_result and charge_result.event_charge_limit_reached:
            Actor.log.info("Charge limit reached after %d rows; stopping cleanly.", pushed)
            break
    Actor.log.info("Pushed %d odds rows (%s mode, %d HTTP requests).", pushed, mode, svc.client.requests_made)


async def _memory_flusher() -> None:
    while True:
        await asyncio.sleep(300)
        await memory.save()


async def _configure_proxy(inp: dict) -> None:
    cfg = inp.get("proxyConfiguration")
    if not cfg or not (cfg.get("useApifyProxy") or cfg.get("proxyUrls")):
        return
    proxy = await Actor.create_proxy_configuration(actor_proxy_input=cfg)
    if proxy:
        svc.client.proxy_url = await proxy.new_url()
        Actor.log.info("Using proxy for sports.caliente.mx requests.")


async def main() -> None:
    async with Actor:
        inp = await Actor.get_input() or {}
        await _configure_proxy(inp)
        try:
            if Actor.configuration.meta_origin != "STANDBY" and os.environ.get("CALIENTE_FORCE_MCP") != "1":
                await run_batch(inp)
                return
            await memory.load()
            asyncio.create_task(_memory_flusher())
            port = int(os.environ.get("APIFY_CONTAINER_PORT") or Actor.configuration.web_server_port or 3000)
            app = get_server().http_app(transport="streamable-http", stateless_http=True)
            Actor.log.info("MCP server listening on :%d/mcp (started %s)", port, now_mx())
            await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="info")).serve()  # noqa: S104
        finally:
            await memory.save()
            await svc.client.aclose()
