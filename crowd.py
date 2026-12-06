"""Crowd feed: what retail traders are saying about NQ/MNQ right now. Stdlib only.

Sources
  StockTwits  public symbol streams (QQQ, NQ futures, SPY). Posts carry an optional Bullish/Bearish tag.
  Reddit      public RSS of r/FuturesTrading, r/Daytrading, r/wallstreetbets, r/StockMarket.
  X           only if X_BEARER_TOKEN is set (X API recent search, paid tier). X blocks scraping,
              so without a key the dashboard just links to X live search.

Each post is tagged with the strategies it mentions (STRATEGIES) and a bull/bear lean.
Crowd data is context, not a signal: when 75%+ lean one way, treat it as a crowded trade.
"""
import html, json, os, re, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

STOCKTWITS = ["QQQ", "NQ_F", "SPY"]
REDDIT = ["FuturesTrading", "Daytrading", "wallstreetbets", "StockMarket"]
X_QUERY = '(MNQ OR "NQ futures" OR $NQ_F OR $QQQ OR "nasdaq futures") -is:retweet lang:en'
X_LIVE = "https://x.com/search?q=" + urllib.parse.quote('MNQ OR $NQ_F OR "nasdaq futures"') + "&f=live"
RELEVANT = re.compile(r"\b(nq|mnq|nasdaq|ndx|qqq|tech|es\b|mes|spy|spx|futures|nvda|vwap|opening range|orb)\b", re.I)
CROWDED = 75  # % one way

# (name, regex). Order = display order.
STRATEGIES = [
    ("Opening range breakout", r"\borb\b|opening range|first (5|15|30)[ -]?min|range break"),
    ("VWAP", r"\bvwap\b"),
    ("Failed break / sweep", r"sweep|liquidity grab|stop hunt|fake ?out|failed break|trap(ped)?|reclaim"),
    ("ICT / fair value gap", r"\bict\b|fair value gap|\bfvg\b|order block|silver bullet|\bmss\b|bos\b|displacement"),
    ("Trend pullback / EMA", r"\bema\b|moving average|pullback|buy the dip|btfd|higher low|trend ?line"),
    ("Key levels", r"\bpdh\b|\bpdl\b|prior day (high|low)|overnight (high|low)|globex|support|resistance|supply|demand"),
    ("Mean reversion / fade", r"\bfad(e|ing)\b|mean revers|overextended|reversal|short the rip|exhaust"),
    ("Scalping", r"scalp"),
    ("0DTE options", r"0 ?dte|zero ?dte|\bcalls?\b|\bputs?\b|straddle|iron condor"),
    ("News / earnings play", r"\bcpi\b|fomc|powell|earnings|\bppi\b|jobs report|nfp"),
    ("Prop / evaluation", r"topstep|apex|funded|combine|\beval\b|prop firm|drawdown"),
]
STRAT_RX = [(n, re.compile(rf"(?:{p})", re.I)) for n, p in STRATEGIES]
BULL = re.compile(r"\b(long|bull(ish)?|calls?|buy(ing)?|bought|moon|rip(ping)?|breakout|bounce|higher|green|squeeze)\b", re.I)
BEAR = re.compile(r"\b(short(ing|ed)?|bear(ish)?|puts?|sell(ing)?|sold|dump(ing)?|crash|tank(ing)?|lower|red|rug|fad(e|ing))\b", re.I)
TAG = re.compile(r"<[^>]+>")


def lean(text, label=None):
    """+1 / -1 / 0. A StockTwits Bullish/Bearish label wins; otherwise count words."""
    if label in ("Bullish", "Bearish"):
        return 1 if label == "Bullish" else -1
    b, s = len(BULL.findall(text)), len(BEAR.findall(text))
    return (b > s) - (s > b)


def strategies(text):
    return [n for n, rx in STRAT_RX if rx.search(text)]


def post(src, author, text, url, ts, label=None, likes=0):
    text = re.sub(r"\s+", " ", TAG.sub(" ", text or "")).strip()
    return {"src": src, "author": author, "text": text[:400], "link": url, "ts": ts.isoformat(),
            "lean": lean(text, label), "tagged": label in ("Bullish", "Bearish"), "strats": strategies(text), "likes": likes}


