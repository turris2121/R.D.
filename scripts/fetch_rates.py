#!/usr/bin/env python3
"""Fetch US and Mexico rates, meeting calendars and implied move odds.

Writes site/data/rates.json. Every source is cached in data/raw/; if a fetch
fails the previous cache is used and the page shows a warning.

Usage:  python scripts/fetch_rates.py
Env:    BANXICO_TOKEN  (free: https://www.banxico.org.mx/SieAPIRest/service/v1/token)
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "site" / "data"
CONFIG = json.loads((ROOT / "config.json").read_text())

UA = "Mozilla/5.0 (compatible; rates-dashboard/1.0; open-data dashboard)"
S = requests.Session()
S.headers["User-Agent"] = UA

TODAY = dt.date.today()
HISTORY_START = TODAY - dt.timedelta(days=365 * 4)
WARNINGS: list[str] = []


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    log("WARNING: " + msg)
    WARNINGS.append(msg)


def get(url: str, tries: int = 3, **kw) -> requests.Response:
    last = None
    for i in range(tries):
        try:
            r = S.get(url, timeout=60, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def cached(name: str, fetch):
    """Run fetch(); store the result. On failure fall back to the stored copy."""
    path = RAW / f"{name}.json"
    try:
        data = fetch()
        RAW.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched": TODAY.isoformat(), "data": data}, ensure_ascii=False))
        return data, TODAY.isoformat()
    except Exception as e:  # noqa: BLE001 - any failure falls back to cache
        if path.exists():
            old = json.loads(path.read_text())
            warn(f"{name}: falló la descarga ({e}); se usa la copia del {old['fetched']}")
            return old["data"], old["fetched"]
        warn(f"{name}: falló la descarga ({e}) y no hay copia guardada")
        return None, None


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #
def fetch_fred() -> dict:
    """FRED's public CSV endpoint (no key). One request per series."""
    out = {}
    for key, sid in CONFIG["fred_series"].items():
        r = get("https://fred.stlouisfed.org/graph/fredgraph.csv", tries=1,
                params={"id": sid, "cosd": HISTORY_START.isoformat()})
        rows = list(csv.reader(io.StringIO(r.text)))[1:]
        pts = [[d, float(v)] for d, v in rows if v not in (".", "")]
        if not pts:
            raise RuntimeError(f"FRED {sid} returned no data")
        out[key] = {"id": sid, "points": pts}
    return out


TREASURY_COLS = {"tbill_1m": "1 Mo", "tbill_3m": "3 Mo", "tbill_6m": "6 Mo",
                 "tbill_1y": "1 Yr", "ust_2y": "2 Yr", "ust_5y": "5 Yr", "ust_10y": "10 Yr"}


def fetch_us() -> dict:
    """NY Fed (EFFR + target range, SOFR) and Treasury (yield curve). Both are the
    original publishers and answer cloud servers reliably; FRED is the fallback."""
    try:
        return fetch_us_official()
    except Exception as e:  # noqa: BLE001
        log(f"NY Fed / Treasury failed ({e}); trying FRED")
        return fetch_fred()


def fetch_us_official() -> dict:
    span = {"startDate": HISTORY_START.isoformat(), "endDate": TODAY.isoformat()}
    effr = get("https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json", params=span).json()["refRates"]
    sofr = get("https://markets.newyorkfed.org/api/rates/secured/sofr/search.json", params=span).json()["refRates"]
    effr.sort(key=lambda r: r["effectiveDate"])
    sofr.sort(key=lambda r: r["effectiveDate"])
    out = {
        "effr": {"id": "NY Fed EFFR", "points": [[r["effectiveDate"], float(r["percentRate"])] for r in effr]},
        "fed_upper": {"id": "NY Fed target", "points": [[r["effectiveDate"], float(r["targetRateTo"])] for r in effr]},
        "fed_lower": {"id": "NY Fed target", "points": [[r["effectiveDate"], float(r["targetRateFrom"])] for r in effr]},
        "sofr": {"id": "NY Fed SOFR", "points": [[r["effectiveDate"], float(r["percentRate"])] for r in sofr]},
    }
    rows = []
    for year in range(HISTORY_START.year, TODAY.year + 1):
        r = get(f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                f"daily-treasury-rates.csv/{year}/all",
                params={"type": "daily_treasury_yield_curve", "field_tdr_date_value": year, "_format": "csv"})
        rows += list(csv.DictReader(io.StringIO(r.text)))
    for key, col in TREASURY_COLS.items():
        pts = []
        for row in rows:
            v = (row.get(col) or "").strip()
            if not v:
                continue
            mm, dd, yy = row["Date"].split("/")
            pts.append([f"{yy}-{mm}-{dd}", float(v)])
        pts.sort()
        out[key] = {"id": f"Treasury {col}", "points": pts}
    for k, v in out.items():
        if not v["points"]:
            raise RuntimeError(f"{k}: no data")
    return out


