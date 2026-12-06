"""Pre-market checklist for NQ / MNQ. Stdlib only; imported by screener.py and web.py.

Runs the routine in order:
  1. Calendar    -> trade the open at all? (9:30-11:00 data, FOMC, Fed speakers, mega-cap earnings)
  2. Overnight   -> Globex high/low, gap vs prior RTH close, gap size in daily ATR
  3. Levels      -> prior day H/L/C (RTH), overnight H/L, Asia/London H/L, prior week H/L
                    + where the orders likely sit (stops/breakout buyers, VWAP/value area, dealer GEX walls)
                    + first-touch guard: no entry until 3 closed 5m candles after price tags a major level
  4. Context     -> daily trend, ATR, leaders vs NQ, 10Y, dollar, VIX
  5. Plan        -> suggested bias + verdict (CLEAR / CAUTION / STAND ASIDE)
  6. Skip rules  -> any STOP item = no trade at the open

Thresholds live in RULES so they're easy to tune.
"""
import json, time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")
OPEN, CLOSE, WINDOW_END = 9 * 60 + 30, 16 * 60, 11 * 60  # minutes after midnight ET; ORB window is 9:30-11:00
ASIA_END, LONDON_END = 2 * 60, 8 * 60  # Asia = 18:00-02:00 ET, London = 02:00-08:00 ET (ET clock, so DST is handled)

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
    "touch_tol_pts": 3.0,      # a 5m bar within this many NQ points of a level counts as a touch
    "approach_pts": 25.0,      # "approaching" warning when price is this close and hasn't tagged it yet
    "wait_candles": 3,         # closed 5m candles to wait after the first touch
    "touch_relevant_pts": 60.0,# keep reporting a tested level while price is within this distance
    "stop_zone_pts": (2.0, 15.0),  # where stops/breakout orders cluster beyond a high/low (sweep zone)
    "profile_step": 5.0,       # volume-profile bin size in NQ points
}
HIGH_KEYS = {"pdh": "prior day high", "onh": "overnight high", "ash": "Asia high", "lnh": "London high", "pwh": "prior week high"}
LOW_KEYS = {"pdl": "prior day low", "onl": "overnight low", "asl": "Asia low", "lnl": "London low", "pwl": "prior week low"}
GEX_FILE = Path(__file__).with_name("gex.json")  # paste daily: {"date","call_wall","put_wall","gamma_flip","source"}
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


def yahoo_bars(get, sym, interval, rng, ttl=60, prepost=False, vol=False):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={rng}" + ("&includePrePost=true" if prepost else "")
    return parse_chart(_get_json(get, url, ttl), vol)


