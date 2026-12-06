"""Pre-market checklist for NQ / MNQ. Stdlib only; imported by screener.py and web.py.

Runs the routine in order:
  1. Calendar    -> trade the open at all? (9:30-11:00 data, FOMC, Fed speakers, mega-cap earnings)
  2. Overnight   -> Globex high/low, gap vs prior RTH close, gap size in daily ATR
  3. Levels      -> prior day H/L/C (RTH), overnight H/L, prior week H/L
  4. Context     -> daily trend, ATR, leaders vs NQ, 10Y, dollar, VIX
  5. Plan        -> suggested bias + verdict (CLEAR / CAUTION / STAND ASIDE)
  6. Skip rules  -> any STOP item = no trade at the open

Thresholds live in RULES so they're easy to tune.
"""
import json, math, statistics, time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")
OPEN, CLOSE, WINDOW_END = 9 * 60 + 30, 16 * 60, 11 * 60  # minutes after midnight ET; ORB window is 9:30-11:00

RULES = {
    "gap_atr_warn": 1.0,       # gap > 1 daily ATR changes how the open behaves
    "gap_atr_lean": 0.25,      # gap > 0.25 ATR counts toward bias
    "near_level_atr": 0.25,    # price within 0.25 ATR of a key level
    "vix_warn": 20.0,          # wider ranges -> smaller size
    "vix_high": 30.0,
    "tnx_bp_warn": 5.0,        # 10Y yield move in basis points
    "dxy_pct_warn": 0.5,
    "leader_diverge_pct": 0.3, # leaders and NQ moving opposite ways by more than this
    "event_settle_min": 5,     # wait this long after an in-window release
}
# Nasdaq-100 heavyweights whose earnings move NQ
MEGA = ["NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "GOOG", "AVGO", "TSLA", "NFLX", "COST", "AMD", "PLTR", "ASML", "TSM", "MU"]
LEADERS = ["NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "AVGO", "TSLA"]
FED_RX = ("fomc", "federal funds", "fed chair", "powell", "fed ", "monetary policy", "warsh")

_cache = {}


def _get_json(get, url, ttl):
    """Small in-process cache so web.py can call this every refresh without hammering Yahoo."""
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < (ttl if not isinstance(hit[1], Exception) else 600):
        if isinstance(hit[1], Exception):  # failed recently: don't stall the refresh loop retrying every cycle
            raise hit[1]
        return hit[1]
    try:
        data = json.loads(get(url))
    except Exception as e:
        _cache[url] = (time.time(), e)
        raise
    _cache[url] = (time.time(), data)
    return data


GEX_FILE = Path(__file__).with_name("gex_cache.json")
KEY_FILE = Path(__file__).with_name("flashalpha.key")
GEX_URL = "https://lab.flashalpha.com/v1/stock/NQ=F/summary"


def nq_gex(now):
    """FlashAlpha NQ options positioning. The free plan only serves the prior-session snapshot (captured ~17:07 ET)
    with 5 calls/day, so fetch once per new snapshot and keep it on disk across restarts."""
    import urllib.request
    cut = now.replace(hour=17, minute=30, second=0, microsecond=0)
    if now < cut:
        cut -= timedelta(days=1)
    try:
        c = json.loads(GEX_FILE.read_text())
    except Exception:
        c = {}
    fetched = datetime.fromisoformat(c["fetched"]) if c.get("fetched") else None
    # an old snapshot means FlashAlpha hadn't published yet: retry hourly for 3h (stays under 5 calls/day)
    retry = c.get("error") or (gex_old(c.get("data"), cut) and now - cut < timedelta(hours=3))
    if fetched and fetched >= cut and (not retry or now - fetched < timedelta(hours=1)):
        return c.get("data"), c.get("error")
    try:
        req = urllib.request.Request(GEX_URL, headers={"X-Api-Key": KEY_FILE.read_text().strip()})
        with urllib.request.urlopen(req, timeout=20) as r:
            c = {"fetched": now.isoformat(), "data": json.loads(r.read())}
    except Exception as e:  # keep the last good snapshot, retry in an hour
        c = {"fetched": now.isoformat(), "data": c.get("data"), "error": f"flashalpha: {e}"}
    GEX_FILE.write_text(json.dumps(c))
    return c.get("data"), c.get("error")


def gex_old(js, cut):
    """True if the snapshot predates the last session that closed before `cut`."""
    want = cut.date() if cut.weekday() < 5 else prev_weekday(cut.date())
    try:
        got = datetime.fromisoformat(js["as_of"].replace("Z", "+00:00")).astimezone(ET_TZ).date()
    except Exception:
        return True
    return got < want


def parse_gex(js):
    x = (js or {}).get("exposure") or {}
    if x.get("net_gex") is None:
        return None
    return {"as_of": js.get("as_of", "")[:10], "net_gex": x["net_gex"], "flip": x.get("gamma_flip"),
            "flip_ok": x.get("gamma_flip_status") == "available", "call_wall": x.get("call_wall"),
            "put_wall": x.get("put_wall"), "pc_oi": (js.get("options_flow") or {}).get("pc_ratio_oi"),
            "iv": (js.get("volatility") or {}).get("atm_iv"), "px": (js.get("price") or {}).get("last")}


COT_URL = ("https://publicreporting.cftc.gov/resource/gpe5-46if.json?cftc_contract_market_code=20974%2B"
           "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=52")  # TFF futures-only, NASDAQ-100 Consolidated (NQ+MNQ)


def parse_cot(rows):
    """CFTC Traders in Financial Futures rows (newest first) -> net positioning + where it sits in its 52-week range."""
    if not rows:
        return None
    net = lambda r, g: int(r[f"{g}_positions_long"]) - int(r[f"{g}_positions_short"])
    out = {"as_of": rows[0]["report_date_as_yyyy_mm_dd"][:10]}
    for g, k in (("lev_money", "lev"), ("asset_mgr", "am")):
        hist = [net(r, g) for r in rows]
        r0 = rows[0]
        lo, hi = min(hist), max(hist)
        out[k] = hist[0]
        out[k + "_chg"] = int(r0[f"change_in_{g}_long"]) - int(r0[f"change_in_{g}_short"])
        out[k + "_rank"] = round(100 * (hist[0] - lo) / (hi - lo)) if hi > lo else 50
    return out


def yahoo_bars(get, sym, interval, rng, ttl=60, prepost=False):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={rng}" + ("&includePrePost=true" if prepost else "")
    return parse_chart(_get_json(get, url, ttl))


def parse_chart(js):
    """Yahoo v8 chart JSON -> (meta, [(datetime ET, o, h, l, c), ...]) skipping null bars."""
    r = js["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(r.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        bars.append((datetime.fromtimestamp(ts, ET_TZ), o, h, l, c))
    return r["meta"], bars


def mins(t):
    return t.hour * 60 + t.minute


# ---------- 2/3. overnight + levels -------------------------------------------------------------------------------

def intraday_levels(bars, now):
    """5m NQ bars -> prior RTH session H/L/C, overnight H/L since 18:00 ET, last price, today's 15m opening range."""
    rth = defaultdict(list)
    for b in bars:
        if b[0].weekday() < 5 and OPEN <= mins(b[0]) < CLOSE:
            rth[b[0].date()].append(b)
    # reference = last completed RTH session (today counts once it's past 16:00)
    done = [d for d in sorted(rth) if d < now.date() or (d == now.date() and mins(now) >= CLOSE)]
    if not done:
        raise ValueError("no completed RTH session in the 5m data")
    ref = done[-1]
    s = rth[ref]
    out = {"ref_date": ref.isoformat(), "pdh": max(b[2] for b in s), "pdl": min(b[3] for b in s), "pdc": s[-1][4],
           "last": bars[-1][4], "last_ts": bars[-1][0].isoformat()}
    start = datetime.combine(ref, datetime.min.time(), ET_TZ).replace(hour=18)
    on = [b for b in bars if b[0] >= start and not (b[0].date() > ref and mins(b[0]) >= OPEN and b[0].weekday() < 5)]
    if on:
        out["onh"], out["onl"] = max(b[2] for b in on), min(b[3] for b in on)
    today = rth.get(now.date()) if now.date() > ref else None
    if today:
        orb = [b for b in today if mins(b[0]) < OPEN + 15]
        out["orh"], out["orl"] = max(b[2] for b in orb), min(b[3] for b in orb)
    return out


def daily_context(dbars):
    """Daily bars -> ATR(14), SMA20/50 trend, prior week high/low. Drops the last (possibly partial) bar."""
    d = dbars[:-1] if len(dbars) > 20 else dbars
    trs = [max(h - l, abs(h - d[i - 1][4]), abs(l - d[i - 1][4])) for i, (_, o, h, l, c) in enumerate(d) if i]
    atr = sum(trs[-14:]) / min(14, len(trs))
    closes = [b[4] for b in d]
    sma = lambda n: sum(closes[-n:]) / n if len(closes) >= n else None
    s20, s50, last = sma(20), sma(50), closes[-1]
    rets = [math.log(b / a) for a, b in zip(closes[-21:], closes[-20:])]
    hv20 = statistics.stdev(rets) * 252 ** 0.5 if len(rets) > 1 else None  # annualized close-to-close
    trend = "range"
    if s20 and s50:
        trend = "up" if last > s20 > s50 else "down" if last < s20 < s50 else "range"
    weeks = defaultdict(list)
    for b in dbars:
        weeks[b[0].isocalendar()[:2]].append(b)
    wk = sorted(weeks)
    pw = weeks[wk[-2]] if len(wk) > 1 else []
    return {"atr": atr, "hv20": hv20, "sma20": s20, "sma50": s50, "trend": trend, "dclose": last,
            "pwh": max((b[2] for b in pw), default=None), "pwl": min((b[3] for b in pw), default=None)}


def leaders(get):
    rows = []
    for sym in LEADERS:
        try:
            meta, bars = yahoo_bars(get, sym, "5m", "1d", ttl=60, prepost=True)
            prev = meta.get("previousClose") or meta.get("chartPreviousClose")
            px = bars[-1][4] if bars else meta["regularMarketPrice"]
            rows.append({"sym": sym, "px": px, "pct": (px / prev - 1) * 100})
        except Exception as e:
            rows.append({"sym": sym, "px": None, "err": str(e)})
    return rows


# ---------- 1. earnings ----------------------------------------------------------------------------------------------

def earnings(get, day):
    """Nasdaq earnings calendar for `day`, filtered to MEGA. -> [{sym, when: 'BMO'|'AMC'|'?'}]"""
    url = f"https://api.nasdaq.com/api/calendar/earnings?date={day.isoformat()}"
    js = _get_json(get, url, 3600)
    rows = ((js.get("data") or {}).get("rows")) or []
    when = {"time-pre-market": "BMO", "time-after-hours": "AMC"}
    return [{"sym": r["symbol"], "when": when.get(r.get("time"), "?"), "day": day.isoformat()}
            for r in rows if r.get("symbol") in MEGA]


def prev_weekday(d):
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def session_day(now):
    """The RTH session this prep is for: today before 16:00 on a weekday, else the next weekday."""
    d = now.date()
    if now.weekday() >= 5 or mins(now) >= CLOSE:
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    return d


# ---------- 5/6. assessment ------------------------------------------------------------------------------------------

def assess(now, lv, dc, quotes, cal, earn, lead, hot_overnight, tilt, crowd=None, gex=None, cot=None):
    """Pure function (no I/O) so it's testable. Returns {'day','verdict','bias','bias_why','items','levels'}.
    item = {'lvl': 'stop'|'warn'|'ok'|'info', 'step': 1-6, 'title', 'detail'}"""
    items, R = [], RULES
    day = session_day(now)
    add = lambda lvl, step, title, detail="": items.append({"lvl": lvl, "step": step, "title": title, "detail": detail})

    # 1. calendar
    todays = [(ts, e) for ts, e in cal if ts.date() == day]
    in_window = [(ts, e) for ts, e in todays if OPEN <= mins(ts) <= WINDOW_END]
    for ts, e in in_window:
        wait = (ts + timedelta(minutes=R["event_settle_min"])).strftime("%H:%M")
        if e["impact"] == "High":
            add("stop", 1, f"{ts:%H:%M} {e['title']} lands inside your 9:30-11:00 window",
                f"Skip the opening breakout. If you trade at all, wait until {wait} ET and treat the range as reset.")
        else:
            add("warn", 1, f"{ts:%H:%M} {e['title']} (medium) inside your window", f"Be flat into it; no new entries until {wait} ET.")
    pre = [(ts, e) for ts, e in todays if mins(ts) < OPEN and e["impact"] == "High"]
    for ts, e in pre:
        add("warn", 1, f"{ts:%H:%M} {e['title']} before the open", "Expect a wide, news-driven pre-open. Mark the post-release high/low as levels.")
    fed = [(ts, e) for ts, e in todays if any(k in e["title"].lower() for k in FED_RX)]
    for ts, e in fed:
        if not any(ts == t for t, _ in in_window):
            add("warn", 1, f"Fed: {ts:%H:%M} {e['title']}", "Be flat before it; ranges can reverse on the headline.")
    reported = [x for x in earn if (x["day"] == prev_weekday(day).isoformat() and x["when"] == "AMC")
                or (x["day"] == day.isoformat() and x["when"] in ("BMO", "?"))]
    later = [x for x in earn if x["day"] == day.isoformat() and x["when"] == "AMC"]
    if reported:
        add("warn", 1, "Mega-cap earnings hit this open: " + ", ".join(sorted({x["sym"] for x in reported})),
            "Expect a gap and leader-driven first hour. Check how they're trading before you trust the range.")
    if later:
        add("info", 1, "Reporting after today's close: " + ", ".join(sorted({x["sym"] for x in later})), "Matters for tomorrow's open, not today's.")
    if not todays and not reported:
        add("ok", 1, "No medium/high USD events or mega-cap earnings for this session")

    # 2. overnight
    atr = dc["atr"] if dc else None
    gap = gap_atr = None
    if lv and atr:
        gap = lv["last"] - lv["pdc"]
        gap_atr = gap / atr
        on_rng = (lv["onh"] - lv["onl"]) if "onh" in lv else None
        detail = f"Gap {gap:+.0f} pts ({gap_atr:+.2f} ATR) vs {lv['ref_date']} close {lv['pdc']:,.2f}" + (
            f"; overnight range {on_rng:.0f} pts ({on_rng / atr:.2f} ATR)" if on_rng else "")
        if abs(gap_atr) > R["gap_atr_warn"] and hot_overnight:
            add("stop", 2, "Large gap on news", detail + f". {len(hot_overnight)} high-impact overnight headline(s). Skip the open.")
        elif abs(gap_atr) > R["gap_atr_warn"]:
            add("warn", 2, "Gap over 1 ATR", detail + ". Opens like this often fade or trend hard; wait for the range, consider 30m.")
        else:
            add("ok", 2, "Normal-size gap", detail)
    elif lv is None:
        add("warn", 2, "Overnight data unavailable", "Mark the Globex high/low and prior close by hand.")

    # 3. levels: which are close to price
    levels = []
    if lv:
        for key, name in (("pdh", "Prior day high"), ("pdl", "Prior day low"), ("pdc", "Prior day close"),
                          ("onh", "Overnight high"), ("onl", "Overnight low"), ("orh", "Opening range high"), ("orl", "Opening range low")):
            if key in lv:
                levels.append({"key": key, "name": name, "px": lv[key]})
    if dc and dc.get("pwh"):
        levels += [{"key": "pwh", "name": "Prior week high", "px": dc["pwh"]}, {"key": "pwl", "name": "Prior week low", "px": dc["pwl"]}]
    if gex:
        for key, name in (("flip", "Gamma flip" + ("" if gex["flip_ok"] else " (unverified)")),
                          ("call_wall", "Call wall"), ("put_wall", "Put wall")):
            if gex.get(key):
                levels.append({"key": key, "name": name, "px": gex[key]})
    mid = (lv or {}).get("pdc") or (dc or {}).get("dclose")
    if dc and dc.get("hv20") and mid:  # 1-day 1-sigma move: contract prior close x HV20 / sqrt(252)
        em = mid * dc["hv20"] / 252 ** 0.5
        levels += [{"key": "iv_hi", "name": f"IV wall high (HV20 {dc['hv20']:.0%}, ±{em:,.0f})", "px": round(mid + em, 2)},
                   {"key": "iv_lo", "name": f"IV wall low (HV20 {dc['hv20']:.0%}, ±{em:,.0f})", "px": round(mid - em, 2)}]
    if lv:
        for L in levels:
            L["dist"] = L["px"] - lv["last"]
        if atr:
            near = [L for L in levels if abs(L["dist"]) <= R["near_level_atr"] * atr and L["key"] not in ("orh", "orl")]
            if near:
                add("info", 3, "Price is sitting near " + ", ".join(L["name"].lower() for L in near),
                    "Expect a reaction here; a sweep-and-reclaim of it is a valid setup.")
        levels.sort(key=lambda L: -L["px"])

    # 4. context
    q = {x["label"]: x for x in quotes if x.get("px") is not None}
    if dc:
        add("info", 4, f"Daily trend: {dc['trend'].upper()}",
            f"ATR(14) {dc['atr']:.0f} pts (~${dc['atr'] * 2:,.0f} per MNQ). " + (
                "Trade breakouts with the trend; be pickier against it." if dc["trend"] != "range"
                else "No clear trend: breakouts fail more often, so favor failed-break fades and take profits sooner."))
    vix = q.get("VIX", {}).get("px")
    if vix is not None:
        if vix >= R["vix_high"]:
            add("warn", 4, f"VIX {vix:.1f}: very high", "Ranges will be wide. Halve size or stand aside.")
        elif vix >= R["vix_warn"]:
            add("warn", 4, f"VIX {vix:.1f}: above 20", "Wider ranges. Cut size so your $ risk stays the same.")
        else:
            add("ok", 4, f"VIX {vix:.1f}: normal")
    tnx = q.get("US10Y")
    if tnx:
        scale = 10 if tnx["px"] > 20 else 1  # older Yahoo quoted ^TNX x10
        bp = tnx["chg"] / scale * 100
        if abs(bp) >= R["tnx_bp_warn"]:
            add("warn", 4, f"10Y yield {bp:+.0f} bp", "Rising yields are a headwind for Nasdaq." if bp > 0 else "Falling yields are a tailwind for Nasdaq.")
    dxy = q.get("DXY")
    if dxy and abs(dxy["pct"]) >= R["dxy_pct_warn"]:
        add("warn", 4, f"Dollar {dxy['pct']:+.2f}%", "A sharp dollar move usually pressures equities when it's up.")
    good = [x for x in lead if x.get("px") is not None]
    nq = q.get("NQ/MNQ")
    if good:
        avg = sum(x["pct"] for x in good) / len(good)
        movers = sorted(good, key=lambda x: -abs(x["pct"]))[:3]
        txt = ", ".join(f"{x['sym']} {x['pct']:+.1f}%" for x in movers)
        dv = R["leader_diverge_pct"]
        if nq and ((avg > dv and nq["pct"] < -dv) or (avg < -dv and nq["pct"] > dv)):
            add("warn", 4, f"Leaders diverging from NQ (leaders {avg:+.2f}%, NQ {nq['pct']:+.2f}%)", txt + ". Mixed signals: be cautious.")
        else:
            add("info", 4, f"Leaders avg {avg:+.2f}%", txt)

    if crowd and crowd.get("bull_pct") is not None and crowd.get("leaning", 0) >= 10:
        pct = crowd["bull_pct"]
        add("warn" if crowd.get("note") else "info", 4, f"Crowd {pct}% bullish ({crowd['leaning']} posts, {crowd['hours']}h)",
            crowd.get("note") or "Retail sentiment from StockTwits/Reddit. Context only, not a signal.")

    if cot:
        ext = [n for n, k in (("leveraged funds", "lev"), ("asset managers", "am")) if not 10 < cot[k + "_rank"] < 90]
        add("info", 4, f"COT: lev funds net {cot['lev']:+,} ({cot['lev_chg']:+,} wk), asset mgrs net {cot['am']:+,} ({cot['am_chg']:+,} wk)",
            f"52-wk range position: lev funds {cot['lev_rank']}%, asset mgrs {cot['am_rank']}%. "
            + (f"Extreme for {' and '.join(ext)}; crowded positioning can fuel squeezes. " if ext else "")
            + f"CFTC NQ+MNQ as of Tue {cot['as_of']} (released Fri). Weekly, slow context only, untested.")

    if gex:
        short = gex["net_gex"] < 0
        pc = f"P/C OI {gex['pc_oi']:.2f}. " if gex.get("pc_oi") is not None else ""
        add("info", 4, f"NQ options: net GEX {gex['net_gex'] / 1e6:+,.0f}M, dealers {'short' if short else 'long'} gamma",
            ("Hedging tends to extend moves; breakouts run further." if short else "Hedging tends to dampen moves; favor fades toward the walls.")
            + f" {pc}Snapshot from {gex['as_of']} close (free plan, not live). Context only, untested.")

    # 5. bias
    score, why = 0, []
    if dc:
        t = {"up": 1, "down": -1}.get(dc["trend"], 0)
        score += t
        why.append(f"daily trend {dc['trend']}")
    if gap_atr is not None and abs(gap_atr) >= R["gap_atr_lean"]:
        score += 1 if gap_atr > 0 else -1
        why.append(f"gap {'up' if gap_atr > 0 else 'down'} {abs(gap_atr):.2f} ATR")
    if tilt:
        score += tilt
        why.append(f"news tilt {'bullish' if tilt > 0 else 'bearish'}")
    bias = "long" if score >= 2 else "short" if score <= -2 else "neutral"

    order = {"stop": 0, "warn": 1, "info": 2, "ok": 3}
    items.sort(key=lambda i: (i["step"], order[i["lvl"]]))
    lvls = {i["lvl"] for i in items}
    verdict = "STAND ASIDE AT THE OPEN" if "stop" in lvls else "TRADE WITH CAUTION" if "warn" in lvls else "CLEAR TO TRADE YOUR PLAN"
    return {"day": day.isoformat(), "verdict": verdict, "bias": bias, "bias_why": ", ".join(why) or "no edge either way",
            "items": items, "levels": levels, "atr": atr, "last": lv["last"] if lv else None,
            "trend": dc["trend"] if dc else None, "leaders": lead, "earnings": earn}


def build(get, quotes, cal_events, news_items, now=None, crowd=None):
    """Fetch everything and assess. Each source fails independently."""
    now = now or datetime.now(ET_TZ)
    errors, lv, dc, earn, lead = [], None, None, [], []
    try:
        _, bars = yahoo_bars(get, "NQ=F", "5m", "5d", ttl=60)
        lv = intraday_levels(bars, now)
    except Exception as e:
        errors.append(f"NQ 5m: {e}")
    try:
        _, dbars = yahoo_bars(get, "NQ=F", "1d", "6mo", ttl=900)
        dc = daily_context(dbars)
    except Exception as e:
        errors.append(f"NQ daily: {e}")
    day = session_day(now)
    for d in {prev_weekday(day), day}:
        try:
            earn += earnings(get, d)
        except Exception as e:
            errors.append(f"earnings {d}: {e}")
    try:
        lead = leaders(get)
    except Exception as e:
        errors.append(f"leaders: {e}")
    since = datetime.combine(prev_weekday(day), datetime.min.time(), ET_TZ).replace(hour=18)
    hot = [i for i in news_items if i["score"] >= 6 and i["ts"] >= since]
    recent = [i for i in news_items if i["score"] >= 4 and i["ts"] >= since]
    up, dn = sum(i["bias"] > 0 for i in recent), sum(i["bias"] < 0 for i in recent)
    tilt = (up > dn + 1) - (dn > up + 1)  # need a clear lean, not 3 vs 2
    gex = None
    if KEY_FILE.exists():
        js, err = nq_gex(now)
        gex = parse_gex(js)
        if err:
            errors.append(err)
    cot = None
    try:
        cot = parse_cot(_get_json(get, COT_URL, 6 * 3600))
    except Exception as e:
        errors.append(f"CFTC COT: {e}")
    out = assess(now, lv, dc, quotes, cal_events, earn, lead, hot, tilt, crowd, gex, cot)
    out["errors"] = errors
    out["generated"] = now.isoformat()
    return out


def render_text(pm):
    icon = {"stop": "⛔", "warn": "⚠️ ", "info": "• ", "ok": "✅"}
    steps = {1: "Calendar", 2: "Overnight", 3: "Levels", 4: "Context"}
    out = [f"\n=== Pre-market checklist for {pm['day']}: {pm['verdict']} ===",
           f"Suggested bias: {pm['bias'].upper()} ({pm['bias_why']})"]
    cur = None
    for i in pm["items"]:
        if i["step"] != cur:
            cur = i["step"]
            out.append(f"\n-- {steps.get(cur, '')} --")
        out.append(f"{icon[i['lvl']]} {i['title']}" + (f"\n     {i['detail']}" if i["detail"] else ""))
    if pm["levels"]:
        out.append("\n-- Levels (pts from last) --")
        for L in pm["levels"]:
            out.append(f"  {L['name']:<20} {L['px']:>10,.2f}  {L.get('dist', 0):+8.0f}")
    out.append("\n-- Your plan (write it before 9:30) --\n  Bias:      Range: 5 / 15 / 30m      Entry: close beyond / retest / failed-break fade\n"
               "  Risk $/trade:      Max trades: 2      Day stop: -2R      Cushion to loss floor: $\n"
               "  Skip if: in-window release, gap >1 ATR on news, or cushion < 2x risk.")
    for e in pm.get("errors", []):
        out.append(f"  ! {e}")
    return "\n".join(out)


def selftest():
    cut = datetime(2026, 11, 30, 17, 30, tzinfo=ET_TZ)  # Monday
    assert gex_old({"as_of": "2026-11-27T18:15:00Z"}, cut) and not gex_old({"as_of": "2026-11-30T22:07:00Z"}, cut)
    assert not gex_old({"as_of": "2026-11-27T18:15:00Z"}, cut + timedelta(days=-2))  # Saturday cut wants Friday
    now = datetime(2026, 10, 20, 8, 0, tzinfo=ET_TZ)  # Tuesday pre-market
    t0 = datetime(2026, 10, 19, 9, 30, tzinfo=ET_TZ)
    bars = [(t0 + timedelta(minutes=5 * k), 100 + k, 101 + k, 99 + k, 100.5 + k) for k in range(78)]  # Mon RTH
    on0 = datetime(2026, 10, 19, 18, 0, tzinfo=ET_TZ)
    bars += [(on0 + timedelta(minutes=5 * k), 190, 200, 170, 195) for k in range(100)]  # overnight to 02:15
    lv = intraday_levels(bars, now)
    assert lv["ref_date"] == "2026-10-19" and lv["pdh"] == 101 + 77 and lv["pdl"] == 99 and lv["pdc"] == 100.5 + 77
    assert (lv["onh"], lv["onl"], lv["last"]) == (200, 170, 195) and "orh" not in lv
    assert intraday_levels(bars, datetime(2026, 10, 19, 20, 28, tzinfo=ET_TZ))["ref_date"] == "2026-10-19"
    d0 = datetime(2026, 7, 1, tzinfo=ET_TZ)
    dbars = [(d0 + timedelta(days=k), 100 + k, 110 + k, 90 + k, 105 + k) for k in range(80)]
    dc = daily_context(dbars)
    assert dc["trend"] == "up" and 19 < dc["atr"] < 21 and dc["pwh"] is not None
    flat = daily_context([(d0 + timedelta(days=k), 100, 100, 100, 100 * 1.01 ** k) for k in range(30)])
    assert flat["hv20"] < 1e-9  # constant 1%/day return -> zero volatility
    ev = lambda h, m, title, imp="High": (datetime(2026, 10, 20, h, m, tzinfo=ET_TZ), {"title": title, "impact": imp})
    quotes = [{"label": "VIX", "px": 17.0, "chg": 0, "pct": 0}, {"label": "NQ/MNQ", "px": 195, "chg": 1, "pct": 0.2}]
    base = dict(now=now, lv=lv, dc=dc, quotes=quotes, earn=[], lead=[], hot_overnight=[], tilt=0)
    a = assess(cal=[ev(10, 0, "ISM Services PMI")], **base)
    assert a["verdict"].startswith("STAND ASIDE") and a["items"][0]["lvl"] == "stop"
    a = assess(cal=[ev(10, 0, "Pending Home Sales", "Medium")], **base)
    assert a["verdict"] == "TRADE WITH CAUTION"
    a = assess(cal=[ev(14, 0, "FOMC Statement")], **base)
    assert any(i["title"].startswith("Fed:") for i in a["items"])
    a = assess(cal=[], **{**base, "earn": [{"sym": "NFLX", "when": "AMC", "day": "2026-10-19"}]})
    assert any("NFLX" in i["title"] and i["lvl"] == "warn" for i in a["items"])
    a = assess(cal=[], **{**base, "earn": [{"sym": "TSLA", "when": "AMC", "day": "2026-10-20"}]})
    assert any("TSLA" in i["title"] and i["lvl"] == "info" for i in a["items"])
    big = {**lv, "last": lv["pdc"] + 30}  # 30 pts on ~20 ATR = 1.5 ATR gap
    assert assess(cal=[], **{**base, "lv": big})["verdict"] == "TRADE WITH CAUTION"
    assert assess(cal=[], **{**base, "lv": big, "hot_overnight": [{}]})["verdict"].startswith("STAND ASIDE")
    a = assess(cal=[], **{**base, "lv": big, "tilt": 1})
    assert a["bias"] == "long", a["bias_why"]
    a = assess(cal=[], **{**base, "quotes": [{"label": "VIX", "px": 24.0, "chg": 0, "pct": 0}]})
    assert any(i["title"].startswith("VIX 24") and i["lvl"] == "warn" for i in a["items"])
    assert session_day(datetime(2026, 10, 19, 20, 28, tzinfo=ET_TZ)).isoformat() == "2026-10-20"
    assert session_day(datetime(2026, 10, 23, 17, 0, tzinfo=ET_TZ)).isoformat() == "2026-10-26"  # Fri evening -> Mon
    a = assess(cal=[], crowd={"bull_pct": 82, "leaning": 30, "hours": 6, "note": "Crowded long"}, **base)
    assert any(i["title"].startswith("Crowd 82%") and i["lvl"] == "warn" for i in a["items"])
    g = parse_gex({"as_of": "2026-11-20T22:00:00Z", "options_flow": {"pc_ratio_oi": 1.157},
                   "exposure": {"net_gex": -6.7e8, "gamma_flip": 210, "gamma_flip_status": "insufficient_local_coverage",
                                "call_wall": 220, "put_wall": None}})
    assert g["flip_ok"] is False and parse_gex({"exposure": {"net_gex": None}}) is None
    a = assess(cal=[], gex=g, **base)
    names = [L["name"] for L in a["levels"]]
    assert "Gamma flip (unverified)" in names and "Call wall" in names and "Put wall" not in names
    assert any("dealers short gamma" in i["title"] for i in a["items"])
    row = lambda ll, ls, al, as_: {"report_date_as_yyyy_mm_dd": "2026-11-17T00:00:00.000", "lev_money_positions_long": ll,
        "lev_money_positions_short": ls, "asset_mgr_positions_long": al, "asset_mgr_positions_short": as_,
        "change_in_lev_money_long": "-5", "change_in_lev_money_short": "20", "change_in_asset_mgr_long": "5", "change_in_asset_mgr_short": "-5"}
    c = parse_cot([row("10", "100", "50", "0"), row("50", "50", "100", "0"), row("90", "0", "0", "0")])
    assert c["lev"] == -90 and c["lev_rank"] == 0 and c["lev_chg"] == -25 and c["am"] == 50 and c["am_rank"] == 50
    a = assess(cal=[], cot=c, **base)
    assert any(i["title"].startswith("COT: lev funds net -90") and "Extreme for leveraged funds;" in i["detail"] for i in a["items"])
    render_text(a)
