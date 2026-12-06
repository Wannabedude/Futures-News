#!/usr/bin/env python3
"""Pre-market + live news screener for NQ / MNQ / ES. Stdlib only.

  python3 screener.py           # pre-market brief, then live feed
  python3 screener.py --open    # also open the trading sites in your browser
  python3 screener.py --once    # brief only, no live loop
  python3 screener.py --rules   # print scoring rules
  python3 screener.py --checklist  # pre-market checklist only (calendar, overnight, levels, context, verdict)
  python3 crowd.py              # what StockTwits/Reddit traders are leaning and which strategies they mention
"""
import json, re, subprocess, sys, time, urllib.request, webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0"}
POLL_SECS = 60  # FinancialJuice rate-limits (Cloudflare 1015) if hit much faster

FEEDS = {
    "FinancialJuice": "https://www.financialjuice.com/feed.ashx?xy=rss",
    "Fed":            "https://www.federalreserve.gov/feeds/press_all.xml",
    "Bloomberg":      "https://feeds.bloomberg.com/markets/news.rss",
    "CNBC":           "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "MarketWatch":    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "Investing":      "https://www.investing.com/rss/news_25.rss",
    "FT":             "https://www.ft.com/markets?format=rss",
}
CALENDAR = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"  # ForexFactory
QUOTES = {"NQ/MNQ": "NQ=F", "ES/MES": "ES=F", "VIX": "^VIX", "US10Y": "^TNX", "DXY": "DX-Y.NYB"}

SITES = [  # opened with --open
    "https://www.forexfactory.com/calendar",
    "https://www.financialjuice.com/home",
    "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
    "https://www.investing.com/earnings-calendar/",
    "https://finviz.com/futures.ashx",
    "https://www.tradingview.com/chart/?symbol=CME_MINI%3AMNQ1!",
]

# (weight, tag, regex) scored on the headline only. Tuned for NQ/MNQ: US macro, Fed, yields,
# Nasdaq-100 heavyweights and AI/semis move it; foreign central banks and personal-finance fluff don't.
RULES = [
    (6, "FED",    r"fomc|powell|federal open market|fed (chair|governor|rate|decision|minutes|hold|cut|hike|speak)|"
                  r"warsh|waller|jefferson|bowman|goolsbee|kashkari|musalem|logan|miran|hammack|fed'?s? (williams|daly|barr|cook)"),
    (6, "DATA",   r"\bcpi\b|consumer prices|\bppi\b|wholesale prices|\bpce\b|nonfarm|payrolls|\bnfp\b|jobless claims|"
                  r"unemployment rate|\bgdp\b|\bism\b|retail sales|jolts|durable goods|michigan|core inflation"),
    (4, "MEGA",   r"nvidia|nvda|microsoft|msft|apple|aapl|amazon|amzn|alphabet|google|googl|meta\b|broadcom|avgo|tesla|tsla"),
    (3, "INDEX",  r"nasdaq|ndx|\bnq\b|s&p 500|\bspx\b|us stocks|wall st|tech (stocks|shares)|chip stocks|semiconductors?|"
                  r"stock futures|equity futures|magnificent|mag 7|risk.?off|sell.?off|rout"),
    (3, "YIELDS", r"treasur(y|ies)|10-year|bond yields|yields (jump|surge|spike|fall|drop)|note auction|bond auction|term premium"),
    (3, "TRADE",  r"tariff|export (control|curb|ban)|trade (deal|war)|rare earth|chip (ban|curb)"),
    (1, "AI",     r"\bai\b|openai|anthropic|data cent(er|re)|chips?\b|micron|\bamd\b|tsmc|asml|intel\b|qualcomm|palantir|netflix|costco"),
    (2, "MOVE",   r"rall(y|ies)|surg|plung|tumbl|soar|sink|slump|climb|jump|slid|upgrade|downgrade|price target|beats|misses|halt"),
    (2, "US",     r"inflation|recession|deficit|shutdown|debt ceiling|bessent|downgrade"),
    (2, "OIL",    r"crude|\boil\b|hormuz|opec|brent|wti"),
    (1, "EARN",   r"earnings|guidance|beats|misses|revenue|outlook|results"),
    (1, "GEO",    r"iran|israel|missile|strike|attack|china|xi\b|trump"),
    (-5, None,    r"bank of canada|\bboc\b|canada|canadian|\brba\b|rbnz|new zealand|australia|\becb\b|\bboe\b|bank of england|"
                  r"\bboj\b|bank of japan|pboc|india|philippine|indonesia|brazil|ftse|\basx\b|uk economy|nikkei|germany|french|france"),
    (-5, None,    r"^(is|should|could|why|what|how|when|forget|meet|worried|retiring)\b|\?$|dividend|\betf\b|passive income|"
                  r"retire|\byour\b|\bi'?m\b|\bi\b|scam|private equity|enforcement action|approval of application|bancorp|"
                  r"bancshares|comment period|resolution plan|bill auction|fx options expiries"),
]
PATTERNS = [(w, t, re.compile(rf"\b(?:{p})" if not p.startswith("^") else p, re.I)) for w, t, p in RULES]
HOT, SHOW = 6, 4  # 🔴 + desktop alert at HOT, printed at SHOW

