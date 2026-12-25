"""PVR Cinemas parsing, monitor, and bot flow tests (offline with fixtures)."""
import asyncio

from app import db, monitor, notify, parse, pvr
from app import telegram_bot as tb
from tests.test_bot import OWNER, btn, make_bot, msg

PVR_NOT_OPEN_RESP = {"status": 204, "code": 12001, "result": "error", "msg": "No Record Found", "output": None}

PVR_MSESSIONS_DAY1 = {
    "status": 302,
    "code": 10001,
    "result": "success",
    "output": {
        "movie": {"filmCommonName": "DUNE PART THREE", "filmName": "DUNE PART THREE (ENGLISH)"},
        "languages": ["English"],
        "experiences": ["IMAX", "LASER"],
        "days": [
            {"dt": "2026-12-25", "enable": True},
            {"dt": "2026-12-26", "enable": True},
            {"dt": "2026-12-27", "enable": False},
        ],
        "movieCinemaSessions": [
            {
                "cinema": {"theatreId": "333", "name": "King's PVR IMAX with Laser - Priya Delhi"},
                "experienceSessions": [
                    {
                        "experience": "IMAX",
                        "shows": [
                            {
                                "sessionId": 6493,
                                "showDate": "2026-12-25",
                                "showTime": "08:15 PM",
                                "experience": "IMAX",
                                "language": "English",
                                "status": 1,
                                "statusTxt": "Available",
                                "encrypted": "cCw1tGGtMyM4RA7tBa1(EQ==",
                            },
                            {
                                "sessionId": 6494,
                                "showDate": "2026-12-25",
                                "showTime": "11:30 AM",
                                "experience": "IMAX",
                                "language": "English",
                                "status": 0,
                                "statusTxt": "Lapsed",
                                "encrypted": "abc==",
                            },
                        ],
                    }
                ],
            }
        ],
    },
}

PVR_MSESSIONS_DAY2 = {
    "status": 302,
    "code": 10001,
    "result": "success",
    "output": {
        "movie": {"filmCommonName": "DUNE PART THREE"},
        "languages": ["English"],
        "experiences": ["IMAX"],
        "days": PVR_MSESSIONS_DAY1["output"]["days"],
        "movieCinemaSessions": [
            {
                "cinema": {"theatreId": "333", "name": "King's PVR IMAX with Laser - Priya Delhi"},
                "experienceSessions": [
                    {
                        "experience": "IMAX",
                        "shows": [
                            {
                                "sessionId": 6501,
                                "showDate": "2026-12-26",
                                "showTime": "05:00 PM",
                                "experience": "IMAX",
                                "language": "English",
                                "status": 2,
                                "statusTxt": "Filling Up Fast",
                                "encrypted": "def==",
                            }
                        ],
                    }
                ],
            }
        ],
    },
}


def _seatlayout_resp(recliner_avail: int, prime_avail: int) -> dict:
    seats_re = [{"s": 1 if i < recliner_avail else 2, "pc": "RE-RECLINER"} for i in range(4)]
    seats_pe = [{"s": 1 if i < prime_avail else 2, "pc": "PE-PRIME"} for i in range(10)]
    return {
        "status": 200,
        "code": 10001,
        "result": "success",
        "output": {
            "cinemaCode": "333",
            "cinemaName": "King's PVR IMAX with Laser - Priya Delhi",
            "showId": 6493,
            "experience": "IMAX",
            "filmData": {"filmCommonName": "DUNE PART THREE", "language": "English", "format": "IMAX"},
            "days": [{"dt": "2026-12-26", "enable": True}],
            "shows": [{"sessionId": 6493, "showDate": "2026-12-26", "showTime": "08:15 PM", "screenName": "SCREEN 1"}],
            "priceList": {
                "RE-RECLINER": {"description": "RECLINER", "price": "1800.00"},
                "PE-PRIME": {"description": "PRIME", "price": "550.00"},
            },
            "rows": [
                {"s": seats_re},
                {"s": seats_pe},
            ],
        },
    }


def test_parse_pvr_urls_and_codes():
    r1 = parse.parse_movie_input("https://www.pvrcinemas.com/moviesessions/Delhi-NCR/DUNE-PART-THREE/35313", "chennai")
    assert r1 is not None
    assert (r1.source, r1.city, r1.slug, r1.event_code, r1.title) == (
        "pvr", "delhi-ncr", "dune-part-three", "PVR:35313", "Dune Part Three"
    )
    assert r1.url == "https://www.pvrcinemas.com/moviesessions/delhi-ncr/dune-part-three/35313"

    r2 = parse.parse_movie_input("https://www.pvrcinemas.com/moviesessions/Delhi-NCR/DUNE-PART-THREE/35313/IMAX", "chennai")
    assert r2 is not None and r2.event_code == "PVR:35313"

    r3 = parse.parse_movie_input("https://www.inoxmovies.com/comingsoon/DUNE-PART-THREE/35313", "mumbai")
    assert r3 is not None and r3.event_code == "PVR:35313" and r3.city == "mumbai"

    r4 = parse.parse_movie_input("https://www.pvrcinemas.com/seatlayout/cCw1tGGtMyM4RA7tBa1(EQ==", "chennai")
    assert r4 is not None
    assert r4.source == "pvr_seat"
    assert r4.event_code == "PVRSL:cCw1tGGtMyM4RA7tBa1(EQ=="
    assert r4.url == "https://www.pvrcinemas.com/seatlayout/cCw1tGGtMyM4RA7tBa1(EQ=="

    r5 = parse.parse_movie_input("pvr:35313", "delhi-ncr")
    assert r5 is not None and r5.event_code == "PVR:35313"


