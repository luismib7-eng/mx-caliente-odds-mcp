"""Pydantic v2 output models for the Caliente.mx odds MCP server and batch mode.

Times are ISO 8601 in Mexico Central Time (UTC-6, e.g. 2026-12-14T14:00:00-06:00).
Odds are given in decimal, American and fractional formats exactly as published by the site;
probabilities are fractions between 0 and 1.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class Selection(BaseModel):
    selection_id: str
    name: str = Field(description="Outcome as shown by Caliente, e.g. 'Tottenham', 'Empate', 'Más de', 'Over'.")
    line: str | None = Field(None, description="Handicap or total line for this outcome, e.g. '+6', '2.5', '0 / +0.5'.")
    odds_decimal: float | None = None
    odds_american: str | None = None
    odds_fractional: str | None = None
    implied_probability: float | None = Field(None, description="1 / decimal odds (includes the bookmaker margin).")
    fair_probability: float | None = Field(None, description="Implied probability with the margin removed (proportional de-vig).")
    fair_odds: float | None = Field(None, description="Decimal odds without margin (1 / fair_probability).")


class Market(BaseModel):
    market_id: str
    name: str
    line: str | None = Field(None, description="Line shared by the market's outcomes, when there is one (totals).")
    selections: list[Selection]
    overround_pct: float | None = Field(
        None, description="Bookmaker margin in % (sum of implied probabilities - 1), when 2+ outcomes are listed."
    )


class UnloadedMarket(BaseModel):
    market_id: str
    name: str


class EventSummary(BaseModel):
    event_id: str
    name: str
    participants: list[str] = []
    competition: str | None = None
    sport: str | None = None
    start_time: str | None = Field(None, description="Kick-off in UTC-6, ISO 8601.")
    is_live: bool = False
    live_score: str | None = None
    live_period: str | None = None
    total_markets: int | None = Field(None, description="Number of markets offered for the event (site counter).")
    url: str | None = None
    markets: list[Market] = Field(default_factory=list, description="Main markets shown in the list (1X2, spread, total, moneyline).")


class CompetitionOdds(BaseModel):
    competition: str
    sport: str | None = None
    region: str | None = None
    url: str
    market_view: str | None = Field(None, description="Market shown in the list, e.g. 'Partidos' (1X2) or US lines.")
    other_market_views: dict[str, str] = Field(default_factory=dict, description="Other list views: name -> mkt_sort code.")
    total_events: int
    events: list[EventSummary]
    checked_at: str


class SearchResult(BaseModel):
    query: str
    total_events: int
    events: list[EventSummary]
    checked_at: str


class EventOdds(BaseModel):
    event_id: str
    name: str
    participants: list[str] = []
    sport: str | None = None
    competition: str | None = None
    path: list[str] = Field(default_factory=list, description="Breadcrumb: sport, region, competition.")
    start_time: str | None = None
    url: str
    market_groups: dict[str, str] = Field(default_factory=dict, description="Market tabs: code -> label (use as market_group).")
    total_markets: int = Field(description="Markets returned in `markets`.")
    markets: list[Market]
    unloaded_markets: list[UnloadedMarket] = Field(
        default_factory=list, description="Markets the site loads on demand; pass load_collapsed=true to include them."
    )
    checked_at: str


class PriceMove(BaseModel):
    event_id: str
    event_name: str
    market: str
    selection: str
    line: str | None = None
    previous_odds: float | None = None
    previous_seen_at: str | None = None
    current_odds: float | None = None
    change: float | None = None
    implied_probability_change: float | None = Field(None, description="Change in implied probability (current - previous).")
    direction: str = Field(description="shortened (odds down), drifted (odds up), new, unchanged or removed")


class LineMovementResult(BaseModel):
    events_checked: int
    events_not_found: list[str] = []
    selections_compared: int
    moves: list[PriceMove]
    first_seen: int = Field(description="Selections seen for the first time (baseline stored for the next call).")
    checked_at: str


class Competition(BaseModel):
    sport_code: str
    sport: str
    region: str | None = None
    name: str
    type_id: str | None = None
    url: str


class CompetitionList(BaseModel):
    total: int
    sports: list[str]
    competitions: list[Competition]


class ServerInfo(BaseModel):
    source: str
    pricing: dict[str, str]
    notes: list[str]
    checked_at: str


class OddsRow(BaseModel):
    """Flat dataset row (batch mode): one outcome of one market of one event."""

    event_id: str
    event_name: str
    sport: str | None = None
    competition: str | None = None
    start_time: str | None = None
    is_live: bool = False
    market_id: str
    market_name: str
    selection_id: str
    selection: str
    line: str | None = None
    odds_decimal: float | None = None
    odds_american: str | None = None
    implied_probability: float | None = None
    fair_probability: float | None = None
    overround_pct: float | None = None
    event_url: str | None = None
    checked_at: str