# Direction for NQ. Specific phrases (±2) override generic move words (±1), so
# "yields fall" = -1 +2 = bullish, "treasuries fall" (yields up) = bearish.
# ponytail: keyword heuristic, misreads sarcasm/subject ("gold rallies"); swap for an LLM call if it matters
BIAS = [
    (+2, r"rate cuts?|dovish|(inflation|prices?) (cool|ease|slow)|(cooler|softer|benign) (than|inflation|cpi|ppi)|"
         r"yields? (fall|drop|slide|declin|ease|retreat|tumbl|plung)|treasuries (rally|gain|climb)|bonds rally|"
         r"trade deal|tariffs? (cut|paus|relief|exempt|delay|lower)|ceasefire|truce|peace (deal|talks|agreement)|de-?escalat|"
         r"(oil|crude|brent|wti) (fall|drop|slide|slump|tumbl|plung|sink|declin|eas)|stimulus|"
         r"(recover|rebound|spring|bounce|climb|rall|revival).{0,40}(rout|sell.?off|slump|losses|plunge)|"
         r"(beats?|tops?|above) (estimates|expectations|forecasts?)|raises? (guidance|outlook|forecast)|record high|buyback|upgrade"),
    (-2, r"rate hikes?|hawkish|(hot|hotter|sticky|firm)( than expected)? (inflation|cpi|ppi|pce)|"
         r"(inflation|prices?|cpi|ppi) (jump|surge|rise|rose|accelerat|spike|soar|heat)|accelerating|"
         r"yields? (jump|surge|spike|rise|climb|soar|elevated|stay (high|elevated)|hit)|treasuries (fall|slide|sell|drop|slump)|bond rout|"
         r"tariff|export (control|curb|ban)|chip (ban|curb)|sanction|escalat|shutdown|default|recession|"
         r"(oil|crude|brent|wti) (surge|jump|soar|spike|rise|climb|rall)|"
         r"(miss(es)?|below) (estimates|expectations)|(cuts?|lowers?|weak) (guidance|outlook|forecast)|downgrade|antitrust|probe"),
    (+1, r"rall(y|ies)|surg|soar|jump|climb|rebound|recover|bounce|spring back|revival|gain|beats?|strong|optimis|bull"),
    (-1, r"tumbl|plung|sink|slump|slid|fall|drop|declin|sell.?off|rout|crash|miss|warn|fear|worr|attack|missile|strike|war\b|bear"),
]
BIAS_RX = [(w, re.compile(rf"\b(?:{p})", re.I)) for w, p in BIAS]
# FinancialJuice data prints: "US CPI YoY Actual 3.9% (Forecast 3.7%, Previous 3.5%)"
ACTUAL = re.compile(r"actual\s+(-?[\d.]+)\D*?\(forecast\s+(-?[\d.]+)", re.I)
HOT_IF_HIGHER = re.compile(r"\b(cpi|ppi|pce|inflation|prices|earnings|wages)\b", re.I)  # higher = hawkish = bearish
DOVISH_IF_HIGHER = re.compile(r"jobless|claims|unemployment rate", re.I)  # higher = dovish = bullish


