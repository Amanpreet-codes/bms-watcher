"""Fetching and parsing from PVR Cinemas (and INOX, same backend).

PVR exposes clean JSON endpoints under https://api3.pvrcinemas.com/api/v1/booking/
with no Cloudflare challenge:
  - content/msessions        movie showtimes across all cinemas in a city for a date
  - content/movie/v2         movie metadata (even before bookings open)
  - content/search           all now-showing + coming-soon movies in a city
  - content/city             canonical city list (case-sensitive on PVR)
  - ticketing/seatlayout     live seat-by-seat availability for a /seatlayout/<encrypted> URL
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Any

import httpx

from . import bms as bms_mod
from . import parse

log = logging.getLogger("pvr")
PVR_WEB = parse.PVR_BASE
PVR_API = "https://api3.pvrcinemas.com/api"
UA = bms_mod.UA

# Lowercase alias -> PVR's exact case-sensitive city name (augmented at runtime by content/city)
PVR_CITIES: dict[str, str] = {
    "delhi-ncr": "Delhi-NCR",
    "national-capital-region-ncr": "Delhi-NCR",
    "ncr": "Delhi-NCR",
    "delhi": "Delhi",
    "chennai": "Chennai",
    "mumbai": "Mumbai",
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "hyderabad": "Hyderabad",
    "kolkata": "Kolkata",
    "pune": "Pune",
    "kochi": "Kochi",
    "madurai": "Madurai",
    "coimbatore": "Coimbatore",
    "gurugram": "Gurugram",
    "gurgaon": "Gurugram",
    "noida": "Noida",
    "greater-noida": "Greater Noida",
    "faridabad": "Faridabad",
    "ghaziabad": "Ghaziabad",
    "ahmedabad": "Ahmedabad",
    "chandigarh": "Chandigarh",
    "jaipur": "Jaipur",
    "lucknow": "Lucknow",
    "indore": "Indore",
    "surat": "Surat",
    "vadodara": "Vadodara",
    "nagpur": "Nagpur",
    "bhopal": "Bhopal",
    "bhubaneswar": "Bhubaneswar",
    "trivandrum": "Trivandrum",
    "thiruvananthapuram": "Thiruvananthapuram",
    "visakhapatnam": "Visakhapatnam",
    "vijayawada": "Vijayawada",
    "mysuru": "Mysuru",
    "mysore": "Mysuru",
    "mangaluru": "Mangaluru",
    "mangalore": "Mangaluru",
}


def normalize_city(city: str, city_map: dict[str, str] | None = None) -> str:
    raw = (city or "").strip()
    if not raw:
        return "Chennai"
    key = raw.lower()
    if city_map and key in city_map:
        return city_map[key]
    if key in PVR_CITIES:
        return PVR_CITIES[key]
    return "-".join(w.capitalize() for w in raw.replace(" ", "-").split("-") if w)


def to_pvr_date(date_code: str) -> str:
    """'20261226' -> '2026-12-26'; empty or 'NA' -> 'NA'."""
    dc = (date_code or "").strip()
    if not dc or dc.upper() == "NA":
        return "NA"
    if len(dc) == 8 and dc.isdigit():
        return f"{dc[:4]}-{dc[4:6]}-{dc[6:8]}"
    return dc


def to_date_code(pvr_date: str) -> str:
    """'2026-12-26' -> '20261226'."""
    s = (pvr_date or "").strip().replace("-", "")
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def to_time_code(time_str: str) -> str:
    """'08:15 PM' -> '2015', '12:30 AM' -> '0030'."""
    m = re.match(r"(\d{1,2}):(\d{2})\s*([AP]M)", (time_str or "").strip(), re.I)
    if not m:
        return ""
    h = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
    return f"{h:02d}{int(m.group(2)):02d}"


def _show_avail_status(status: Any, status_txt: str = "") -> str:
    """Map PVR show status (0=lapsed, 1=available, 2=filling fast, 3=full/sold out) to AVAIL codes."""
    if status == 1:
        return "3"
    if status == 2:
        return "2"
    if status == 0:
        return "0"
    if "almost" in (status_txt or "").lower():
        return "1"
    return "0"


# ---------------------------------------------------------------- pure parsers
def parse_movie_info(output: dict) -> dict[str, str]:
    movie = (output or {}).get("movie") or {}
    name = (movie.get("filmCommonName") or movie.get("filmNameWeb") or "").strip()
    if not name and movie.get("filmName"):
        name = re.sub(r"\s*\([^)]*\)\s*$", "", movie["filmName"]).strip()
    if not name and movie.get("n"):
        name = str(movie["n"]).strip()
    if name.isupper():
        name = name.title()
    langs = [str(x).strip() for x in (output or {}).get("languages") or [] if x]
    exps = [str(x).strip() for x in (output or {}).get("experiences") or [] if x]
    lang_str = " • ".join(filter(None, [", ".join(langs), ", ".join(exps[:4])]))
    return {"name": name, "language": lang_str}


def parse_dates(output: dict) -> list[parse.DateChip]:
    chips: list[parse.DateChip] = []
    for d in (output or {}).get("days") or []:
        dc = to_date_code(d.get("dt") or "")
        if dc:
            chips.append(parse.DateChip(dc, "BOOKABLE" if d.get("enable") else "NOT_OPEN"))
    return chips


def parse_shows(output: dict) -> list[parse.Show]:
    shows: list[parse.Show] = []
    for entry in (output or {}).get("movieCinemaSessions") or []:
        cinema = entry.get("cinema") or {}
        vcode = str(cinema.get("theatreId") or "")
        vname = (cinema.get("name") or "Unknown").strip()
        for es in entry.get("experienceSessions") or []:
            exp_label = (es.get("experience") or "").strip()
            for st in es.get("shows") or []:
                dc = to_date_code(st.get("showDate") or st.get("showDateStr") or "")
                tstr = (st.get("showTime") or "").strip()
                fmt = (
                    st.get("experience")
                    or exp_label
                    or st.get("movieFormat")
                    or st.get("filmFormat")
                    or ""
                )
                if isinstance(fmt, list):
                    fmt = ", ".join(str(x) for x in fmt if x)
                fmt = str(fmt).strip()
                lang = str(st.get("language") or "").strip()
                attr = " · ".join(filter(None, [fmt, lang]))
                avail = _show_avail_status(st.get("status"), st.get("statusTxt") or "")
                cat_name = fmt or str(st.get("screenName") or "Show").strip()
                sid = str(st.get("sessionId") or st.get("encrypted") or "")
                shows.append(parse.Show(
                    venue_code=vcode,
                    venue_name=vname,
                    session_id=sid,
                    date_code=dc,
                    time=tstr,
                    time_code=to_time_code(tstr),
                    screen_attr=attr,
                    categories=[parse.Category(cat_name, "", avail)],
                ))
    return shows


def parse_search(output: dict, city: str, query: str, limit: int = 12) -> list[parse.MovieRef]:
    q = parse.tokens(query)
    items = [*(output.get("ns") or []), *(output.get("cs") or [])]
    best: dict[str, tuple[float, parse.MovieRef]] = {}
    for item in items:
        films = item.get("films") or []
        mid = str(item.get("id") or (films[0].get("filmCommonCode") if films else "") or "").strip()
        if not mid or not mid.isdigit():
            continue
        title = (item.get("n") or item.get("filmCommonName") or item.get("filmName") or f"PVR:{mid}").strip()
        title_clean = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip() or title
        slug = re.sub(r"[^a-z0-9]+", "-", title_clean.lower()).strip("-") or "movie"
        hay = parse.tokens(" ".join(filter(None, [
            title_clean, item.get("filmName"), item.get("otherlanguages"),
            *(f.get("filmName") or "" for f in films),
        ])))
        score = (sum(1 for t in q if any(h.startswith(t) for h in hay)) / len(q)) if q else 0.0
        if q and score == 0:
            continue
        ref = parse.MovieRef(title_clean.title() if title_clean.isupper() else title_clean,
                             city.lower(), slug, f"PVR:{mid}")
        if mid not in best or score > best[mid][0]:
            best[mid] = (score, ref)
    return [r for _, r in sorted(best.values(), key=lambda x: (-x[0], len(x[1].slug)))][:limit]


def _seatlayout_show_timing(output: dict) -> tuple[str, str, str]:
    """Extract (date_code YYYYMMDD, display_time '08:15 PM', screen_name) from seatlayout output."""
    sid = output.get("showId")
    for s in output.get("shows") or []:
        if sid is not None and s.get("sessionId") == sid:
            dc = to_date_code(s.get("showDate") or "")
            tstr = (s.get("showTime") or "").strip()
            return dc, tstr, str(s.get("screenName") or "").strip()
    # fallback: parse showDateTime e.g. 'Sat, 26 Dec, 8:15 PM - 11:18 PM' + UTC showTime '2026-12-26 14:45:00'
    dc = ""
    raw_st = (output.get("showTime") or "").strip()
    if len(raw_st) >= 19:
        try:
            ist_dt = datetime.strptime(raw_st[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=5, minutes=30)
            dc = ist_dt.strftime("%Y%m%d")
            tstr = ist_dt.strftime("%I:%M %p")
            return dc, tstr, ""
        except ValueError:
            pass
    sdt = (output.get("showDateTime") or "").strip()
    m = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", sdt, re.I)
    return dc, (m.group(1).upper() if m else sdt), ""


def _seat_cat_status(avail: int, total: int) -> str:
    if avail <= 0:
        return "0"
    if avail <= 5 or (total and avail / total <= 0.15):
        return "1"
    if total and avail / total <= 0.40:
        return "2"
    return "3"


def parse_seatlayout(output: dict, encrypted: str) -> bms_mod.CheckResult:
    """Turn a /v1/booking/ticketing/seatlayout response into a CheckResult."""
    booking_url = f"{PVR_WEB}/seatlayout/{encrypted}"
    cinema_name = (output.get("cinemaName") or "PVR Cinema").strip()
    cinema_code = str(output.get("cinemaCode") or "")
    film = output.get("filmData") or {}
    movie_name = (film.get("filmCommonName") or film.get("filmNameWeb") or film.get("filmName") or "").strip()
    if movie_name.isupper():
        movie_name = movie_name.title()
    exp = (output.get("experience") or film.get("format") or "").strip()
    lang = (film.get("language") or "").strip()
    lang_str = " • ".join(filter(None, [lang, exp]))

    dc, tstr, screen_name = _seatlayout_show_timing(output)
    price_list = output.get("priceList") or {}
    counts: dict[str, list[int]] = {}  # pc -> [avail, total]
    for row in output.get("rows") or []:
        for seat in row.get("s") or []:
            pc = seat.get("pc")
            st = seat.get("s")
            if not pc or st not in (1, 2):
                continue
            bucket = counts.setdefault(pc, [0, 0])
            bucket[1] += 1
            if st == 1:
                bucket[0] += 1

    categories: list[parse.Category] = []
    avail_total = 0
    seat_total = 0
    ordered_pcs = list(price_list.keys()) + [k for k in counts if k not in price_list]
    for pc in ordered_pcs:
        if pc not in counts:
            continue
        avail, total = counts[pc]
        avail_total += avail
        seat_total += total
        meta = price_list.get(pc) or {}
        desc = (meta.get("description") or pc).strip()
        raw_price = str(meta.get("price") or "").strip()
        price = str(int(float(raw_price))) if re.fullmatch(r"\d+(?:\.\d+)?", raw_price) else raw_price
        categories.append(parse.Category(desc, price, _seat_cat_status(avail, total)))

    attr = " · ".join(filter(None, [exp or screen_name, lang]))
    show = parse.Show(
        venue_code=cinema_code,
        venue_name=cinema_name,
        session_id=str(output.get("showId") or encrypted),
        date_code=dc,
        time=tstr,
        time_code=to_time_code(tstr),
        screen_attr=attr,
        categories=categories,
    )
    chips = parse_dates(output)
    if not chips and dc:
        chips = [parse.DateChip(dc, "BOOKABLE")]
    is_open = avail_total > 0
    detail = (
        f"{avail_total}/{seat_total} seat(s) available at {cinema_name} ({parse.fmt_date(dc)} {tstr})"
        if is_open
        else f"Sold out (0/{seat_total} seats) at {cinema_name} ({parse.fmt_date(dc)} {tstr})"
    )
    return bms_mod.CheckResult(
        status="open" if is_open else "not_open",
        detail=detail,
        via="pvr-http",
        movie_name=movie_name,
        language=lang_str,
        dates=[{"date_code": c.date_code, "status": c.status} for c in chips],
        shows=[show.to_dict()],
        all_venues=[cinema_name],
        scanned=[dc] if dc else [],
        state=parse.build_state([show], chips),
        booking_url=booking_url,
    )


# ---------------------------------------------------------------- HTTP client
class Pvr:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=20, follow_redirects=True)
        self._city_map: dict[str, str] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self, pvr_city: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "authorization": "Bearer",
            "chain": "PVR",
            "city": pvr_city,
            "appversion": "1.0",
            "platform": "WEBSITE",
            "country": "INDIA",
            "content-type": "application/json",
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-IN",
            "user-agent": UA,
        }
        if extra:
            h.update(extra)
        return h

    async def _post(self, path: str, body: dict, pvr_city: str, extra_headers: dict[str, str] | None = None) -> dict:
        r = await self._http.post(f"{PVR_API}/{path}", json=body, headers=self._headers(pvr_city, extra_headers))
        r.raise_for_status()
        return r.json()

    async def resolve_city(self, city: str) -> str:
        raw = (city or "").strip()
        key = raw.lower()
        if not key:
            return "Chennai"
        if key in PVR_CITIES:
            return PVR_CITIES[key]
        if key in self._city_map:
            return self._city_map[key]
        try:
            data = await self._post("v1/booking/content/city", {"lat": "0.000", "lng": "0.000"},
                                    "Delhi-NCR", {"flow": "PVRINOX"})
            out = data.get("output") or {}
            for item in [*(out.get("ot") or []), *(out.get("nb") or [])]:
                name = (item.get("name") or "").strip()
                if name:
                    self._city_map[name.lower()] = name
        except Exception as e:  # noqa: BLE001
            log.debug("PVR city list fetch failed: %s", e)
        return normalize_city(raw, self._city_map)

    async def msessions(self, mid: str, date_str: str, city: str) -> dict:
        pvr_city = await self.resolve_city(city)
        body = {
            "city": pvr_city,
            "mid": mid,
            "experience": "ALL",
            "specialTag": "ALL",
            "lat": "0.000",
            "lng": "0.000",
            "lang": "ALL",
            "format": "ALL",
            "dated": to_pvr_date(date_str),
            "time": "08:00-24:00",
            "cinetype": "ALL",
            "hc": "ALL",
            "adFree": False,
            "bbt": False,
        }
        return await self._post("v1/booking/content/msessions", body, pvr_city)

    async def movie_meta(self, mid: str, city: str) -> dict:
        pvr_city = await self.resolve_city(city)
        return await self._post(f"v1/booking/content/movie/v2?mid={mid}",
                                {"city": pvr_city, "mid": mid, "type": ""}, pvr_city)

    async def seatlayout(self, encrypted: str, city: str, dated: str = "NA") -> dict:
        pvr_city = await self.resolve_city(city)
        return await self._post("v1/booking/ticketing/seatlayout",
                                {"dated": to_pvr_date(dated), "encrypted": encrypted, "onPage": False, "layoutType": "NEW"},
                                pvr_city)

    async def search_movies(self, city: str, query: str) -> list[parse.MovieRef]:
        ref = parse.parse_movie_input(query, city)
        if ref:
            return [ref]
        pvr_city = await self.resolve_city(city)
        data = await self._post("v1/booking/content/search",
                                {"city": pvr_city, "lat": "0.000", "lng": "0.000", "type": "HOME"},
                                pvr_city)
        return parse_search(data.get("output") or {}, city, query)


async def _check_seatlayout(pvr: Pvr, encrypted: str, city: str, theatre: str, dates: str, periods: str) -> bms_mod.CheckResult:
    booking_url = f"{PVR_WEB}/seatlayout/{encrypted}"
    try:
        resp = await pvr.seatlayout(encrypted, city)
    except Exception as e:  # noqa: BLE001
        return bms_mod.CheckResult("error", f"{type(e).__name__}: {e}"[:300], booking_url=booking_url)
    if resp.get("result") != "success" or not resp.get("output"):
        return bms_mod.CheckResult("not_open", resp.get("msg") or "Show not available yet",
                                   via="pvr-http", booking_url=booking_url)
    res = parse_seatlayout(resp["output"], encrypted)
    if theatre or dates or periods:
        # re-filter only if user explicitly configured filters
        raw_show = res.shows[0]
        cats = [parse.Category(c["name"], c["price"], c["status"]) for c in raw_show["categories"]]
        show_obj = parse.Show(
            raw_show["venue_code"], raw_show["venue_name"], raw_show["session_id"],
            raw_show["date_code"], raw_show["time"], raw_show["time_code"], raw_show["screen_attr"], cats,
        )
        filtered = parse.filter_shows([show_obj], theatre, periods, dates)
        if not filtered:
            res.status = "not_open"
            res.shows = []
            res.state = parse.build_state([], [parse.DateChip(d["date_code"], d["status"]) for d in res.dates])
            res.detail = "Show does not match your filters"
    return res


async def check(pvr: Pvr, *, event_code: str, city: str, slug: str = "", theatre: str = "", dates: str = "",
                periods: str = "", max_dates: int = 10) -> bms_mod.CheckResult:
    """Check a PVR movie (PVR:<mid>) or specific seatlayout (PVRSL:<encrypted>)."""
    if event_code.startswith("PVRSL:"):
        return await _check_seatlayout(pvr, event_code[6:], city, theatre, dates, periods)

    mid = event_code[4:] if event_code.startswith("PVR:") else event_code
    pvr_city = await pvr.resolve_city(city)
    booking_url = f"{PVR_WEB}/moviesessions/{pvr_city}/{slug or 'movie'}/{mid}"
    try:
        first = await pvr.msessions(mid, "NA", city)
    except Exception as e:  # noqa: BLE001
        return bms_mod.CheckResult("error", f"{type(e).__name__}: {e}"[:300], booking_url=booking_url)

    if first.get("result") != "success" or not first.get("output"):
        movie_name = ""
        try:
            meta = await pvr.movie_meta(mid, city)
            if meta.get("result") == "success" and meta.get("output"):
                movie_name = parse_movie_info(meta["output"])["name"]
        except Exception:  # noqa: BLE001
            pass
        return bms_mod.CheckResult("not_open", "Not open for booking yet", via="pvr-http",
                                   movie_name=movie_name, booking_url=booking_url)

    out = first["output"]
    info = parse_movie_info(out)
    chips = parse_dates(out)
    shows = parse_shows(out)
    fetched_dates = {s.date_code for s in shows if s.date_code}
    scanned = set(fetched_dates)
    wanted = {d.strip() for d in dates.split(",") if d.strip()}
    todo = [c.date_code for c in chips if c.status == "BOOKABLE" and c.date_code not in fetched_dates
            and (not wanted or c.date_code in wanted)]

    for dc in todo[: max(0, max_dates - 1)]:
        try:
            more = await pvr.msessions(mid, dc, city)
            if more.get("result") == "success" and more.get("output"):
                shows += parse_shows(more["output"])
                scanned.add(dc)
        except Exception as e:  # noqa: BLE001
            log.warning("PVR date %s fetch failed: %s", dc, e)
        await asyncio.sleep(random.uniform(0.3, 0.9))

    filtered = parse.filter_shows(shows, theatre, periods, dates)
    bookable = [c for c in chips if c.status == "BOOKABLE"]
    res = bms_mod.CheckResult(
        status="open" if filtered else "not_open",
        via="pvr-http",
        movie_name=info["name"],
        language=info["language"],
        dates=[{"date_code": c.date_code, "status": c.status} for c in chips],
        shows=[s.to_dict() for s in filtered],
        all_venues=sorted({s.venue_name for s in shows}),
        scanned=sorted(scanned),
        state=parse.build_state(filtered, chips),
        booking_url=booking_url,
    )
    venues = parse.group_by_venue(filtered)
    if filtered:
        res.detail = f"{len(filtered)} show(s) at {len(venues)} venue(s): " + ", ".join(list(venues)[:3])
    elif shows:
        res.detail = f"Booking open in {pvr_city} ({len({s.venue_name for s in shows})} venues) but nothing matches your filters yet"
    elif bookable:
        res.detail = f"{len(bookable)} date(s) bookable but no showtimes returned"
    else:
        res.detail = "Not open for booking yet"
    return res