def parse_stocktwits(js, sym):
    out = []
    for m in js.get("messages", []):
        ts = datetime.fromisoformat(m["created_at"].replace("Z", "+00:00"))
        label = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
        user = (m.get("user") or {}).get("username", "?")
        out.append(post(f"StockTwits ${sym}", user, html.unescape(m.get("body", "")), f"https://stocktwits.com/{user}/message/{m['id']}",
                        ts, label, ((m.get("likes") or {}).get("total") or 0)))
    return out


def parse_reddit(xml, sub):
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(xml).findall("a:entry", ns):
        title = e.findtext("a:title", "", ns)
        body = e.findtext("a:content", "", ns)
        link = (e.find("a:link", ns).attrib.get("href") if e.find("a:link", ns) is not None else "")
        raw = e.findtext("a:updated", "", ns) or e.findtext("a:published", "", ns)
        ts = datetime.fromisoformat(raw) if raw else datetime.now(timezone.utc)
        author = (e.findtext("a:author/a:name", "", ns) or "").removeprefix("/u/")
        p = post(f"r/{sub}", author, f"{title}. {TAG.sub(' ', body)[:300]}", link, ts)
        p["title"] = title
        out.append(p)
    return out


def parse_x(js):
    users = {u["id"]: u["username"] for u in (js.get("includes") or {}).get("users", [])}
    out = []
    for t in js.get("data", []):
        u = users.get(t.get("author_id"), "?")
        ts = datetime.fromisoformat(t["created_at"].replace("Z", "+00:00"))
        out.append(post("X", u, t["text"], f"https://x.com/{u}/status/{t['id']}", ts,
                        likes=(t.get("public_metrics") or {}).get("like_count", 0)))
    return out


def _req(url, headers):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as r:
        return r.read()


def fetch(errors, fetcher=_req):
    """-> list of posts from every source that answers; failures go to `errors`."""
    ua = {"User-Agent": "Mozilla/5.0 (Macintosh) futures-news/1.0"}
    posts = []
    for sym in STOCKTWITS:
        try:
            posts += parse_stocktwits(json.loads(fetcher(f"https://api.stocktwits.com/api/2/streams/symbol/{sym}.json", ua)), sym)
        except Exception as e:
            errors.append(f"StockTwits {sym}: {e}")
    for sub in REDDIT:
        try:
            rows = parse_reddit(fetcher(f"https://www.reddit.com/r/{sub}/new/.rss?limit=50", ua), sub)
            if sub in ("wallstreetbets", "StockMarket"):  # broad subs: keep only index/futures talk
                rows = [p for p in rows if RELEVANT.search(p["text"])]
            posts += rows
        except Exception as e:
            errors.append(f"Reddit r/{sub}: {e}")
    tok = os.environ.get("X_BEARER_TOKEN")
    if tok:
        q = urllib.parse.urlencode({"query": X_QUERY, "max_results": 50, "tweet.fields": "created_at,public_metrics,author_id",
                                    "expansions": "author_id", "user.fields": "username"})
        try:
            posts += parse_x(json.loads(fetcher(f"https://api.x.com/2/tweets/search/recent?{q}", {**ua, "Authorization": f"Bearer {tok}"})))
        except Exception as e:
            errors.append(f"X: {e}")
    return posts


def summarize(posts, hours=6, now=None):
    """Lean and strategy counts over the last `hours`."""
    now = now or datetime.now(timezone.utc)
    recent = [p for p in posts if (now - datetime.fromisoformat(p["ts"])).total_seconds() <= hours * 3600]
    tagged = [p for p in recent if p["lean"]]
    bull = sum(p["lean"] > 0 for p in tagged)
    pct = round(100 * bull / len(tagged)) if tagged else None
    counts = {}
    for p in recent:
        for s in p["strats"]:
            counts[s] = counts.get(s, 0) + 1
    by_src = {}
    for p in recent:
        k = p["src"].split(" ")[0]
        by_src[k] = by_src.get(k, 0) + 1
    note = None
    if pct is not None and len(tagged) >= 20 and (pct >= CROWDED or pct <= 100 - CROWDED):
        note = f"Crowded {'long' if pct >= 50 else 'short'}: {pct if pct >= 50 else 100 - pct}% lean one way. Watch for a squeeze the other way."
    return {"hours": hours, "n": len(recent), "leaning": len(tagged), "bull_pct": pct,
            "strategies": sorted(counts.items(), key=lambda kv: -kv[1]), "by_source": by_src, "note": note}