def bias(title):
    """-> +1 bullish, -1 bearish, 0 neutral for NQ."""
    m = ACTUAL.search(title)
    if m and title.startswith("US ") and m[1] != m[2]:
        up = float(m[1]) > float(m[2])
        if HOT_IF_HIGHER.search(title):
            return -1 if up else 1
        if DOVISH_IF_HIGHER.search(title):
            return 1 if up else -1
    n = sum(w for w, rx in BIAS_RX if rx.search(title))
    return (n > 0) - (n < 0)


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10) as r:
        return r.read()


def score(text):
    """-> (score, tags). Each rule counts once per headline."""
    hits = [(w, t) for w, t, p in PATTERNS if p.search(text)]
    return sum(w for w, _ in hits), [t for w, t in hits if t and w >= 3]


def fetch_feed(name, url):
    out = []
    for it in ET.fromstring(get(url)).iter("item"):
        title = (it.findtext("title") or "").strip().removeprefix("FinancialJuice: ")
        raw = it.findtext("pubDate") or ""
        try:
            ts = parsedate_to_datetime(raw).astimezone(ET_TZ)
        except (TypeError, ValueError):
            try:  # Investing.com: "2026-10-19 23:36:29" UTC
                ts = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc).astimezone(ET_TZ)
            except ValueError:
                ts = datetime.now(ET_TZ)
        out.append({"src": name, "title": title, "link": it.findtext("link") or title, "ts": ts,
                    "score": score(title)[0], "tags": score(title)[1], "bias": bias(title)})
    return out


def fetch_all():
    items = []
    for name, url in FEEDS.items():
        try:
            items += fetch_feed(name, url)
        except Exception as e:  # one dead feed must not kill the screener
            print(f"  ! {name}: {e}", file=sys.stderr)
    return items


def quotes():
    rows = []
    for label, sym in QUOTES.items():
        try:
            m = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d"))["chart"]["result"][0]["meta"]
            px, prev = m["regularMarketPrice"], m["chartPreviousClose"]
            rows.append({"label": label, "px": px, "chg": px - prev, "pct": (px / prev - 1) * 100})
        except Exception as e:
            rows.append({"label": label, "px": None, "err": str(e)})
    return rows


def calendar(day=None):
    """ForexFactory USD Medium/High events for `day` (ET date), or the whole week if None."""
    # ForexFactory 429s on repeat hits; data is weekly, so refetch at most hourly, fall back to stale copy
    cache = Path(__file__).with_name(".ff_calendar.json")
    if not cache.exists() or time.time() - cache.stat().st_mtime > 3600:
        try:
            cache.write_bytes(get(CALENDAR))
        except Exception:
            if not cache.exists():
                raise
    events = json.loads(cache.read_bytes())
    for e in events:
        ts = datetime.fromisoformat(e["date"]).astimezone(ET_TZ)
        if day in (None, ts.date()) and e["country"] == "USD" and e["impact"] in ("High", "Medium"):
            yield ts, e


def line(i):
    flag = "🔴" if i["score"] >= HOT else "🟡"
    tags = ",".join(i["tags"])
    arrow = {1: "▲ BULL", -1: "▼ BEAR", 0: "  ----"}[i["bias"]]
    return f"{flag} {i['ts']:%H:%M} {i['score']:>2} {arrow} {tags:<12} [{i['src']}] {i['title']}"


def notify(i):
    t = i["title"].replace('"', "'")
    subprocess.run(["osascript", "-e", f'display notification "{t}" with title "{i["src"]}" sound name "Glass"'])


