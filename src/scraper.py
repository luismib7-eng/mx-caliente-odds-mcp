"""HTTP client and HTML parsers for the public sportsbook pages of sports.caliente.mx.

Caliente (OpenBet platform) has no public JSON odds API: prices are rendered server-side into
clean, stable HTML (button[name=add-to-slip] with seln-<id> / mkt-<id> / ev-<id> classes and the
price in decimal, American and fractional form). This module fetches those pages politely
(concurrency 2, >= 1 s between requests, short TTL cache, retries with exponential backoff,
optional curl_cffi browser-TLS fallback and proxy) and turns them into Pydantic models with
implied probability, bookmaker margin (overround) and no-vig fair odds.

Only public, logged-out pages are read. Nothing here logs in, touches the bet slip or places bets.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

import httpx
from lxml import html as lxml_html

from .models import (
    Competition,
    CompetitionOdds,
    EventOdds,
    EventSummary,
    Market,
    SearchResult,
    Selection,
    UnloadedMarket,
)

BASE_URL = "https://sports.caliente.mx"
LANG = "es_MX"
TZ_MX = timezone(timedelta(hours=-6))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.6",
}
# Display preference cookie: render kick-off times in UTC-6 (the site default for Mexico).
COOKIES = {"GN_TZ_MODE": "A-6"}
MONTHS = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12}
COUPON_CODES = ("US_COU_TYPE", "COUPON_TYPE")


# --------------------------------------------------------------------------- errors


class CalienteError(Exception):
    """Base error with a message safe to show to an MCP client."""


class QueryError(CalienteError):
    pass


class NotFoundError(CalienteError):
    pass


class UpstreamError(CalienteError):
    pass


class BlockedError(UpstreamError):
    pass


# --------------------------------------------------------------------------- helpers


def now_mx() -> str:
    return datetime.now(TZ_MX).replace(microsecond=0).isoformat()


def fold(text: str | None) -> str:
    """Lowercase, strip accents and punctuation, for forgiving matching."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _cls(el) -> set[str]:
    return set((el.get("class") or "").split())


def _has(cls: str) -> str:
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {cls} ')"


def _first_text(el, xpath: str) -> str | None:
    found = el.xpath(xpath)
    if not found:
        return None
    node = found[0]
    value = node if isinstance(node, str) else node.text_content()
    value = clean(value)
    return value or None


def abs_url(href: str | None) -> str | None:
    if not href:
        return None
    return href if href.startswith("http") else BASE_URL + href


def infer_datetime(day: int, month: int, hour: int, minute: int, now: datetime | None = None) -> datetime:
    """Coupon dates have no year ("14 Dic"): pick the year that puts the date closest to now."""
    now = now or datetime.now(TZ_MX)
    candidates = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=TZ_MX))
        except ValueError:
            continue
    return min(candidates, key=lambda c: abs((c - now).total_seconds()))


def parse_coupon_time(date_text: str | None, time_text: str | None, now: datetime | None = None) -> str | None:
    m_date = re.match(r"\s*(\d{1,2})\s+([A-Za-zé]{3})", date_text or "")
    m_time = re.match(r"\s*(\d{1,2}):(\d{2})", time_text or "")
    if not (m_date and m_time):
        return None
    month = MONTHS.get(fold(m_date.group(2))[:3])
    if not month:
        return None
    dt = infer_datetime(int(m_date.group(1)), month, int(m_time.group(1)), int(m_time.group(2)), now)
    return dt.isoformat()