class Crowd:
    """Keeps a rolling de-duplicated set of posts for web.py."""
    def __init__(self, keep=600):
        self.posts, self.keep, self.errors, self.updated = {}, keep, [], None

    def refresh(self, fetcher=_req):
        errs = []
        for p in fetch(errs, fetcher):
            self.posts.setdefault(p["link"], p)
        if len(self.posts) > self.keep:
            newest = sorted(self.posts.values(), key=lambda p: p["ts"])[-self.keep:]
            self.posts = {p["link"]: p for p in newest}
        self.errors, self.updated = errs, datetime.now(timezone.utc).isoformat()

    def snapshot(self):
        posts = sorted(self.posts.values(), key=lambda p: p["ts"], reverse=True)
        return {"posts": posts[:300], "summary": summarize(posts), "errors": self.errors, "updated": self.updated,
                "x_enabled": bool(os.environ.get("X_BEARER_TOKEN")), "x_live": X_LIVE,
                "sites": ["https://stocktwits.com/symbol/QQQ", "https://www.reddit.com/r/FuturesTrading/new/", X_LIVE]}


def selftest():
    st = {"messages": [
        {"id": 1, "body": "Long NQ off the ORB retest, VWAP holding", "created_at": "2026-10-20T14:00:00Z",
         "user": {"username": "a"}, "entities": {"sentiment": {"basic": "Bullish"}}, "likes": {"total": 3}},
        {"id": 2, "body": "fading this pop, puts loaded", "created_at": "2026-10-20T14:05:00Z", "user": {"username": "b"}, "entities": {}},
        {"id": 3, "body": "lunch", "created_at": "2026-10-20T14:06:00Z", "user": {"username": "c"}, "entities": {"sentiment": None}}]}
    ps = parse_stocktwits(st, "QQQ")
    assert ps[0]["lean"] == 1 and "Opening range breakout" in ps[0]["strats"] and "VWAP" in ps[0]["strats"]
    assert ps[1]["lean"] == -1 and "Mean reversion / fade" in ps[1]["strats"] and "0DTE options" in ps[1]["strats"]
    assert ps[2]["lean"] == 0 and ps[2]["strats"] == []
    rss = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><author><name>/u/trader1</name></author>
      <title>Got swept at PDL then it reclaimed - NQ</title><link href="https://www.reddit.com/r/FuturesTrading/comments/x/"/>
      <updated>2026-10-20T13:50:00+00:00</updated><content type="html">&lt;p&gt;Passed my topstep combine using FVG entries&lt;/p&gt;</content></entry></feed>'''
    pr = parse_reddit(rss, "FuturesTrading")
    assert pr[0]["author"] == "trader1" and {"Failed break / sweep", "Key levels", "Prop / evaluation", "ICT / fair value gap"} <= set(pr[0]["strats"])
    xj = {"data": [{"id": "9", "author_id": "u1", "text": "MNQ short below ONL", "created_at": "2026-10-20T14:01:00.000Z",
                    "public_metrics": {"like_count": 7}}], "includes": {"users": [{"id": "u1", "username": "fut"}]}}
    px = parse_x(xj)
    assert px[0]["link"].endswith("/fut/status/9") and px[0]["lean"] == -1 and px[0]["likes"] == 7
    now = datetime(2026, 10, 20, 14, 30, tzinfo=timezone.utc)
    s = summarize(ps + pr + px, now=now)
    assert s["n"] == 5 and s["leaning"] == 3 and s["bull_pct"] == 33 and s["note"] is None
    many = [dict(ps[0], link=str(i)) for i in range(25)]
    assert summarize(many, now=now)["note"].startswith("Crowded long")

    def fake(url, headers):
        if "stocktwits" in url: return json.dumps(st).encode()
        if "reddit" in url: return rss
        raise OSError("no")
    c = Crowd(); c.refresh(fake)
    snap = c.snapshot()
    assert len(snap["posts"]) == 4 and not snap["errors"]  # 3 stocktwits links + 1 reddit (dupes across subs/symbols collapse)


if __name__ == "__main__":
    selftest()
    c = Crowd(); c.refresh()
    s = c.snapshot()["summary"]
    print(f"{s['n']} posts in {s['hours']}h, {s['bull_pct']}% bullish of {s['leaning']} leaning", s["note"] or "")
    for name, n in s["strategies"]:
        print(f"  {n:>3}  {name}")
    for e in c.errors:
        print("  !", e)