def fetch_fix_long() -> list:
    """USD/MXN FIX since 2014, to measure how the peso moves around elections."""
    token = os.environ.get("BANXICO_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BANXICO_TOKEN is not set")
    url = f"https://www.banxico.org.mx/SieAPIRest/service/v1/series/SF43718/datos/2014-01-01/{TODAY.isoformat()}"
    j = get(url, headers={"Bmx-Token": token, "Accept": "application/json"}).json()
    pts = []
    for d in j["bmx"]["series"][0].get("datos") or []:
        v = d["dato"].replace(",", "")
        if v in ("N/E", ""):
            continue
        dd, mm, yy = d["fecha"].split("/")
        pts.append([f"{yy}-{mm}-{dd}", float(v)])
    if len(pts) < 1000:
        raise RuntimeError("FIX history too short")
    return pts


def fetch_banxico() -> dict:
    token = os.environ.get("BANXICO_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BANXICO_TOKEN is not set")
    series = CONFIG["banxico_series"]
    ids = ",".join(s["id"] for s in series.values())
    url = (f"https://www.banxico.org.mx/SieAPIRest/service/v1/series/{ids}/datos/"
           f"{HISTORY_START.isoformat()}/{TODAY.isoformat()}")
    j = get(url, headers={"Bmx-Token": token, "Accept": "application/json"}).json()
    by_id = {s["idSerie"]: s for s in j["bmx"]["series"]}
    out = {}
    for key, spec in series.items():
        s = by_id.get(spec["id"])
        if not s:
            warn(f"La serie de Banxico {spec['id']} ({key}) no vino en la respuesta")
            continue
        pts = []
        for d in s.get("datos") or []:
            v = d["dato"].replace(",", "")
            if v in ("N/E", ""):
                continue
            dd, mm, yy = d["fecha"].split("/")
            pts.append([f"{yy}-{mm}-{dd}", float(v)])
        out[key] = {"id": spec["id"], "title": s.get("titulo", ""), "points": pts}
    return out


MONTHS_EN = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTHS_ES = {m: i for i, m in enumerate(
    ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
     "septiembre", "octubre", "noviembre", "diciembre"], 1)}


def fetch_fomc() -> list[dict]:
    """Parse federalreserve.gov's FOMC calendar. Decision day = last meeting day."""
    t = get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm").text
    parts = re.split(r"(\d{4}) FOMC Meetings", t)
    meetings = []
    for i in range(1, len(parts) - 1, 2):
        year, body = int(parts[i]), parts[i + 1]
        pairs = re.findall(
            r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<',
            body, flags=re.S)
        for month_txt, date_txt in pairs:
            months = [MONTHS_EN[m[:3].lower()] for m in re.findall(r"[A-Za-z]+", month_txt)
                      if m[:3].lower() in MONTHS_EN]
            days = [int(x) for x in re.findall(r"\d+", date_txt)]
            if not months or not days:
                continue
            m = months[-1]
            y = year + 1 if (len(months) > 1 and months[-1] < months[0]) else year
            meetings.append({
                "date": dt.date(y, m, days[-1]).isoformat(),
                "label": f"{month_txt.strip()} {date_txt.strip()}",
                "sep": "*" in date_txt,
                "unscheduled": "unscheduled" in date_txt.lower(),
            })
    if len(meetings) < 8:
        raise RuntimeError(f"only {len(meetings)} FOMC meetings parsed; page layout may have changed")
    return sorted({m["date"]: m for m in meetings}.values(), key=lambda m: m["date"])


