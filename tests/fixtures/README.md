# Fixtures

Real excerpts of public pages of sports.caliente.mx, captured on 2026-12-14 around 06:40 UTC
with the built-in browser (the cloud test container cannot reach the host). Each file was cut
down to the fragments the parser reads and then minified (whitespace between tags collapsed;
`value`, `style`, favourite-star and icon nodes removed). Text, ids, classes and prices were not
edited. SHA-256 prefixes were checked against the browser copy.

| File | Source |
| --- | --- |
| coupon_nfl.html | /es_MX/NFL (US layout, first 2 events) |
| coupon_epl.html | /es_MX/Premier-League (1X2 coupon, first 3 events, 4 of 21 market sorts) |
| event_soccer.html | /es_MX/e/34297412 Hull City vs Tottenham (5 of 209 markets, incl. a lazy one) |
| event_nfl.html | /es_MX/e/34322973 Steelers @ Jaguars ("Lineas del Juego" only) |
| search_tottenham.html | /es_MX/search?s=Tottenham (2 of 3 date groups) |
| nav.html | sports hierarchy from /es_MX (4 of 28 sports, trimmed) |
| mkt_content_cs.json | /web_nr?mkt_id=968198914&key=sportsbook.cms.handlers.get_mkt_content (6 scores) |

Not-found pages answer HTTP 404 with a `div.fragment.error` "ERROR 404 - NO SE HA ENCONTRADO EL
ARCHIVO"; the tests build that case from the status code. The empty search answers 200 with
"Lo sentimos, no hay resultados para tu búsqueda." (also built inline in the tests).