def utc_to_mx(value: str | None) -> str | None:
    """'2026-12-14 20:00:00' (UTC, schema.org startDate on event pages) -> '2026-12-14T14:00:00-06:00'."""
    if not value:
        return None
    try:
        dt = datetime.strptime(value.strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.astimezone(TZ_MX).isoformat()


def to_float(text: str | None) -> float | None:
    try:
        return float(clean(text).replace(",", ""))
    except (TypeError, ValueError):
        return None


def event_id_from(value: str) -> str:
    """Accept '34297412', an /e/<id>/ URL or a canonical event URL already resolved by the caller."""
    value = str(value).strip()
    if re.fullmatch(r"\d{5,}", value):
        return value
    m = re.search(r"/e/(\d{5,})", value)
    if m:
        return m.group(1)
    raise QueryError(f"'{value}' is not a Caliente event id (digits) or an event URL like https://sports.caliente.mx/es_MX/e/34297412.")


def event_path(value: str) -> str:
    """Path for an event: numeric id, /e/<id>/ URL, or a canonical event URL (/es_MX/<comp>/<date>/<slug>)."""
    value = str(value).strip()
    parsed = urlparse(value if "://" in value else BASE_URL + "/" + value.lstrip("/"))
    if parsed.netloc and not parsed.netloc.endswith("caliente.mx"):
        raise QueryError("Only sports.caliente.mx URLs are supported.")
    if re.fullmatch(r"\d{5,}", value) or "/e/" in value:
        return f"/{LANG}/e/{event_id_from(value)}/x"
    if re.search(rf"^/{LANG}/[^/]+/\d{{4}}-\d{{2}}-\d{{2}}/[^/]+$", parsed.path):
        return parsed.path
    raise QueryError(f"'{value}' is not a Caliente event id or event URL.")


# --------------------------------------------------------------------------- odds math


def apply_probabilities(market: Market) -> Market:
    priced = [s for s in market.selections if s.odds_decimal and s.odds_decimal > 1.0]
    for s in priced:
        s.implied_probability = round(1.0 / s.odds_decimal, 4)
    book = sum(1.0 / s.odds_decimal for s in priced)
    # book < 1 means the page lists only part of the outcomes (e.g. a few correct scores): no margin then.
    if len(priced) >= 2 and len(priced) == len(market.selections) and book >= 1.0:
        market.overround_pct = round((book - 1.0) * 100, 2)
        for s in priced:
            fair = (1.0 / s.odds_decimal) / book
            s.fair_probability = round(fair, 4)
            s.fair_odds = round(1.0 / fair, 3)
    return market


# --------------------------------------------------------------------------- selection parsing


_SORT_NAMES = {"O": "Over", "U": "Under", "H": "Home", "A": "Away", "D": "Empate"}


def _ancestor(el, tag: str | None = None, cls: str | None = None):
    node = el.getparent()
    while node is not None:
        if (tag is None or node.tag == tag) and (cls is None or cls in _cls(node)):
            return node
        node = node.getparent()
    return None


def _wrapper_labels(wrapper) -> list[str]:
    section = _ancestor(wrapper, "div", "section")
    if section is None:
        section = wrapper.getparent().getparent()
    if section is None:
        return []
    for row in section.xpath(f"./div[{_has('row')}]"):
        kids = [k for k in row if isinstance(k.tag, str)]
        if kids and all("label" in _cls(k) for k in kids):
            return [clean(k.text_content()) for k in kids]
    return []


@dataclass
class RawSelection:
    selection_id: str
    market_id: str
    event_id: str | None
    name: str
    line: str | None
    column: str | None  # US-layout column header (Hándicap / Totales / A Ganar)
    dec: float | None
    us: str | None
    frac: str | None


def parse_button(btn) -> RawSelection | None:
    classes = _cls(btn)
    sid = next((c[5:] for c in classes if re.fullmatch(r"seln-\d+", c)), None)
    mid = next((c[4:] for c in classes if re.fullmatch(r"mkt-\d+", c)), None)
    if not sid or not mid:
        return None
    eid = next((c[3:] for c in classes if re.fullmatch(r"ev-\d+", c)), None)
    dec = to_float(_first_text(btn, f".//span[{_has('dec')}]"))
    us = _first_text(btn, f".//span[{_has('us')}]")
    frac = _first_text(btn, f".//span[{_has('frac')}]")
    name = _first_text(btn, f".//span[{_has('seln-name')}]") or _first_text(btn, f".//span[{_has('seln-draw-label')}]")
    hcap = _first_text(btn, f".//span[{_has('seln-hcap')}]")
    sort_el = btn.xpath(f".//span[{_has('seln-sort')}]")
    sort = clean(sort_el[0].text_content()) if sort_el else None
    overridden = bool(sort_el) and "overridden" in _cls(sort_el[0])
    title = clean(btn.get("title"))
    column = None
    line = hcap

    if btn.get("data-score"):
        name = btn.get("data-score")
    table = _ancestor(btn, "table")
    if table is not None and "us-layout" in _cls(table):
        td = _ancestor(btn, "td")
        tr = _ancestor(btn, "tr")
        if td is not None and tr is not None:
            cols = [clean(th.text_content()) for th in table.xpath(f".//thead//th[{_has('mkt_sort')}]")]
            tds = tr.xpath(f"./td[{_has('mkt-sort')}]")
            idx = tds.index(td) if td in tds else -1
            column = cols[idx] if 0 <= idx < len(cols) else None
            team = tr.xpath(f".//div[{_has('team-name')}]/a/@title")
            if sort and not overridden:
                name = _SORT_NAMES.get(sort, sort)
            elif not name:
                name = clean(team[0]) if team else None
    wrapper = _ancestor(btn, "div", "seln-wrapper")
    if wrapper is not None and not name:
        buttons = wrapper.xpath(".//button[@name='add-to-slip']")
        labels = _wrapper_labels(wrapper)
        idx = buttons.index(btn) if btn in buttons else -1
        if 0 <= idx < len(labels):
            name = labels[idx]
            line = line or (sort if overridden else None) or title or None
    if not name and sort and not overridden:
        name = _SORT_NAMES.get(sort, sort)
    if not name:
        name = title or (sort or "")
    return RawSelection(sid, mid, eid, name, line, column, dec, us, frac)


def build_markets(buttons, title: str | None, seen: set[str] | None = None, title_with_column: bool = True) -> list[Market]:
    """Group buttons by their own market id (one id = one set of mutually exclusive outcomes)."""
    seen = seen if seen is not None else set()
    groups: dict[str, list[RawSelection]] = {}
    for btn in buttons:
        raw = parse_button(btn)
        if raw is None or raw.selection_id in seen:
            continue
        seen.add(raw.selection_id)
        groups.setdefault(raw.market_id, []).append(raw)
    markets = []
    for mid, raws in groups.items():
        col = raws[0].column
        if col and title and title_with_column:
            name = f"{title} - {col}"
        else:
            name = col or title or "Mercado"
        lines = {r.line for r in raws}
        line = next(iter(lines)) if len(lines) == 1 and None not in lines and len(raws) > 1 else None
        if line and not re.fullmatch(r"\d+(\.\d+)?", line.lstrip("+")):
            line = None  # opposite handicaps (+6 / -6) are not a shared line
        sels = [
            Selection(
                selection_id=r.selection_id,
                name=r.name,
                line=r.line,
                odds_decimal=r.dec,
                odds_american=r.us,
                odds_fractional=r.frac,
            )
            for r in raws
        ]
        markets.append(apply_probabilities(Market(market_id=mid, name=name, line=line, selections=sels)))
    return markets


# --------------------------------------------------------------------------- page parsers


def _doc(html: str):
    return lxml_html.fromstring(html)


def parse_breadcrumb(doc) -> list[str]:
    items = doc.xpath(f"//div[@data-src_code='SPORTS_TITLE']//div[{_has('breadcrumbs-content')}]//li")
    return [clean(li.text_content()) for li in items]


def _live_info(scope) -> tuple[bool, str | None, str | None]:
    ev = scope.xpath(f".//div[{_has('ev')}][@data-ev_id]")
    live = bool(ev) and "inplay" in _cls(ev[0])
    score = _first_text(scope, f".//span[{_has('score')}]")
    period = _first_text(scope, f".//span[{_has('period')}]")
    return live or bool(score), score, period


def parse_coupon(html: str, url: str, now: datetime | None = None) -> CompetitionOdds:
    doc = _doc(html)
    crumbs = parse_breadcrumb(doc)
    frags = [f for code in COUPON_CODES for f in doc.xpath(f"//div[@data-src_code='{code}']")]
    # keep page order
    frags.sort(key=lambda f: f.sourceline or 0)
    events: dict[str, EventSummary] = {}
    market_view = None
    views: dict[str, str] = {}
    seen: set[str] = set()
    for frag in frags:
        frag_title = clean(_first_text(frag, ".//h4//div[contains(@class,'title-wrapper')]") or "")
        frag_title = re.sub(r"\s*Pago Anticipado\s*$", "", frag_title)
        for a in frag.xpath(f".//ul[{_has('mkt-sorts')}]//a"):
            code = re.search(r"mkt_sort=([A-Z0-9]+)", a.get("href") or "")
            if code:
                views[clean(a.text_content())] = code.group(1)
            if code and "selected" in _cls(a.getparent()):
                market_view = clean(a.text_content())
        us_table = frag.xpath(f".//table[{_has('us-layout')}]")
        if us_table:
            market_view = market_view or "US lines (Hándicap / Totales / A Ganar)"
            rows = us_table[0].xpath(f"./tbody[{_has('pager-item')}]")
        else:
            rows = frag.xpath(f".//tr[{_has('pager-item')}]")
        competition = crumbs[-1] if len(crumbs) >= 3 else (frag_title or None)
        for row in rows:
            ev_el = row.xpath(".//div[@data-ev_id]")
            if not ev_el:
                continue
            eid = ev_el[0].get("data-ev_id")
            start = parse_coupon_time(
                _first_text(ev_el[0], f".//span[{_has('date')}]"), _first_text(ev_el[0], f".//span[{_has('time')}]"), now
            )
            link = row.xpath(f".//td[{_has('mkt-count')}]//a/@href | .//div[{_has('mkt-count')}]//a/@href | .//div[{_has('team-name')}]/a/@href")
            count_txt = _first_text(row, f".//*[{_has('mkt-count')}]//a")
            total = int(m.group(1)) if count_txt and (m := re.search(r"(\d+)", count_txt)) else None
            if us_table:
                participants = [clean(t) for t in row.xpath(f".//div[{_has('team-name')}]/a/@title")]
            else:
                participants = [
                    clean(n.text_content()) for n in row.xpath(f".//button[@name='add-to-slip']//span[{_has('seln-name')}]")
                ]
            live, score, period = _live_info(row)
            markets = build_markets(row.xpath(".//button[@name='add-to-slip']"), None, seen)
            if not us_table and markets and len(markets) == 1 and market_view:
                markets[0].name = "Resultado Final (Tiempo Regular)" if market_view == "Partidos" else market_view
            sep = " @ " if us_table else " vs "
            ev = events.get(eid)
            if ev is None:
                events[eid] = EventSummary(
                    event_id=eid,
                    name=sep.join(participants) if participants else eid,
                    participants=participants,
                    competition=competition,
                    sport=crumbs[1] if len(crumbs) >= 2 else None,
                    start_time=start,
                    is_live=live,
                    live_score=score,
                    live_period=period,
                    total_markets=total,
                    url=abs_url(link[0]) if link else f"{BASE_URL}/{LANG}/e/{eid}",
                    markets=markets,
                )
            else:
                ev.markets.extend(markets)
                ev.total_markets = ev.total_markets or total
    region = crumbs[2] if len(crumbs) >= 4 else None
    return CompetitionOdds(
        competition=crumbs[-1] if crumbs else "",
        sport=crumbs[1] if len(crumbs) >= 2 else None,
        region=region,
        url=url,
        market_view=market_view,
        other_market_views=views,
        total_events=len(events),
        events=list(events.values()),
        checked_at=now_mx(),
    )


def parse_search(html: str, query: str, now: datetime | None = None) -> SearchResult:
    doc = _doc(html)
    frag = doc.xpath("//div[@data-src_code='SEARCH_RES']")
    events: list[EventSummary] = []
    seen: set[str] = set()
    if frag:
        for group in frag[0].xpath(f".//div[{_has('date-group')}]"):
            date_text = _first_text(group, "./h5")
            for ev in group.xpath(f".//div[{_has('event')}]"):
                link = ev.xpath(f".//div[{_has('title')}]/a")
                if not link:
                    continue
                buttons = ev.xpath(".//button[@name='add-to-slip']")
                raw0 = parse_button(buttons[0]) if buttons else None
                detail = clean(_first_text(ev, f".//span[{_has('ev-detail')}]") or "").rstrip(" -")
                parts = [p.strip() for p in detail.split(",", 1)]
                sport = parts[0] if parts else None
                competition = parts[1].split(" - ", 1)[-1] if len(parts) > 1 else None
                name = clean(link[0].text_content())
                mtitle = _first_text(ev, "./h6")
                markets = build_markets(buttons, mtitle, seen)
                eid = raw0.event_id if raw0 and raw0.event_id else None
                if eid is None:
                    continue
                events.append(
                    EventSummary(
                        event_id=eid,
                        name=name,
                        participants=[p.strip() for p in re.split(r"\s+(?:vs|@|v)\s+", name) if p.strip()],
                        competition=competition,
                        sport=sport,
                        start_time=parse_coupon_time(date_text, _first_text(ev, f"./div[{_has('time')}]"), now),
                        url=abs_url(link[0].get("href")),
                        markets=markets,
                    )
                )
    return SearchResult(query=query, total_events=len(events), events=events, checked_at=now_mx())


def _market_title(block) -> str:
    name = _first_text(block, f"./h6//span[{_has('mkt-name')}]")
    if name:
        return name
    h6 = block.xpath("./h6")
    return clean(h6[0].text_content()) if h6 else "Mercado"


def parse_event(html: str, url: str) -> EventOdds:
    doc = _doc(html)
    header = doc.xpath(f"//div[{_has('event-header')}]")
    sels = doc.xpath("//div[@data-src_code='EV_SELNS']")
    if not sels:
        raise NotFoundError("Event page has no markets (event finished, suspended or not found).")
    frag = sels[0]
    eid = frag.get("data-ev_id") or ""
    crumbs = parse_breadcrumb(doc)
    name = _first_text(header[0], f".//span[{_has('ev-name')}]") if header else None
    name = name or (crumbs[-1] if crumbs else eid)
    sport_icon = header[0].xpath(f".//span[{_has('ev-name')}]/@class") if header else []
    start = utc_to_mx(header[0].xpath(".//time[@itemprop='startDate']/@datetime")[0]) if header and header[0].xpath(".//time[@itemprop='startDate']/@datetime") else None
    if re.search(r"\s@\s", name):
        participants = [p.strip() for p in name.split("@")]
    else:
        participants = [p.strip() for p in re.split(r"\s+vs\.?\s+", name) if p.strip()]
    groups: dict[str, str] = {}
    for a in frag.xpath(f".//div[{_has('mkt-group')}]//a"):
        href = a.get("href") or ""
        label = re.sub(r"\s*\(\d+\)\s*$", "", clean(a.text_content()))
        m = re.search(r"mkt_grp_code=([A-Z0-9]+)", href)
        if m:
            groups[m.group(1)] = label
    markets: list[Market] = []
    unloaded: list[UnloadedMarket] = []
    seen: set[str] = set()
    for block in frag.xpath(f".//div[{_has('mkt')}][@data-mkt_id][h6]"):
        title = _market_title(block)
        buttons = block.xpath(".//button[@name='add-to-slip']")
        if not buttons:
            if block.get("data-fetch_url") or "expander-collapsed" in _cls(block):
                unloaded.append(UnloadedMarket(market_id=block.get("data-mkt_id").split(",")[0], name=title))
            continue
        markets.extend(build_markets(buttons, title, seen))
    sport = None
    if sport_icon:
        m = re.search(r"icon-([A-Z]+)", sport_icon[0])
        sport = crumbs[1] if len(crumbs) >= 2 else (m.group(1) if m else None)
    return EventOdds(
        event_id=eid,
        name=name,
        participants=participants,
        sport=sport,
        competition=crumbs[-2] if len(crumbs) >= 3 else None,
        path=crumbs[1:-1],
        start_time=start,
        url=url,
        market_groups=groups,
        total_markets=len(markets),
        markets=markets,
        unloaded_markets=unloaded,
        checked_at=now_mx(),
    )


def parse_market_content(payload: str | dict, title: str) -> list[Market]:
    data = json.loads(payload) if isinstance(payload, str) else payload
    fragment = (data or {}).get("html") or ""
    if not fragment.strip():
        return []
    doc = lxml_html.fromstring(f"<div>{fragment}</div>")
    return build_markets(doc.xpath(".//button[@name='add-to-slip']"), title)


def parse_nav(html: str) -> list[Competition]:
    doc = _doc(html)
    out: list[Competition] = []
    for sport_li in doc.xpath("//div[@data-src_code='SPORTS_NAV']//ul[contains(@class,'hierarchy')]/li[@data-sport_code]"):
        code = sport_li.get("data-sport_code")
        sport = _first_text(sport_li, "./a") or code
        for type_li in sport_li.xpath(".//li[@data-sb_type_id]"):
            region_li = _ancestor(type_li, "li")
            region = _first_text(region_li, f"./div[{_has('expander-button')}]") if region_li is not None and region_li.get("data-sb_class_id") else None
            a = type_li.xpath("./a")
            if not a:
                continue
            out.append(
                Competition(
                    sport_code=code,
                    sport=sport,
                    region=region,
                    name=clean(a[0].text_content()),
                    type_id=type_li.get("data-sb_type_id"),
                    url=abs_url(a[0].get("href")),
                )
            )
    return out


def sports_from_nav(html: str) -> list[tuple[str, str, str]]:
    doc = _doc(html)
    return [
        (li.get("data-sport_code"), _first_text(li, "./a") or "", abs_url(li.xpath("./a/@href")[0]) if li.xpath("./a/@href") else "")
        for li in doc.xpath("//div[@data-src_code='SPORTS_NAV']//ul[contains(@class,'hierarchy')]/li[@data-sport_code]")
    ]


# --------------------------------------------------------------------------- HTTP client


class TTLCache:
    def __init__(self, max_items: int = 512):
        self._data: dict[str, tuple[float, object]] = {}
        self._max = max_items

    def get(self, key: str):
        item = self._data.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self._data.pop(key, None)
            return None
        return item[1]

    def set(self, key: str, value, ttl: float) -> None:
        if len(self._data) >= self._max:
            for k in list(self._data)[: self._max // 4]:
                self._data.pop(k, None)
        self._data[key] = (time.monotonic() + ttl, value)


def _looks_blocked(status: int, text: str) -> bool:
    if status in (403, 429, 503):
        return True
    head = text[:4000]
    return status == 200 and ("Just a moment" in head or "cf-chl" in head or "challenge-platform/h/b/orchestrate" in head)


@dataclass
class Page:
    status: int
    url: str
    text: str


@dataclass
class CalienteClient:
    """Polite HTML/JSON client for sports.caliente.mx."""

    proxy_url: str | None = None
    concurrency: int = 2
    min_interval: float = 1.0
    timeout: float = 25.0
    transport: httpx.AsyncBaseTransport | None = None
    cache: TTLCache = field(default_factory=TTLCache)
    requests_made: int = 0

    def __post_init__(self) -> None:
        self._sem = asyncio.Semaphore(self.concurrency)
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._client: httpx.AsyncClient | None = None
        self._browser_tls = os.environ.get("CALIENTE_BROWSER_TLS") == "1"

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE_URL,
                headers=HEADERS,
                cookies=COOKIES,
                timeout=self.timeout,
                follow_redirects=True,
                proxy=self.proxy_url if not self.transport else None,
                transport=self.transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _throttle(self) -> None:
        async with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    async def _fetch_browser_tls(self, path: str) -> Page:
        from curl_cffi.requests import AsyncSession  # optional dependency

        async with AsyncSession(impersonate="chrome", proxy=self.proxy_url, timeout=self.timeout) as s:
            r = await s.get(BASE_URL + path, headers={k: v for k, v in HEADERS.items() if k != "User-Agent"}, cookies=COOKIES)
            return Page(r.status_code, str(r.url), r.text)

    async def _fetch(self, path: str) -> Page:
        if self._browser_tls:
            return await self._fetch_browser_tls(path)
        r = await self._http().get(path)
        return Page(r.status_code, str(r.url), r.text)

    async def get(self, path: str, ttl: float = 60.0) -> Page:
        cached = self.cache.get(path)
        if cached is not None:
            return cached
        last_err: CalienteError | None = None
        for attempt in range(4):
            async with self._sem:
                await self._throttle()
                try:
                    self.requests_made += 1
                    page = await self._fetch(path)
                except (httpx.TransportError, OSError) as exc:
                    last_err = UpstreamError(f"Network error talking to sports.caliente.mx: {exc.__class__.__name__}")
                    page = None
                except ImportError:
                    self._browser_tls = False
                    raise BlockedError("Blocked by Caliente bot protection and curl_cffi is not installed.") from None
            if page is not None:
                if page.status == 404:
                    raise NotFoundError("Not found on Caliente (the event or competition is closed, finished or the id is wrong).")
                if page.status == 200 and not _looks_blocked(page.status, page.text):
                    self.cache.set(path, page, ttl)
                    return page
                if _looks_blocked(page.status, page.text):
                    if not self._browser_tls:
                        try:
                            import curl_cffi  # noqa: F401

                            self._browser_tls = True
                            continue
                        except ImportError:
                            pass
                    last_err = BlockedError(
                        f"sports.caliente.mx refused the request (HTTP {page.status}, bot protection). Try again later or "
                        "configure an Apify residential proxy with country MX."
                    )
                else:
                    last_err = UpstreamError(f"sports.caliente.mx returned HTTP {page.status}")
            await asyncio.sleep(min(8.0, 0.8 * 2**attempt) + random.random() * 0.4)
        raise last_err or UpstreamError("sports.caliente.mx did not answer")


# --------------------------------------------------------------------------- service


class CalienteOdds:
    """High-level operations shared by the MCP tools and the batch mode."""

    def __init__(self, client: CalienteClient):
        self.client = client

    async def nav(self) -> list[Competition]:
        page = await self.client.get(f"/{LANG}", ttl=6 * 3600)
        comps = parse_nav(page.text)
        if not comps:
            raise UpstreamError("Could not read the sports menu of sports.caliente.mx (page layout changed?).")
        return comps

    async def resolve_competition(self, competition: str) -> str:
        """Path of a competition page from a URL, path, numeric type id or a name like 'NFL' or 'Premier League'."""
        value = (competition or "").strip()
        if not value:
            raise QueryError("Pass a competition name (e.g. 'NFL', 'Premier League', 'Liga MX'), id or URL.")
        if "caliente.mx" in value or value.startswith("/"):
            path = urlparse(value if "://" in value else BASE_URL + value).path
            if not path.startswith(f"/{LANG}/"):
                raise QueryError("Competition URLs look like https://sports.caliente.mx/es_MX/NFL.")
            return path
        if re.fullmatch(r"\d{3,}", value):
            return f"/{LANG}/t/{value}/x"
        comps = await self.nav()
        q = fold(value)
        exact = [c for c in comps if fold(c.name) == q or fold(c.name.split(" - ")[-1]) == q]
        partial = [c for c in comps if q in fold(c.name) or q in fold(f"{c.region} {c.name}")]
        tokens = q.split()
        loose = [c for c in comps if all(t in fold(f"{c.sport} {c.region} {c.name}") for t in tokens)]
        pick = exact or partial or loose
        if not pick:
            raise QueryError(
                f"No competition on Caliente matches '{competition}' right now. Use list_competitions to see the "
                "competitions with open markets."
            )
        pick.sort(key=lambda c: (len(c.name), c.name))
        return urlparse(pick[0].url).path

    async def competition(self, competition: str, market_view: str | None = None) -> CompetitionOdds:
        path = await self.resolve_competition(competition)
        if market_view:
            path += ("&" if "?" in path else "?") + "mkt_sort=" + quote(market_view.upper())
        page = await self.client.get(path, ttl=60)
        return parse_coupon(page.text, page.url)

    async def search(self, query: str) -> SearchResult:
        q = clean(query)
        if len(q) < 3:
            raise QueryError("Search needs at least 3 characters (team, player or competition).")
        page = await self.client.get(f"/{LANG}/search?s={quote(q)}", ttl=60)
        return parse_search(page.text, q)

    async def event(
        self,
        event: str,
        market_group: str | None = None,
        market_query: str | None = None,
        max_markets: int = 60,
        load_collapsed: bool = False,
        max_collapsed: int = 10,
    ) -> EventOdds:
        path = event_path(event)
        if market_group:
            path += "?mkt_grp_code=" + quote(market_group.upper())
        page = await self.client.get(path, ttl=30)
        ev = parse_event(page.text, page.url.split("?")[0])
        q = fold(market_query) if market_query else None
        if load_collapsed and ev.unloaded_markets:
            todo = [m for m in ev.unloaded_markets if not q or q in fold(m.name)][:max_collapsed]
            loaded_ids = set()
            for um in todo:
                try:
                    extra = await self.market_content(um.market_id, um.name)
                except CalienteError:
                    continue
                ev.markets.extend(extra)
                loaded_ids.add(um.market_id)
            ev.unloaded_markets = [m for m in ev.unloaded_markets if m.market_id not in loaded_ids]
        if q:
            ev.markets = [m for m in ev.markets if q in fold(m.name)]
            ev.unloaded_markets = [m for m in ev.unloaded_markets if q in fold(m.name)]
        ev.markets = ev.markets[:max_markets]
        ev.total_markets = len(ev.markets)
        return ev

    async def market_content(self, market_id: str, title: str) -> list[Market]:
        if not re.fullmatch(r"\d+", str(market_id)):
            raise QueryError("market_id must be numeric.")
        page = await self.client.get(
            f"/web_nr?use_interactive_correct_score_layout=Y&mkt_id={market_id}&key=sportsbook.cms.handlers.get_mkt_content",
            ttl=30,
        )
        try:
            return parse_market_content(page.text, title)
        except (ValueError, TypeError) as exc:
            raise UpstreamError(f"Unexpected market content for {market_id}") from exc