def brief(items):
    now = datetime.now(ET_TZ)
    print(f"\n=== NQ / MNQ / ES pre-market brief  {now:%a %b %d %H:%M} ET ===\n")
    for q in quotes():
        print(f"  {q['label']:7} {q['px']:>10,.2f}  {q['chg']:+9.2f}  ({q['pct']:+.2f}%)" if q["px"] else f"  {q['label']:7} n/a")
    print("\n-- ForexFactory USD events today --")
    try:
        evs = list(calendar(now.date()))
        for ts, e in evs:
            mark = "🔴" if e["impact"] == "High" else "🟡"
            print(f"{mark} {ts:%H:%M} {e['title']:<40} f:{e['forecast'] or '-':>8}  p:{e['previous'] or '-':>8}")
        print("  (none)" if not evs else "")
    except Exception as e:
        print(f"  ! calendar: {e}")
    # overnight = since 6pm ET Globex open of the prior session
    since = now.replace(hour=18, minute=0, second=0, microsecond=0)
    if now < since:
        since -= timedelta(days=1)
    hits = sorted((i for i in items if i["score"] >= SHOW and i["ts"] >= since), key=lambda i: i["ts"])
    print(f"-- Overnight headlines (score>=4, since {since:%a %H:%M}) --")
    print("\n".join(map(line, hits)) or "  (none)")
    print_checklist(items)


def print_checklist(items):
    import premarket
    try:
        cal = list(calendar())
    except Exception:
        cal = []
    print(premarket.render_text(premarket.build(get, quotes(), cal, items)))


def live(seen):
    print(f"\n-- LIVE (poll {POLL_SECS}s, Ctrl-C to quit) --")
    while True:
        time.sleep(POLL_SECS)
        for i in sorted(fetch_all(), key=lambda i: i["ts"]):
            if i["link"] in seen:
                continue
            seen.add(i["link"])
            if i["score"] >= SHOW:
                print(line(i), flush=True)
            if i["score"] >= HOT:
                notify(i)


def selftest():
    sc = lambda t: score(t)[0]
    assert sc("Powell: Fed rate cut on the table") >= HOT
    assert sc("US CPI Actual 3.7% (Forecast 3.5%)") >= SHOW
    assert sc("Nvidia beats, guidance raised") >= HOT
    assert SHOW <= sc("Former Google CEO Schmidt owns 1% stake in Anthropic") < HOT
    assert sc("Treasuries Fall as Tech Shares Rebound") >= HOT
    assert sc("BMO sees Bank of Canada hike 25 BPS next week") < SHOW
    assert sc("Is This Number The Biggest Risk To Constellation Energy Stock?") < SHOW
    assert sc("Federal Reserve Board announces approval of application by Isabella Bank") < SHOW
    assert sc("Local bakery opens") == 0
    assert bias("Amazon Rallies as Morgan Stanley Sees Major AI Upside") == 1
    assert bias("Treasury yields fall after soft data") == 1
    assert bias("Wholesale prices jumped 6.3% annually") == -1
    assert bias("Powell signals rate cut in December") == 1
    assert bias("Trump threatens new chip tariffs on China") == -1
    assert bias("US CPI YoY Actual 3.9% (Forecast 3.7%, Previous 3.5%)") == -1
    assert bias("US Initial Jobless Claims Actual 250K (Forecast 225K, Previous 230K)") == 1
    assert bias("Micron and other chip stocks spring back to life after bruising selloff") == 1
    assert bias("Gold Declines as Bond Yields Stay Elevated Despite Oil Drop") == -1
    assert bias("Apple announces Oct. 28 event") == 0
    import premarket, crowd
    premarket.selftest()
    crowd.selftest()


if __name__ == "__main__":
    selftest()
    if "--rules" in sys.argv:
        print(f"show >= {SHOW}   🔴 alert >= {HOT}\n")
        for w, t, rx in RULES:
            print(f"{w:+3} {t or 'PENALTY':8} {rx}")
        sys.exit()
    if "--checklist" in sys.argv:
        print_checklist(fetch_all())
        sys.exit()
    if "--open" in sys.argv:
        for s in SITES:
            webbrowser.open_new_tab(s)
    items = fetch_all()
    brief(items)
    if "--once" not in sys.argv:
        try:
            live({i["link"] for i in items})
        except KeyboardInterrupt:
            pass