def parse_banxico_calendar_pdf(text: str) -> tuple[int, list[str]]:
    """Banxico's calendar PDF lists announcements, minutes and reports in loose
    columns with footnote digits glued on. An announcement is the date whose
    minutes follow exactly 14 days later (December's minutes land in January)."""
    ym = re.search(r"Calendario\s+(\d{4})", text)
    if not ym:
        raise RuntimeError("year not found in calendar PDF")
    year = int(ym.group(1))
    cands: set[dt.date] = set()
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-zé]+)\s+([\d ]+)\s*$", line)
        if not m or m.group(1).lower() not in MONTHS_ES:
            continue
        month = MONTHS_ES[m.group(1).lower()]
        for tok in m.group(2).split():
            n = int(tok)
            while n > 31:          # strip a glued-on footnote marker
                n //= 10
            try:
                cands.add(dt.date(year, month, n))
            except ValueError:
                pass
    week2 = dt.timedelta(days=14)
    ann = sorted(d for d in cands if d + week2 in cands and d.weekday() == 3)
    minutes = {d + week2 for d in ann}
    ann += [d for d in cands if d.month == 12 and d.weekday() == 3 and d not in minutes and d not in ann]
    ann = sorted(ann)
    if not 6 <= len(ann) <= 10:
        raise RuntimeError(f"parsed {len(ann)} announcement dates; expected about 8")
    return year, [d.isoformat() for d in ann]


def fetch_banxico_calendar() -> dict:
    from pypdf import PdfReader  # imported here so the rest runs without it

    page = get("https://www.banxico.org.mx/publicaciones-y-prensa/"
               "anuncios-de-las-decisiones-de-politica-monetaria/"
               "anuncios-politica-monetaria-t.html").text
    links = re.findall(r'href="([^"]+\.pdf)"[^>]*data-title="Calendario[^"]*"', page)
    if not links:
        raise RuntimeError("calendar PDF link not found on Banxico page")
    # Keep previously parsed years so past meetings stay listed after the link moves on.
    old = RAW / "banxico_calendar.json"
    years = json.loads(old.read_text())["data"] if old.exists() else {}
    for href in dict.fromkeys(links):
        url = href if href.startswith("http") else "https://www.banxico.org.mx" + href
        pdf = get(url.replace("{", "%7B").replace("}", "%7D")).content
        text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf)).pages)
        year, dates = parse_banxico_calendar_pdf(text)
        years[str(year)] = dates
    return years


# --------------------------------------------------------------------------- #
# Derived numbers
# --------------------------------------------------------------------------- #
def latest(series: dict | None):
    if not series or not series.get("points"):
        return None
    d, v = series["points"][-1]
    return {"date": d, "value": v}


def value_on(points: list, day: str):
    """Last value on or before `day`."""
    v = None
    for d, x in points:
        if d > day:
            break
        v = x
    return v


def changes(points: list) -> list[dict]:
    out, prev = [], None
    for d, v in points:
        if prev is not None and abs(v - prev) > 1e-9:
            out.append({"date": d, "from": prev, "to": v, "bp": round((v - prev) * 100)})
        prev = v
    return out


def step_series(points: list) -> list:
    """Keep only the points where the value changes (plus the last one)."""
    out = []
    for d, v in points:
        if not out or abs(out[-1][1] - v) > 1e-9:
            out.append([d, v])
    if points and out[-1][0] != points[-1][0]:
        out.append(points[-1])
    return out


def decisions(meeting_dates: list[str], points: list) -> list[dict]:
    """For each past meeting, compare the rate the day before with 5 days after."""
    out = []
    for d in meeting_dates:
        day = dt.date.fromisoformat(d)
        if day >= TODAY:
            continue
        before = value_on(points, (day - dt.timedelta(days=1)).isoformat())
        after = value_on(points, (day + dt.timedelta(days=5)).isoformat())
        if before is None or after is None:
            continue
        bp = round((after - before) * 100)
        out.append({"date": d, "bp": bp, "rate": after,
                    "action": "hike" if bp > 0 else "cut" if bp < 0 else "hold"})
    return out


