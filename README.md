# Caliente.mx Odds MCP Server & Scraper: Mexico sportsbook momios, fair odds and line movement for AI agents

**Live public betting odds (momios) from Caliente.mx, Mexico's largest sportsbook**, as a Model Context Protocol
(MCP) server that Claude, ChatGPT, Cursor, n8n or any MCP-compatible AI agent can call, plus a classic batch
scraper that exports one flat row per outcome to a dataset.

Coverage is whatever Caliente lists: **Liga MX, Liga MX Femenil, NFL, NCAAF, NBA, MLB, NHL, Premier League,
Champions League, La Liga, Serie A, Bundesliga, MLS, boxing, UFC/MMA, tennis, golf, F1, eSports** and more.
For each match you get:

- every market Caliente offers: match result (1X2), double chance, both teams to score, **totals (over/under)**,
  **spreads / handicaps**, Asian lines, moneyline, corners, cards, player props, correct score…
- each outcome's odds in **decimal, American and fractional** format, plus the handicap / total line
- **implied probability**, **bookmaker margin (overround %)** and **no-vig fair probability and fair odds**
- kick-off time in **Mexico City time (UTC-6, ISO 8601)**, live flag and live score when in play
- **line movement**: what shortened or drifted since you (or the server) last looked

It reads the same public pages a logged-out visitor sees (HTTP only, no browser), with throttling and caching.
It **never logs in, never touches a bet slip and cannot place bets**.

## What can an AI agent do with it?

| Ask your agent… | Tool |
|---|---|
| "What are the odds for América's next game?" | `search_events` |
| "Give me the NFL board on Caliente with spreads and totals" | `get_competition_odds` |
| "Which Premier League match has the lowest bookmaker margin?" | `get_competition_odds` (compare `overround_pct`) |
| "All over/under lines for Hull City vs Tottenham" | `get_event_odds` (`market_query: "Over/Under"`) |
| "Did the Chiefs line move since this morning?" | `track_line_movement` |
| "Which leagues does Caliente have open right now?" | `list_competitions` (free) |

**Who uses it:** sports data analysts and modelers who need Mexican-market prices, media and content sites that
publish *momios*, betting-tools developers (odds comparison, value/fair-odds calculators), and researchers studying
bookmaker margins in Mexico.

## Pricing (pay per event)

You pay only for successful calls. No subscription; idle Standby time costs nothing extra.

| Event | When it is charged | Price (USD) | 1,000 events |
|---|---|---|---|
| `event-search` | each `search_events` call | $0.003 | $3 |
| `competition-odds` | each event returned by `get_competition_odds` (main lines) | $0.002 | $2 |
| `event-odds` | each `get_event_odds` call (all markets of one match) | $0.01 | $10 |
| `line-check` | each event checked by `track_line_movement` | $0.003 | $3 |
| `odds-row` | each dataset row (one outcome) in a batch (non-MCP) run | $0.001 | $1 |
| `list_competitions`, `get_server_info` | never | free | free |

When your spending limit is reached the server answers with a clear error, so an autonomous agent can never
overspend. Batch runs stop cleanly at the limit.

## Connect it to your MCP client

Streamable HTTP endpoint; authenticate with your Apify API token as a Bearer token.

```
https://<username>--mexico-caliente-odds-mcp.apify.actor/mcp
```

**Claude Desktop / Claude Code / Cursor** (`mcpServers` config):

```json
{
  "mcpServers": {
    "caliente-odds": {
      "type": "http",
      "url": "https://<username>--mexico-caliente-odds-mcp.apify.actor/mcp",
      "headers": { "Authorization": "Bearer <YOUR_APIFY_TOKEN>" }
    }
  }
}
```

**Claude Code CLI:**

```bash
claude mcp add --transport http caliente-odds \
  https://<username>--mexico-caliente-odds-mcp.apify.actor/mcp \
  --header "Authorization: Bearer $APIFY_TOKEN"
```

**Python (FastMCP client):**

```python
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

async with Client("https://<username>--mexico-caliente-odds-mcp.apify.actor/mcp", auth=BearerAuth(APIFY_TOKEN)) as c:
    r = await c.call_tool("get_competition_odds", {"competition": "NFL", "limit": 5})
    print(r.structured_content)
```

It also works through Apify's hosted MCP gateway at `https://mcp.apify.com`.

## Tools

| Tool | Main arguments | Returns |
|---|---|---|
| `search_events` | `query` (team/player), `limit` | matches with kick-off, competition and 1X2 / moneyline |
| `get_competition_odds` | `competition` (name, id or URL), `market_view`, `limit`, `live_only` | every match of the league with main lines |
| `get_event_odds` | `event` (id or URL), `market_group`, `market_query`, `load_collapsed`, `max_markets` | all markets of one match |
| `track_line_movement` | `events` (1-10), `reference_odds`, `min_change`, `market_query` | outcomes that shortened or drifted |
| `list_competitions` | `sport`, `query` | open competitions with ids and URLs (free) |
| `get_server_info` | – | prices and method notes (free) |

## Example: `get_competition_odds`

Input:

```json
{ "competition": "NFL", "limit": 1 }
```

Output excerpt (real values captured on 2026-12-14; the spread market is omitted for brevity):