def parse_chart(js, vol=False):
    """Yahoo v8 chart JSON -> (meta, [(datetime ET, o, h, l, c), ...]) skipping null bars.
    vol=True appends volume as a 6th element (0 when Yahoo has none)."""
    r = js["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(r.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        bar = (datetime.fromtimestamp(ts, ET_TZ), o, h, l, c)
        if vol:
            bar += ((q.get("volume") or [None] * (i + 1))[i] or 0,)
        bars.append(bar)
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
        asia = [b for b in on if b[0].date() == ref or mins(b[0]) < ASIA_END]
        london = [b for b in on if b[0].date() > ref and ASIA_END <= mins(b[0]) < LONDON_END]
        if asia:
            out["ash"], out["asl"] = max(b[2] for b in asia), min(b[3] for b in asia)
        if london:
            out["lnh"], out["lnl"] = max(b[2] for b in london), min(b[3] for b in london)
    today = rth.get(now.date()) if now.date() > ref else None
    if today:
        orb = [b for b in today if mins(b[0]) < OPEN + 15]
        out["orh"], out["orl"] = max(b[2] for b in orb), min(b[3] for b in orb)
    # institutional references (need volume: 6-tuple bars)
    pv, pp = vwap(s), volume_profile(s)
    if pv:
        out["pvwap"] = pv
    if pp:
        out["ppoc"], out["pvah"], out["pval"] = pp["poc"], pp["vah"], pp["val"]
    if today:
        tv = vwap(today)
        if tv:
            out["vwap"] = tv
    out["_today"] = today or []  # raw bars for the first-touch guard (not serialized)
    return out


def vwap(bars):
    v = sum(b[5] for b in bars if len(b) > 5)
    return sum((b[2] + b[3] + b[4]) / 3 * b[5] for b in bars) / v if v else None


def volume_profile(bars, step=None, va=0.70):
    """5m bars with volume -> POC and 70% value area. Each bar's volume is spread evenly over its range."""
    step = step or RULES["profile_step"]
    if not bars or len(bars[0]) < 6 or not sum(b[5] for b in bars):
        return None
    hist = defaultdict(float)
    for b in bars:
        lo = int(b[3] // step)
        hi = max(lo, int((b[2] - 1e-9) // step))  # a high exactly on a bin edge belongs to the bin below
        for k in range(lo, hi + 1):
            hist[k] += b[5] / (hi - lo + 1)
    keys = sorted(hist)
    tot, poc = sum(hist.values()), max(keys, key=lambda k: hist[k])
    i = j = keys.index(poc)
    acc = hist[poc]
    while acc < va * tot and (i > 0 or j < len(keys) - 1):
        up = hist[keys[j + 1]] if j < len(keys) - 1 else -1
        dn = hist[keys[i - 1]] if i > 0 else -1
        if up >= dn:
            j += 1; acc += up
        else:
            i -= 1; acc += dn
    return {"poc": (poc + 0.5) * step, "vah": (keys[j] + 1) * step, "val": keys[i] * step}


def load_gex(day):
    """Dealer levels pasted by hand (QuantWheel / FlashAlpha / MenthorQ). Returns (gex or None, note)."""
    try:
        g = json.loads(GEX_FILE.read_text())
    except FileNotFoundError:
        return None, "missing"
    except Exception as e:
        return None, f"unreadable ({e})"
    if not any(g.get(k) for k in ("call_wall", "put_wall", "gamma_flip")):
        return None, "has no levels filled in"
    if str(g.get("date")) != day.isoformat():
        return g, f"stale (dated {g.get('date')})"
    return g, "ok"


def _merge_levels(cands, tol):
    """[(px, name, kind)] -> merged list; levels within tol become one ('prior day high / Asia high')."""
    out = []
    for px, name, kind in sorted(cands):
        if out and abs(px - out[-1][0]) <= tol and out[-1][2] == kind:
            out[-1] = (out[-1][0], out[-1][1] + " / " + name, kind)
        else:
            out.append((px, name, kind))
    return out


def order_map(lv, dc, gex=None, gex_note="missing"):
    """Where orders likely sit. These are inferred zones from public price/volume/options data, not a live order book.
    Returns (items, extra_levels)."""
    R, items, extra = RULES, [], []
    last = lv["last"]
    a, b = R["stop_zone_pts"]
    hi = {k: lv[k] for k in HIGH_KEYS if k in lv}
    lo = {k: lv[k] for k in LOW_KEYS if k in lv}
    if dc and dc.get("pwh"):
        hi["pwh"], lo["pwl"] = dc["pwh"], dc["pwl"]
    tol = R["touch_tol_pts"]
    above = _merge_levels([(px, HIGH_KEYS[k], "h") for k, px in hi.items() if px > last], tol)[:2]
    below = _merge_levels([(px, LOW_KEYS[k], "l") for k, px in lo.items() if px < last], tol)[-2:][::-1]
    if above or below:
        parts = []
        if above:
            parts.append("Buy stops + breakout buyers: " + ", ".join(f"{px + a:,.0f}-{px + b:,.0f} (above {n})" for px, n, _ in above))
        if below:
            parts.append("Sell stops + breakdown sellers: " + ", ".join(f"{px - b:,.0f}-{px - a:,.0f} (below {n})" for px, n, _ in below))
        items.append(("info", 3, "Liquidity: where stops and breakout orders sit",
                      ". ".join(parts) + ". Price is drawn to these zones. The first push into one is usually the sweep, not the entry."))
    inst = []
    if "vwap" in lv:
        inst.append(f"VWAP {lv['vwap']:,.2f} ({'above: buyers in control' if last > lv['vwap'] else 'below: sellers in control'})")
        extra.append({"key": "vwap", "name": "VWAP (today)", "px": lv["vwap"], "group": "institutional"})
    if "pvwap" in lv:
        extra.append({"key": "pvwap", "name": "Prior day VWAP", "px": lv["pvwap"], "group": "institutional"})
    if "ppoc" in lv:
        where = "inside value (balanced, fade the edges)" if lv["pval"] <= last <= lv["pvah"] else \
                "above value (buyers accepted higher)" if last > lv["pvah"] else "below value (sellers accepted lower)"
        inst.append(f"prior POC {lv['ppoc']:,.0f}, value area {lv['pval']:,.0f}-{lv['pvah']:,.0f}, price {where}")
        extra += [{"key": "ppoc", "name": "Prior POC", "px": lv["ppoc"], "group": "institutional"},
                  {"key": "pvah", "name": "Prior value high", "px": lv["pvah"], "group": "institutional"},
                  {"key": "pval", "name": "Prior value low", "px": lv["pval"], "group": "institutional"}]
    if inst:
        items.append(("info", 3, "Institutional: " + "; ".join(inst),
                      "Funds benchmark fills to VWAP and defend the prior high-volume price (POC). "
                      "First pullbacks to VWAP/POC in a trend are where size gets added."))
    if gex and gex_note == "ok":
        g = []
        for key, name, why in (("call_wall", "Call wall", "dealers sell rallies into it"),
                               ("put_wall", "Put wall", "dealers buy dips into it"),
                               ("gamma_flip", "Gamma flip", "above = chop/mean-revert, below = trend/expansion")):
            if gex.get(key):
                g.append(f"{name} {float(gex[key]):,.0f} ({why})")
                extra.append({"key": key, "name": name, "px": float(gex[key]), "group": "dealer"})
        flip = gex.get("gamma_flip")
        regime = "" if not flip else (" Price is ABOVE the flip: expect ranges to hold." if last > float(flip)
                                       else " Price is BELOW the flip: moves extend, respect breakouts.")
        items.append(("info", 3, "Dealers (GEX): " + "; ".join(g), f"From {gex.get('source', 'gex.json')}.{regime}"))
    else:
        why = "No gex.json" if gex_note == "missing" else f"gex.json {gex_note}"
        items.append(("info", 3, f"Dealers (GEX): {why}",
                      "Paste today's NQ call wall, put wall and gamma flip from quantwheel.com/tools/futures-gex/nq "
                      f"into {GEX_FILE.name}, e.g. {{\"date\": \"YYYY-MM-DD\", \"call_wall\": 27000, \"put_wall\": 26000, \"gamma_flip\": 26600, \"source\": \"QuantWheel\"}}"))
    r100 = int(last // 100) * 100
    items.append(("info", 3, f"Round strikes nearby: {r100:,} / {r100 + 100:,}",
                  "Options open interest clusters on round 100s; dealer hedging makes them sticky intraday."))
    return items, extra


def first_touch(lv, dc, now, gex=None):
    """Guard against first-touch entries at major levels. Returns [(lvl, step, title, detail)]."""
    R, out = RULES, []
    tol, n_wait = R["touch_tol_pts"], R["wait_candles"]
    cands = [(lv[k], n, "high") for k, n in HIGH_KEYS.items() if k in lv]
    cands += [(lv[k], n, "low") for k, n in LOW_KEYS.items() if k in lv]
    if dc and dc.get("pwh"):
        cands += [(dc["pwh"], HIGH_KEYS["pwh"], "high"), (dc["pwl"], LOW_KEYS["pwl"], "low")]
    if gex:
        if gex.get("call_wall"):
            cands.append((float(gex["call_wall"]), "call wall", "high"))
        if gex.get("put_wall"):
            cands.append((float(gex["put_wall"]), "put wall", "low"))
    last, today = lv["last"], lv.get("_today") or []
    rows = []
    for px, name, kind in _merge_levels(cands, tol):
        idx = next((i for i, b in enumerate(today) if b[2] >= px - tol and b[3] <= px + tol), None)
        dist = abs(last - px)
        if idx is None:
            if dist <= R["approach_pts"]:
                rows.append((dist, "warn", f"Approaching {name} ({px:,.2f}): no first-touch entry",
                             f"When it tags, wait {n_wait} closed 5m candles. Holds beyond it = trade the retest with it. "
                             "Pokes through and closes back = trade the reclaim the other way. Chops both sides = no trade."))
            continue
        closed = [b for b in today[idx:] if b[0] + timedelta(minutes=5) <= now]
        if len(closed) < n_wait:
            left = n_wait - len(closed)
            rows.append((dist, "warn", f"First touch of {name} ({px:,.2f}) at {today[idx][0]:%H:%M}: wait {left} more 5m close{'s' * (left > 1)}",
                         "No entry yet. Stops and breakout orders are being hit here; let the sweep or the hold show itself."))
            continue
        if dist > R["touch_relevant_pts"]:
            continue
        c3 = [b[4] for b in closed[-n_wait:]]
        ext_hi, ext_lo = max(b[2] for b in today[idx:]), min(b[3] for b in today[idx:])
        if all(c > px for c in c3):
            t = f"Held above {name} ({px:,.2f}) for {n_wait} closes"
            d = ("Acceptance. Long a pullback that holds the level, stop under the pullback low." if kind == "high" else
                 ("Swept and reclaimed: failed breakdown. Long the retest from above, stop under the sweep low " f"{ext_lo:,.2f}."
                  if ext_lo < px else "Still a floor, no break. Long only on a rejection candle at the level, or wait."))
        elif all(c < px for c in c3):
            t = f"Held below {name} ({px:,.2f}) for {n_wait} closes"
            d = ("Swept and rejected: failed breakout. Short the retest from below, stop above the sweep high " f"{ext_hi:,.2f}."
                 if kind == "high" and ext_hi > px else
                 "Still a ceiling, no break. Short only on a rejection candle at the level, or wait." if kind == "high" else
                 "Acceptance below. Short a pullback that fails at the level, stop above the pullback high.")
        else:
            t, d = f"Chopping around {name} ({px:,.2f})", "Closes on both sides. No edge here: stand aside at this level."
        rows.append((dist, "info", t, d))
    rows.sort(key=lambda r: r[0])
    return [(lvl, 3, t, d) for _, lvl, t, d in rows[:3]]


def daily_context(dbars):
    """Daily bars -> ATR(14), SMA20/50 trend, prior week high/low. Drops the last (possibly partial) bar."""
    d = dbars[:-1] if len(dbars) > 20 else dbars
    trs = [max(h - l, abs(h - d[i - 1][4]), abs(l - d[i - 1][4])) for i, (_, o, h, l, c) in enumerate(d) if i]
    atr = sum(trs[-14:]) / min(14, len(trs))
    closes = [b[4] for b in d]
    sma = lambda n: sum(closes[-n:]) / n if len(closes) >= n else None
    s20, s50, last = sma(20), sma(50), closes[-1]
    trend = "range"
    if s20 and s50:
        trend = "up" if last > s20 > s50 else "down" if last < s20 < s50 else "range"
    weeks = defaultdict(list)
    for b in dbars:
        weeks[b[0].isocalendar()[:2]].append(b)
    wk = sorted(weeks)
    pw = weeks[wk[-2]] if len(wk) > 1 else []
    return {"atr": atr, "sma20": s20, "sma50": s50, "trend": trend, "dclose": last,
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

def assess(now, lv, dc, quotes, cal, earn, lead, hot_overnight, tilt, crowd=None, gex=None, gex_note="missing"):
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
                          ("onh", "Overnight high"), ("onl", "Overnight low"), ("ash", "Asia high"), ("asl", "Asia low"),
                          ("lnh", "London high"), ("lnl", "London low"), ("orh", "Opening range high"), ("orl", "Opening range low")):
            if key in lv:
                levels.append({"key": key, "name": name, "px": lv[key]})
    if dc and dc.get("pwh"):
        levels += [{"key": "pwh", "name": "Prior week high", "px": dc["pwh"]}, {"key": "pwl", "name": "Prior week low", "px": dc["pwl"]}]
    if lv:
        for L in levels:
            L["dist"] = L["px"] - lv["last"]
        if atr:
            near = [L for L in levels if abs(L["dist"]) <= R["near_level_atr"] * atr and L["key"] not in ("orh", "orl")]
            if near:
                add("info", 3, "Price is sitting near " + ", ".join(L["name"].lower() for L in near),
                    "Expect a reaction here; a sweep-and-reclaim of it is a valid setup.")
        levels.sort(key=lambda L: -L["px"])
        # Asia + London breakout: price beyond BOTH session extremes
        if "ash" in lv and "lnh" in lv:
            top, bot = max(lv["ash"], lv["lnh"]), min(lv["asl"], lv["lnl"])
            px = lv.get("last")
            if px > top:
                add("warn", 3, f"Above Asia and London highs (session high {top:,.2f})",
                    "Wait for a 5m close. Holds and retests the level = long, stop under the retest low. "
                    "Closes back below it = failed break, short with stop above the wick, target London mid then lows.")
            elif px < bot:
                add("warn", 3, f"Below Asia and London lows (session low {bot:,.2f})",
                    "Wait for a 5m close. Holds below and retests = short, stop above the retest high. "
                    "Closes back above it = failed break, long with stop below the wick, target London mid then highs.")
            else:
                add("info", 3, f"Inside the Asia/London range ({bot:,.2f} to {top:,.2f})",
                    "A break of either side after 9:30 is the setup; inside the range there is no edge.")
        for it in first_touch(lv, dc, now, gex if gex_note == "ok" else None):
            add(*it)
        om_items, extra = order_map(lv, dc, gex, gex_note)
        for it in om_items:
            add(*it)
        for L in extra:
            L["dist"] = L["px"] - lv["last"]
        levels += extra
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
        _, bars = yahoo_bars(get, "NQ=F", "5m", "5d", ttl=60, vol=True)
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
    gex, gex_note = load_gex(day)
    out = assess(now, lv, dc, quotes, cal_events, earn, lead, hot, tilt, crowd, gex, gex_note)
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
    now = datetime(2026, 10, 20, 8, 0, tzinfo=ET_TZ)  # Tuesday pre-market
    t0 = datetime(2026, 10, 19, 9, 30, tzinfo=ET_TZ)
    bars = [(t0 + timedelta(minutes=5 * k), 100 + k, 101 + k, 99 + k, 100.5 + k) for k in range(78)]  # Mon RTH
    on0 = datetime(2026, 10, 19, 18, 0, tzinfo=ET_TZ)
    bars += [(on0 + timedelta(minutes=5 * k), 190, 200, 170, 195) for k in range(100)]  # overnight to 02:15
    lv = intraday_levels(bars, now)
    assert lv["ref_date"] == "2026-10-19" and lv["pdh"] == 101 + 77 and lv["pdl"] == 99 and lv["pdc"] == 100.5 + 77
    assert (lv["onh"], lv["onl"], lv["last"]) == (200, 170, 195) and "orh" not in lv
    s_bars = [(datetime(2026, 10, 19, 20, 0, tzinfo=ET_TZ), 180, 190, 175, 185),  # Asia
              (datetime(2026, 10, 20, 1, 55, tzinfo=ET_TZ), 185, 192, 183, 186),  # Asia (before 02:00)
              (datetime(2026, 10, 20, 3, 0, tzinfo=ET_TZ), 186, 199, 184, 197),   # London
              (datetime(2026, 10, 20, 7, 55, tzinfo=ET_TZ), 197, 198, 181, 205)]  # London close
    sl = intraday_levels(bars[:78] + s_bars, now)
    assert (sl["ash"], sl["asl"], sl["lnh"], sl["lnl"]) == (192, 175, 199, 181)
    assert intraday_levels(bars, datetime(2026, 10, 19, 20, 28, tzinfo=ET_TZ))["ref_date"] == "2026-10-19"
    d0 = datetime(2026, 7, 1, tzinfo=ET_TZ)
    dbars = [(d0 + timedelta(days=k), 100 + k, 110 + k, 90 + k, 105 + k) for k in range(80)]
    dc = daily_context(dbars)
    assert dc["trend"] == "up" and 19 < dc["atr"] < 21 and dc["pwh"] is not None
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
    a = assess(cal=[], **{**base, "lv": {**sl, "last": 205}})
    assert any(i["title"].startswith("Above Asia and London highs (session high 199") for i in a["items"])
    a = assess(cal=[], **{**base, "lv": {**sl, "last": 188}})
    assert any(i["title"].startswith("Inside the Asia/London range") for i in a["items"])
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
    # volume profile / VWAP
    vb = [(t0 + timedelta(minutes=5 * k), 100, 110, 100, 105, 100 if k != 3 else 1000) for k in range(6)]
    vp = volume_profile(vb)
    assert 100 <= vp["val"] <= vp["poc"] <= vp["vah"] <= 110 and abs(vwap(vb) - 105) < 1e-9
    # first-touch guard + order map: prior day high 178 gets swept at 09:40 and rejected
    mon = [(t0 + timedelta(minutes=5 * k), 100 + k, 101 + k, 99 + k, 100.5 + k, 500) for k in range(78)]
    on = [(datetime(2026, 10, 19, 20, 0, tzinfo=ET_TZ), 170, 172, 160, 171, 50)]
    t1 = datetime(2026, 10, 20, 9, 30, tzinfo=ET_TZ)
    tue = [(t1, 171, 174, 170, 173, 900), (t1 + timedelta(minutes=5), 173, 174.5, 172, 174, 800),
           (t1 + timedelta(minutes=10), 175, 181, 174, 176, 1500), (t1 + timedelta(minutes=15), 176, 177, 173, 174, 700),
           (t1 + timedelta(minutes=20), 174, 176, 172, 173, 600)]
    dcf = {**dc, "pwh": 500, "pwl": 10}
    lv2 = intraday_levels(mon + on + tue[:3], datetime(2026, 10, 20, 9, 48, tzinfo=ET_TZ))
    assert "vwap" in lv2 and "ppoc" in lv2 and lv2["pval"] <= lv2["ppoc"] <= lv2["pvah"]
    ft = first_touch(lv2, dcf, datetime(2026, 10, 20, 9, 48, tzinfo=ET_TZ))
    assert any(t.startswith("First touch of prior day high (178.00) at 09:40: wait 2 more") for _, _, t, _ in ft), ft
    lv3 = intraday_levels(mon + on + tue, datetime(2026, 10, 20, 9, 56, tzinfo=ET_TZ))
    ft = first_touch(lv3, dcf, datetime(2026, 10, 20, 9, 56, tzinfo=ET_TZ))
    assert any(t.startswith("Held below prior day high") and "failed breakout" in d and "181.00" in d for _, _, t, d in ft), ft
    assert any(t.startswith("Held above Asia high / overnight high") for _, _, t, _ in ft), ft
    pre = first_touch({**lv3, "_today": [], "last": 160}, dcf, now)
    assert any(t.startswith("Approaching Asia high / overnight high") for _, _, t, _ in pre), pre
    gx = {"date": "2026-10-20", "call_wall": 200, "put_wall": 150, "gamma_flip": 170, "source": "test"}
    a = assess(cal=[], **{**base, "lv": lv3, "dc": dcf, "now": datetime(2026, 10, 20, 9, 56, tzinfo=ET_TZ)}, gex=gx, gex_note="ok")
    t = [i["title"] for i in a["items"]]
    assert any(x.startswith("Liquidity:") for x in t) and any(x.startswith("Institutional: VWAP") for x in t), t
    assert any(x.startswith("Dealers (GEX): Call wall 200") for x in t) and any(L["key"] == "gamma_flip" for L in a["levels"])
    a = assess(cal=[], **base)
    assert any(i["title"] == "Dealers (GEX): No gex.json" for i in a["items"])
    render_text(a)
    render_text(a)