def implied_odds(policy: float, bills: list[tuple[int, dict | None, float, float]],
                 next_meeting: str | None) -> dict | None:
    """Estimate move odds at the next meeting from short bill yields.

    If the bank moves by `step` at a meeting k days from now, the average rate
    over the next h days changes by step*(h-k)/h. So the bill yield (minus its
    usual basis) tells us the probability-weighted move.
    """
    if next_meeting is None:
        return None
    step = CONFIG["probability"]["step_pp"]
    k = (dt.date.fromisoformat(next_meeting) - TODAY).days
    for h, obs, basis, iqr in bills:
        if obs is None or h <= k or (h - k) / h < 0.34:
            continue
        w = (h - k) / h
        excess = (obs["value"] - basis) - policy                   # pp over the bill's life
        implied_move = excess / w                                  # pp at the meeting
        # Weak = the reading sits inside the middle half of the bill's normal noise.
        # Mixed = a longer bill doesn't point the same way beyond its own noise.
        signal = "weak" if abs(excess) <= iqr / 2 else "clear"
        checks = []
        for h2, obs2, basis2, iqr2 in bills:
            if obs2 is None or h2 <= h:
                continue
            ex2 = (obs2["value"] - basis2) - policy
            checks.append({"days": h2, "excess_bp": round(ex2 * 100, 1), "noise_bp": round(iqr2 * 50, 1)})
            if signal == "clear" and (ex2 * excess < 0 or abs(ex2) <= iqr2 / 2):
                signal = "mixed"
        p = implied_move / step                                    # in 25 bp moves
        a = abs(p)
        direction = "hike" if p > 0 else "cut"
        if a <= 1:
            odds = {"hold": 1 - a, direction: a}
            big = 0.0
        else:
            big = min(a - 1, 1.0)
            odds = {"hold": 0.0, direction: 1.0}
        return {
            "meeting": next_meeting, "days_to_meeting": k,
            "instrument_days": h, "instrument_yield": obs["value"], "instrument_date": obs["date"],
            "policy_rate": policy, "basis": basis, "noise_iqr": iqr, "signal": signal,
            "excess_bp": round(excess * 100, 1), "longer_bills": checks,
            "implied_move_bp": round(implied_move * 100, 1),
            "p_hold": round(odds.get("hold", 0.0), 3),
            "p_cut": round(odds.get("cut", 0.0), 3),
            "p_hike": round(odds.get("hike", 0.0), 3),
            "p_50bp": round(big, 3),
        }
    return None