```json
{
  "competition": "NFL",
  "sport": "Fútbol Americano",
  "region": "EE.UU",
  "url": "https://sports.caliente.mx/es_MX/NFL",
  "total_events": 17,
  "events": [
    {
      "event_id": "34322973",
      "name": "Pittsburgh Steelers @ Jacksonville Jaguars",
      "participants": ["Pittsburgh Steelers", "Jacksonville Jaguars"],
      "start_time": "2026-12-14T19:15:00-06:00",
      "is_live": false,
      "total_markets": 333,
      "url": "https://sports.caliente.mx/es_MX/NFL/2026-12-14/Pittsburgh-Steelers-vs-Jacksonville-Jaguars",
      "markets": [
        {
          "market_id": "975451649",
          "name": "Totales",
          "line": "37.5",
          "overround_pct": 4.77,
          "selections": [
            { "selection_id": "3142788328", "name": "Over", "line": "37.5", "odds_decimal": 1.909, "odds_american": "-110",
              "odds_fractional": "10/11", "implied_probability": 0.5238, "fair_probability": 0.5, "fair_odds": 2.0 },
            { "selection_id": "3142788329", "name": "Under", "line": "37.5", "odds_decimal": 1.909, "odds_american": "-110",
              "odds_fractional": "10/11", "implied_probability": 0.5238, "fair_probability": 0.5, "fair_odds": 2.0 }
          ]
        },
        {
          "market_id": "969172523",
          "name": "A Ganar",
          "overround_pct": 3.3,
          "selections": [
            { "selection_id": "3123094599", "name": "Pittsburgh Steelers", "odds_decimal": 3.3, "odds_american": "+230",
              "implied_probability": 0.303, "fair_probability": 0.2934, "fair_odds": 3.409 },
            { "selection_id": "3123094598", "name": "Jacksonville Jaguars", "odds_decimal": 1.37, "odds_american": "-271",
              "implied_probability": 0.7299, "fair_probability": 0.7066, "fair_odds": 1.415 }
          ]
        }
      ]
    }
  ],
  "checked_at": "2026-12-14T00:40:00-06:00"
}
```

## Batch mode (no MCP)

A normal run (Console, API or schedule) exports flat rows, one charged `odds-row` per outcome:

```json
{ "mode": "competitions", "competitions": ["Liga MX", "NFL", "Premier League"], "maxRows": 2000 }
```

```json
{ "mode": "events", "events": ["34297412"], "marketQuery": "Over/Under" }
```

Row example:

```json
{ "event_id": "34297412", "event_name": "Hull City vs Tottenham", "sport": "Fútbol",
  "competition": "Inglaterra - Premier League", "start_time": "2026-12-14T14:00:00-06:00", "is_live": false,
  "market_id": "968218351", "market_name": "Total Goles Over/Under", "selection_id": "3120054479",
  "selection": "Más de", "line": "2.5", "odds_decimal": 1.87, "odds_american": "-115",
  "implied_probability": 0.5348, "fair_probability": 0.504, "overround_pct": 6.11,
  "event_url": "https://sports.caliente.mx/es_MX/Premier-League/2026-12-14/Hull-City-vs-Tottenham",
  "checked_at": "2026-12-14T00:40:00-06:00" }
```

Schedule it every few minutes to build your own odds history and closing-line dataset.

## Data notes

- `implied_probability = 1 / decimal odds`. `overround_pct` is the sum of implied probabilities minus 1 over the
  outcomes of one market; `fair_probability` removes that margin proportionally. If a page lists only part of a
  market (sum below 1), margin and fair values are left empty instead of being wrong.
- One `market_id` is one set of mutually exclusive outcomes; alternative lines (2.5, 3.5…) are separate markets.
- Coupon dates have no year ("14 Dic"); the year closest to today is used. Event pages give the exact UTC time,
  converted to UTC-6.
- `track_line_movement` compares with your `reference_odds` or with the last price this server saw (shared memory
  persisted in a key-value store). The first call on an event stores the baseline.
- Prices change constantly and can be suspended; always confirm on Caliente before acting.

## Legal and responsible use

- Only public, logged-out odds pages are read; no personal data is collected. This Actor is **not affiliated with
  or endorsed by Caliente** (Tecnología en Entretenimiento Caliplay). Caliente's terms of use restrict commercial
  use of its content and automated access; you are responsible for using the data in line with those terms and
  the law that applies to you.
- Gambling is for adults (18+). Play responsibly.

## Run it yourself

```bash
pip install -r requirements-dev.txt
pytest                             # offline tests on real captured pages + live tests when the site is reachable
pytest -m "not live"               # offline only
CALIENTE_FORCE_MCP=1 python -m src # local MCP server on :3000/mcp
apify push                         # deploy (Standby is enabled in .actor/actor.json)
```

Environment variables: `CALIENTE_PROXY_URL` (optional proxy), `CALIENTE_BROWSER_TLS=1` (start with the curl_cffi
browser-TLS client; it is also used automatically if the site's bot protection refuses plain HTTP).

**Keywords:** Caliente momios, Caliente odds API, Mexico sportsbook odds, apuestas deportivas México, Liga MX
odds, NFL odds Mexico, probabilidad implícita, fair odds, no-vig, line movement, sports betting MCP server.