def test_pvr_parsers_and_search():
    assert pvr.normalize_city("delhi-ncr") == "Delhi-NCR"
    assert pvr.normalize_city("bangalore") == "Bengaluru"
    assert pvr.to_time_code("08:15 PM") == "2015"
    assert pvr.to_time_code("12:30 AM") == "0030"

    out = PVR_MSESSIONS_DAY1["output"]
    assert pvr.parse_movie_info(out) == {"name": "Dune Part Three", "language": "English • IMAX, LASER"}
    assert [(d.date_code, d.status) for d in pvr.parse_dates(out)] == [
        ("20261225", "BOOKABLE"), ("20261226", "BOOKABLE"), ("20261227", "NOT_OPEN")
    ]
    shows = pvr.parse_shows(out)
    assert len(shows) == 2
    assert shows[0].time_code == "2015" and shows[0].available is True
    assert shows[1].time_code == "1130" and shows[1].available is False
    assert len(parse.filter_shows(shows, theatre="Priya Delhi", periods="night")) == 1

    refs = pvr.parse_search({
        "ns": [{"id": "35313", "n": "DUNE PART THREE", "filmName": "DUNE PART THREE (ENGLISH)"}],
        "cs": [{"id": "39791", "n": "AAKRUTI", "filmName": "AAKRUTI (MARATHI)"}],
    }, "delhi-ncr", "dune")
    assert len(refs) == 1 and refs[0].event_code == "PVR:35313"


def test_pvr_monitor_movie_and_seatlayout(monkeypatch):
    sent = []

    async def fake_send(title, body_html, body_plain, url=""):
        sent.append((title, body_plain, url))
        return {"dashboard": "sent"}

    class FakePvr:
        def __init__(self):
            self.ms_mode = "not_open"
            self.seat_resp = _seatlayout_resp(0, 0)

        async def resolve_city(self, city):
            return pvr.normalize_city(city)

        async def msessions(self, mid, date_str, city):
            if self.ms_mode == "not_open":
                return PVR_NOT_OPEN_RESP
            if date_str == "20261226":
                return PVR_MSESSIONS_DAY2
            return PVR_MSESSIONS_DAY1

        async def movie_meta(self, mid, city):
            return {"result": "success", "output": {"movie": {"filmCommonName": "DUNE PART THREE"}}}

        async def seatlayout(self, encrypted, city, dated="NA"):
            return self.seat_resp

    fake = FakePvr()
    monkeypatch.setattr(notify, "send_all", fake_send)
    monkeypatch.setattr(monitor, "pvr_client", fake)

    # 1. Movie sessions watch
    wid = db.create_watch(title="PVR:35313", city="delhi-ncr", slug="dune-part-three",
                          event_code="PVR:35313", theatre="Priya Delhi", interval_sec=120)
    run = lambda w_id: asyncio.run(monitor.run_check(db.get_watch(w_id)))  # noqa: E731

    w = run(wid)
    assert w["status"] == "not_open" and w["title"] == "Dune Part Three" and sent == []

    fake.ms_mode = "open"
    w = run(wid)
    assert w["status"] == "open" and len(w["last_result"]["shows"]) == 3 and len(sent) == 1
    assert "Dune Part Three" in sent[0][0] and "pvrcinemas.com/moviesessions/Delhi-NCR" in sent[0][2]

    w = run(wid)  # unchanged -> no duplicate alert
    assert len(sent) == 1

    # 2. Seatlayout watch: sold out -> seat opens
    wid2 = db.create_watch(title="PVR Seat Layout", city="delhi-ncr", slug="seatlayout",
                           event_code="PVRSL:cCw1tGGtMyM4RA7tBa1(EQ==", interval_sec=120)
    w2 = run(wid2)
    assert w2["status"] == "not_open" and "Sold out (0/14 seats)" in w2["status_detail"] and w2["title"] == "Dune Part Three"
    assert len(sent) == 1

    fake.seat_resp = _seatlayout_resp(2, 0)
    w2 = run(wid2)
    assert w2["status"] == "open" and "2/14 seat(s) available" in w2["status_detail"] and len(sent) == 2
    assert "seatlayout/cCw1tGGtMyM4RA7tBa1(EQ==" in sent[1][2]


def test_bot_handles_pvr_and_seatlayout(monkeypatch):
    b, sent, checks = make_bot(monkeypatch)
    run = lambda u: asyncio.run(b.handle(u))  # noqa: E731

    # Seatlayout URL skips theatre question and goes straight to interval
    run(msg(OWNER, "https://www.pvrcinemas.com/seatlayout/cCw1tGGtMyM4RA7tBa1(EQ=="))
    assert "PVR Seat Layout" in sent[-1][1] and "How often" in sent[-1][1]
    run(btn(OWNER, "ni:180"))
    w = db.list_watches()[0]
    assert w["event_code"] == "PVRSL:cCw1tGGtMyM4RA7tBa1(EQ==" and checks == [w["id"]]

    # Movie sessions URL asks theatre as usual
    run(msg(OWNER, "https://www.pvrcinemas.com/moviesessions/Delhi-NCR/DUNE-PART-THREE/35313"))
    assert "Which theatre" in sent[-1][1] and "Delhi-Ncr" in sent[-1][1]
    run(msg(OWNER, "Priya"))
    run(btn(OWNER, "ni:120"))
    w2 = db.list_watches()[0]
    assert w2["event_code"] == "PVR:35313" and w2["city"] == "delhi-ncr" and w2["theatre"] == "Priya"
    asyncio.run(b.aclose())