def empirical_basis(bill: dict | None, policy_pts: list, change_dates: list[str], h: int) -> tuple[float, float]:
    """Median of (bill yield - average policy rate actually in force over the
    bill's life) across the last 2 years. Comparing with what really happened,
    rather than with the rate on the day, removes the effect of expected moves,
    so what's left is the bill's usual spread. Works even when the bank moved often."""
    if not bill or not policy_pts:
        return 0.0, 0.0
    start = TODAY - dt.timedelta(days=730)
    spreads = []
    for d, y in bill["points"]:
        day = dt.date.fromisoformat(d)
        if day < start or day + dt.timedelta(days=h) > TODAY:
            continue
        vals = [value_on(policy_pts, (day + dt.timedelta(days=i)).isoformat()) for i in range(0, h, 7)]
        vals = [v for v in vals if v is not None]
        if vals:
            spreads.append(y - sum(vals) / len(vals))
    if len(spreads) < 10:
        warn(f"No hay suficiente historia para medir el diferencial usual del instrumento a {h} días; se asume 0")
        return 0.0, 0.0
    spreads.sort()
    n = len(spreads)
    iqr = spreads[(3 * n) // 4] - spreads[n // 4]
    return round(spreads[n // 2], 3), round(iqr, 3)


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


FX_HORIZONS = [("1 mes", 30, "cetes_28", "tbill_1m"), ("3 meses", 91, "cetes_91", "tbill_3m"),
               ("6 meses", 182, "cetes_182", "tbill_6m"), ("1 año", 364, "cetes_364", "tbill_1y")]


def fx_outlook(fix: dict | None, bmx: dict, us: dict, elections: list[dict]) -> dict | None:
    """USD/MXN odds per horizon.

    Centre: the forward rate (spot adjusted for the CETES vs T-bill gap), which is
    what the market prices in, not a forecast. Width: the last year's realized
    volatility of the FIX. Model: lognormal around the forward.
    """
    if not fix or len(fix.get("points", [])) < 200:
        return None
    pts = fix["points"]
    spot, spot_date = pts[-1][1], pts[-1][0]
    rets = [math.log(b[1] / a[1]) for a, b in zip(pts[-253:-1], pts[-252:])]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) * 252)
    out = []
    for label, days, mx_key, us_key in FX_HORIZONS:
        mx, usr = latest(bmx.get(mx_key)), latest(us.get(us_key))
        if not mx or not usr:
            continue
        fwd = spot * (1 + mx["value"] / 100 * days / 360) / (1 + usr["value"] / 100 * days / 360)
        t = days / 365
        sd = vol * math.sqrt(t)
        mu = math.log(fwd / spot) - sd * sd / 2
        z = 1.2816
        horizon_end = (TODAY + dt.timedelta(days=days)).isoformat()
        out.append({
            "label": label, "days": days, "forward": round(fwd, 4),
            "forward_pct": round((fwd / spot - 1) * 100, 2),
            "p_usd_up": round(1 - norm_cdf((0 - mu) / sd), 3),
            "p_up_5": round(1 - norm_cdf((math.log(1.05) - mu) / sd), 3),
            "p_down_5": round(norm_cdf((math.log(0.95) - mu) / sd), 3),
            "range80": [round(spot * math.exp(mu - z * sd), 2), round(spot * math.exp(mu + z * sd), 2)],
            "mx_rate": mx["value"], "us_rate": usr["value"],
            "events": [e["name"] for e in elections if TODAY.isoformat() <= e["date"] <= horizon_end],
        })
    return {"spot": spot, "spot_date": spot_date, "vol_annual": round(vol * 100, 2), "horizons": out}


ELECTION_WINDOW = (5, 10)   # days before / after election day


def election_fx(fix_long: list | None, fx: dict | None, bmx: dict, us: dict,
                elections: list[dict], history: dict) -> dict | None:
    """Odds for USD/MXN around each upcoming election.

    1. From the FIX since 2014, measure the normal 15-day move and the move in
       the same window around past elections in each country.
    2. Extra election variance = (election-window variance - normal variance).
    3. For each upcoming election: lognormal around the forward to 10 days after
       election day, with normal variance plus that extra variance.
    """
    if not fix_long or not fx:
        return None
    pts = [(dt.date.fromisoformat(d), v) for d, v in fix_long]

    def at(day):
        v = None
        for d, x in pts:
            if d > day:
                break
            v = x
        return v

    b, a = ELECTION_WINDOW
    normal = []
    day = pts[0][0] + dt.timedelta(days=b)
    while day + dt.timedelta(days=a) < pts[-1][0]:
        x0, x1 = at(day - dt.timedelta(days=b)), at(day + dt.timedelta(days=a))
        if x0 and x1:
            normal.append(math.log(x1 / x0))
        day += dt.timedelta(days=5)
    normal_var = sum(m * m for m in normal) / len(normal)

    stats = {}
    for country in ("MX", "US"):
        moves = []
        for d in history.get(country, []):
            e = dt.date.fromisoformat(d)
            if e + dt.timedelta(days=a) > pts[-1][0] or e - dt.timedelta(days=b) < pts[0][0]:
                continue
            moves.append({"date": d, "move_pct": round(math.log(at(e + dt.timedelta(days=a)) /
                                                             at(e - dt.timedelta(days=b))) * 100, 2)})
        if moves:
            ev = sum((m["move_pct"] / 100) ** 2 for m in moves) / len(moves)
            stats[country] = {"moves": moves, "election_sd_pct": round(math.sqrt(ev) * 100, 2),
                              "extra_var": max(0.0, ev - normal_var)}
    spot, vol = fx["spot"], fx["vol_annual"] / 100

    def rates_for(days):
        for limit, mx_key, us_key in ((45, "cetes_28", "tbill_1m"), (120, "cetes_91", "tbill_3m"),
                                      (270, "cetes_182", "tbill_6m"), (500, "cetes_364", "tbill_1y"),
                                      (1100, "cetes_728", "ust_2y"), (10 ** 6, "bono_5y", "ust_5y")):
            if days <= limit:
                return latest(bmx.get(mx_key)), latest(us.get(us_key))

    def odds(fwd, var):
        sd = math.sqrt(var)
        mu = math.log(fwd / spot) - var / 2
        return {"p_usd_up": round(1 - norm_cdf(-mu / sd), 3),
                "p_up_5": round(1 - norm_cdf((math.log(1.05) - mu) / sd), 3),
                "p_down_5": round(norm_cdf((math.log(0.95) - mu) / sd), 3),
                "range80": [round(spot * math.exp(mu - 1.2816 * sd), 2), round(spot * math.exp(mu + 1.2816 * sd), 2)]}

    out = []
    for e in elections:
        if e["days_until"] < 0 or e["country"] not in stats:
            continue
        days = e["days_until"] + a
        mx, usr = rates_for(days)
        if not mx or not usr:
            continue
        t = days / 365
        fwd = spot * (1 + mx["value"] / 100) ** t / (1 + usr["value"] / 100) ** t
        base = vol * vol * t
        with_e = odds(fwd, base + stats[e["country"]]["extra_var"])
        without = odds(fwd, base)
        # Election-week risk: the 15-day move around election day, centred on 0.
        esd = stats[e["country"]]["election_sd_pct"] / 100
        nsd = math.sqrt(normal_var)
        week = {
            "sd_pct": round(esd * 100, 2), "normal_sd_pct": round(nsd * 100, 2),
            "p_big5": round(2 * (1 - norm_cdf(math.log(1.05) / esd)), 3),
            "p_big5_normal": round(2 * (1 - norm_cdf(math.log(1.05) / nsd)), 3),
            "p_weaker3": round(1 - norm_cdf(math.log(1.03) / esd), 3),
            "p_stronger3": round(norm_cdf(math.log(0.97) / esd), 3),
            "range80_pct": [round((math.exp(-1.2816 * esd) - 1) * 100, 1), round((math.exp(1.2816 * esd) - 1) * 100, 1)],
        }
        out.append({"week": week, "id": e["id"], "name": e["name"], "country": e["country"], "date": e["date"],
                    "days_until": e["days_until"], "horizon_days": days, "forward": round(fwd, 2),
                    "with_election": with_e, "without_election": without,
                    "p_big_move": round(with_e["p_up_5"] + with_e["p_down_5"], 3),
                    "p_big_move_base": round(without["p_up_5"] + without["p_down_5"], 3)})
    return {"normal_sd_pct": round(math.sqrt(normal_var) * 100, 2),
            "window": f"{b} días antes a {a} días después",
            "history": {k: {kk: vv for kk, vv in v.items() if kk != "extra_var"} for k, v in stats.items()},
            "elections": out}


def next_after(dates: list[str]) -> str | None:
    return next((d for d in dates if d >= TODAY.isoformat()), None)


def pair(label, us_key, mx_key, us, mx, us_name, mx_name):
    u, m = latest(us.get(us_key)), latest(mx.get(mx_key))
    row = {"label": label, "us_name": us_name, "mx_name": mx_name, "us": u, "mx": m,
           "spread_pp": None, "relative_pct": None}
    if u and m:
        row["spread_pp"] = round(m["value"] - u["value"], 2)
        if u["value"]:
            row["relative_pct"] = round((m["value"] - u["value"]) / u["value"] * 100, 1)
    return row


# --------------------------------------------------------------------------- #
# --- yield curve shape ----------------------------------------------------------
TENOR_YEARS = {"1 mes": 1 / 12, "3 meses": 0.25, "6 meses": 0.5, "1 año": 1, "2 años": 2,
               "5 años": 5, "10 años": 10}


def curve_shape(tasa: list[dict], side: str, cfg: dict) -> dict | None:
    """Classify one country's curve as normal, flat, inverted or humped.

    inverted: 10-year yield below the 3-month yield (the classic recession signal).
    partly inverted: 10y above 3m but below 2y.
    humped: the highest yield between 6 months and 5 years sits at least
            `hump_pp` above BOTH the short end (max of 1m/3m) and the 10-year.
    flat: |10y - 3m| below `flat_pp` and no hump.
    """
    pts = [(TENOR_YEARS[t["label"]], t["label"], t[side]["value"], t[side]["date"])
           for t in tasa if t.get(side) and t["label"] in TENOR_YEARS]
    by = {lbl: v for _, lbl, v, _ in pts}
    if "10 años" not in by or not ("3 meses" in by or "1 mes" in by):
        return None
    short_lbl = "3 meses" if "3 meses" in by else "1 mes"
    long_ = by["10 años"]
    short = max(by.get(k) for k in ("1 mes", "3 meses") if k in by)
    s10_3m = long_ - by[short_lbl]
    s10_2y = long_ - by["2 años"] if "2 años" in by else None
    mid = [(lbl, v) for yrs, lbl, v, _ in pts if 0.5 <= yrs <= 5]
    peak_lbl, peak = max(mid, key=lambda x: x[1]) if mid else (None, None)
    hump = round(peak - max(short, long_), 2) if mid else None

    inverted = s10_3m < -cfg["invert_tol_pp"]
    partly = (not inverted) and s10_2y is not None and s10_2y < -cfg["invert_tol_pp"]
    humped = hump is not None and hump >= cfg["hump_pp"]
    flat = abs(s10_3m) < cfg["flat_pp"] and not humped
    shape = ("inverted_humped" if inverted and humped else "inverted" if inverted else
             "humped" if humped else "partly_inverted" if partly else "flat" if flat else "normal")
    alarms = [a for a, on in (("inverted", inverted), ("humped", humped)) if on]
    return {
        "shape": shape,
        "alarms": alarms,
        "spread_10y_3m": round(s10_3m, 2),
        "spread_10y_2y": None if s10_2y is None else round(s10_2y, 2),
        "short_label": short_lbl,
        "peak_label": peak_lbl,
        "hump_pp": hump,
        "points": [{"label": lbl, "years": round(yrs, 4), "value": v, "date": d} for yrs, lbl, v, d in pts],
    }


def curve_block(tasa: list[dict]) -> dict:
    cfg = {"invert_tol_pp": 0.0, "hump_pp": 0.10, "flat_pp": 0.25, **CONFIG.get("curve", {})}
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}
    prev = {}
    try:
        prev = json.loads((OUT / "rates.json").read_text()).get("curve", {})
    except (OSError, ValueError):
        pass
    out = {"thresholds": cfg}
    for country, side in (("MX", "mx"), ("US", "us")):
        c = curve_shape(tasa, side, cfg)
        if c:
            before = set((prev.get(country) or {}).get("alarms", []))
            c["new_alarms"] = [a for a in c["alarms"] if a not in before]
            c["since"] = ((prev.get(country) or {}).get("since") if c["shape"] == (prev.get(country) or {}).get("shape")
                          else None) or TODAY.isoformat()
        out[country] = c
    return out


