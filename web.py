#!/usr/bin/env python3
"""Live NQ/MNQ/ES news screener in the browser.  python3 web.py  ->  http://localhost:8787"""
import json, os, sys, threading, time, webbrowser
from datetime import datetime
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import crowd
import premarket
import screener as s

PORT = 8787
QUOTE_SECS = 15
PREMARKET_SECS = 120  # Yahoo 5m/daily + leaders + Nasdaq earnings, each cached inside premarket.py
CROWD_SECS = 120  # StockTwits allows ~200 unauthenticated calls/hour; 3 symbols every 2 min stays well under
CROWD = crowd.Crowd()
state = {"quotes": [], "calendar": [], "news": {}, "premarket": None, "crowd": None, "updated": None, "errors": []}


def refresh():
    n = dead = 0
    while True:
        state["quotes"] = s.quotes()
        # After sleep/Wi-Fi changes this process has twice kept failing DNS/routes while the shell was fine.
        # Exit after ~5 min of total quote failure; launchd KeepAlive restarts us with a fresh network stack.
        dead = dead + 1 if all(q.get("px") is None for q in state["quotes"]) else 0
        if dead >= 20:
            print("quotes failing for 5 min, exiting so launchd restarts", flush=True)
            os._exit(1)
        if n % (s.POLL_SECS // QUOTE_SECS) == 0:
            try:
                state["calendar"] = [{"ts": ts.isoformat(), "title": e["title"], "impact": e["impact"],
                                      "forecast": e["forecast"], "previous": e["previous"]}
                                     for ts, e in s.calendar()]
            except Exception as e:
                state["errors"].append(f"calendar: {e}")
            for i in s.fetch_all():
                state["news"].setdefault(i["link"], {**i, "ts": i["ts"].isoformat()})
            # ponytail: keeps newest 800 in memory; restart clears history
            if len(state["news"]) > 800:
                keep = sorted(state["news"].values(), key=lambda i: i["ts"])[-800:]
                state["news"] = {i["link"]: i for i in keep}
        if n % (PREMARKET_SECS // QUOTE_SECS) == 0:
            try:
                cal = [(datetime.fromisoformat(e["ts"]), e) for e in state["calendar"]]
                news = [{**i, "ts": datetime.fromisoformat(i["ts"])} for i in state["news"].values()]
                cs = (state["crowd"] or {}).get("summary")
                state["premarket"] = premarket.build(s.get, state["quotes"], cal, news, crowd=cs)
            except Exception as e:
                state["errors"].append(f"premarket: {e}")
        state["updated"] = datetime.now(s.ET_TZ).isoformat()
        n += 1
        time.sleep(QUOTE_SECS)


def refresh_crowd():
    while True:
        try:
            CROWD.refresh()
            state["crowd"] = CROWD.snapshot()
        except Exception as e:
            state["errors"].append(f"crowd: {e}")
        time.sleep(CROWD_SECS)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(Path(__file__).parent), **kw)

    def do_GET(self):
        self.path = self.path.split("?")[0]  # ignore cache-busting ?t=...
        if self.path != "/api":
            if self.path == "/":
                self.path = "/index.html"
            if self.path != "/index.html":  # don't serve the source dir
                return self.send_error(404)
            return super().do_GET()
        news = sorted(state["news"].values(), key=lambda i: i["ts"], reverse=True)
        body = json.dumps({**state, "news": news, "errors": state["errors"][-5:],
                           "show": s.SHOW, "hot": s.HOT, "sites": s.SITES}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")  # always serve the latest page after code changes
        super().end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    s.selftest()
    crowd.selftest()
    threading.Thread(target=refresh, daemon=True).start()
    threading.Thread(target=refresh_crowd, daemon=True).start()
    print(f"http://localhost:{PORT}  (Ctrl-C to stop)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