def main() -> int:
    fred, fred_at = cached("us", fetch_us)
    bmx, bmx_at = cached("banxico", fetch_banxico)
    fomc, fomc_at = cached("fomc_calendar", fetch_fomc)
    bxcal, bxcal_at = cached("banxico_calendar", fetch_banxico_calendar)
    fix_long, _ = cached("fix_long", fetch_fix_long)
    fred, bmx = fred or {}, bmx or {}

    # Flag Banxico series whose title doesn't look like what we expect.
    for key, spec in CONFIG["banxico_series"].items():
        s = bmx.get(key)
        if s and spec["expect"].lower() not in s.get("title", "").lower():
            warn(f"La serie de Banxico {spec['id']} ({key}) se llama '{s['title']}'; revisa el ID en config.json")

    # --- calendars ---------------------------------------------------------
    fed_dates = sorted({m["date"] for m in (fomc or [])} |
                       {d for v in CONFIG["fed_calendar_manual"].values() for d in v})
    bx_years = dict(CONFIG["banxico_calendar_manual"])
    bx_years.update(bxcal or {})
    bx_dates = sorted({d for v in bx_years.values() for d in v})
    if str(TODAY.year + 1) not in bx_years and TODAY.month >= 12:
        warn(f"El calendario {TODAY.year + 1} de Banxico aún no se publica o no se pudo leer")

    # --- policy rates ------------------------------------------------------
    fed_up, fed_lo = latest(fred.get("fed_upper")), latest(fred.get("fed_lower"))
    effr = latest(fred.get("effr"))
    bx_target = latest(bmx.get("target"))

    fed_pts = fred.get("fed_upper", {}).get("points", [])
    bx_pts = bmx.get("target", {}).get("points", [])

    prob = CONFIG["probability"]

    def bills(src, policy_pts, change_dates, spec, override):
        out = []
        for h, key in spec:
            b = src.get(key)
            basis, iqr = empirical_basis(b, policy_pts, change_dates, h)
            if override is not None:
                basis = override
            out.append((h, latest(b), basis, iqr))
        return out

    fed_chg_dates = [c["date"] for c in changes(fed_pts)]
    bx_chg_dates = [c["date"] for c in changes(bx_pts)]
    effr_pts = fred.get("effr", {}).get("points", [])
    fed_odds = None
    if effr:
        fed_odds = implied_odds(effr["value"],
                                bills(fred, effr_pts, fed_chg_dates,
                                      [(30, "tbill_1m"), (91, "tbill_3m"), (182, "tbill_6m")],
                                      prob["fed_basis_pp"]),
                                next_after(fed_dates))
    bx_odds = None
    if bx_target:
        bx_odds = implied_odds(bx_target["value"],
                               bills(bmx, bx_pts, bx_chg_dates,
                                     [(28, "cetes_28"), (91, "cetes_91"), (182, "cetes_182")],
                                     prob["banxico_basis_pp"]),
                               next_after(bx_dates))
    for name, o in (("Fed", fed_odds), ("Banxico", bx_odds)):
        if o and (TODAY - dt.date.fromisoformat(o["instrument_date"])).days > 10:
            warn(f"Las probabilidades de {name} usan un rendimiento del {o['instrument_date']}, con más de 10 días")

    # --- investments table ---------------------------------------------------
    rows = [
        pair("Policy rate", "fed_upper", "target", fred, bmx, "Fed funds (upper bound)", "Banxico target"),
        pair("Overnight", "effr", "tiie_fondeo", fred, bmx, "Effective fed funds", "TIIE de fondeo"),
        pair("Overnight (secured)", "sofr", "tiie_fondeo", fred, bmx, "SOFR", "TIIE de fondeo"),
        pair("~1 month", "tbill_1m", "cetes_28", fred, bmx, "T-bill 1M", "CETES 28d"),
        pair("~1 month (interbank)", "tbill_1m", "tiie_28", fred, bmx, "T-bill 1M", "TIIE 28d"),
        pair("3 months", "tbill_3m", "cetes_91", fred, bmx, "T-bill 3M", "CETES 91d"),
        pair("6 months", "tbill_6m", "cetes_182", fred, bmx, "T-bill 6M", "CETES 182d"),
        pair("1 year", "tbill_1y", "cetes_364", fred, bmx, "Treasury 1Y", "CETES 364d"),
        pair("2 years", "ust_2y", "cetes_728", fred, bmx, "Treasury 2Y", "CETES 728d"),
        pair("10 years", "ust_10y", "bono_10y", fred, bmx, "Treasury 10Y", "Bono M 10Y"),
    ]

    # --- tasa actual ----------------------------------------------------------
    # Mexico vs US yield for each term, as published (no averaging).
    tasa = []
    for label, mx_key, mx_name, us_key, us_name in (
            ("1 mes", "cetes_28", "CETES 28 días", "tbill_1m", "T-bill 1 mes"),
            ("3 meses", "cetes_91", "CETES 91 días", "tbill_3m", "T-bill 3 meses"),
            ("6 meses", "cetes_182", "CETES 182 días", "tbill_6m", "T-bill 6 meses"),
            ("1 año", "cetes_364", "CETES 364 días", "tbill_1y", "Treasury 1 año"),
            ("2 años", "cetes_728", "CETES 728 días", "ust_2y", "Treasury 2 años"),
            ("5 años", "bono_5y", "Bono M 5 años", "ust_5y", "Treasury 5 años"),
            ("10 años", "bono_10y", "Bono M 10 años", "ust_10y", "Treasury 10 años")):
        tasa.append({"label": label, "mx_name": mx_name, "mx": latest(bmx.get(mx_key)),
                     "us_name": us_name, "us": latest(fred.get(us_key))})
    bx_chg = changes(bx_pts)

    elections = sorted(CONFIG.get("elections", []), key=lambda e: e["date"])
    for e in elections:
        e["days_until"] = (dt.date.fromisoformat(e["date"]) - TODAY).days
    fx = fx_outlook(bmx.get("usdmxn_fix"), bmx, fred, elections)
    efx = election_fx(fix_long, fx, bmx, fred, elections, CONFIG.get("elections_history", {}))

    out = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
        "today": TODAY.isoformat(),
        "sources_fetched": {"us": fred_at, "banxico": bmx_at, "fomc_calendar": fomc_at,
                            "banxico_calendar": bxcal_at},
        "fed": {
            "upper": fed_up, "lower": fed_lo, "effr": effr,
            "meetings": [m for m in (fomc or [])],
            "next_meeting": next_after(fed_dates),
            "decisions": decisions(fed_dates, fed_pts)[-12:],
            "changes": changes(fed_pts)[-12:],
            "odds": fed_odds,
        },
        "banxico": {
            "target": bx_target,
            "meetings": [{"date": d} for d in bx_dates],
            "next_meeting": next_after(bx_dates),
            "decisions": decisions(bx_dates, bx_pts)[-12:],
            "changes": bx_chg[-12:],
            "odds": bx_odds,
            "usdmxn": latest(bmx.get("usdmxn_fix")),
            "series_titles": {k: v.get("title") for k, v in bmx.items()},
        },
        "investments": rows,
        "tasa_actual": tasa,
        "curve": curve_block(tasa),
        "fx": fx,
        "election_fx": efx,
        "elections": elections,
        "history": {
            "fed_upper": step_series(fed_pts),
            "fed_lower": step_series(fred.get("fed_lower", {}).get("points", [])),
            "banxico_target": step_series(bx_pts),
        },
        "warnings": WARNINGS,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "rates.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    log(f"Wrote {OUT / 'rates.json'} with {len(WARNINGS)} warning(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
