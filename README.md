# Futures News: a pre-market dashboard for NQ / MNQ

A local web dashboard I run every trading morning before the 9:30 ET open on Nasdaq-100 futures (NQ / MNQ). It pulls market news, the economic calendar, quotes, futures positioning and trader sentiment into one page, then scores the morning with a pre-market checklist that ends in one verdict:

- **CLEAR TO TRADE YOUR PLAN**
- **TRADE WITH CAUTION**
- **STAND ASIDE AT THE OPEN**

Standard library only (no pandas, no third-party packages).

## What's in it

| File | What it does |
|---|---|
| `web.py` | Local web server at `http://localhost:8787`. Background threads refresh quotes every 15 s, news and the calendar every minute, the checklist every 2 min and crowd sentiment every 2 min. Restarts itself if the network drops after sleep. |
| `index.html` | The dashboard: scored news feed, calendar, quotes, checklist with levels and a written trading plan, crowd panel. |
| `screener.py` | Pulls headlines from FinancialJuice, the Fed, Bloomberg, CNBC, MarketWatch, Investing.com and the FT, and scores each one for how likely it is to move NQ (Fed, yields, inflation data, mega-cap news) and in which direction. Also works as a terminal brief. |
| `premarket.py` | The checklist engine (below). |
| `crowd.py` | Reads StockTwits and Reddit for how retail traders are leaning on NQ, flags crowded trades (75%+ one way) and tags the strategies people mention. |

## The checklist

| Step | Checks |
|---|---|
| 1. Calendar | High/medium-impact US data inside the 9:30–11:00 window, FOMC and Fed speakers, mega-cap earnings |
| 2. Overnight | Globex high/low, gap vs the prior regular-session close, gap size measured in daily ATR |
| 3. Levels | Prior day high/low/close, overnight high/low, prior week high/low, NQ options gamma flip and walls |
| 4. Context | Daily trend, ATR, mega-cap leaders vs NQ, 10-year yield, dollar index, VIX, dealer gamma positioning (FlashAlpha), CFTC Commitments of Traders positioning for leveraged funds and asset managers, crowd sentiment |
| 5. Plan | Suggested bias, verdict, and a plan template to fill in before the open |

Thresholds live in one `RULES` dictionary. `assess()` does no I/O, so every rule is unit-tested with synthetic data. Each data source fails on its own and is reported, instead of taking the dashboard down.

The [`levels-and-order-map`](https://github.com/Wannabedude/futures-news/tree/levels-and-order-map) branch extends the checklist with Asia and London session levels, a map of where stops and breakout orders likely sit (VWAP, volume-profile value area), and a guard against entering on the first touch of a major level. A replay of that version on 33 real mornings is at the demo link below.

## Run it

```bash
python3 web.py            # runs the self-tests, then opens http://localhost:8787
python3 screener.py --checklist   # checklist only, in the terminal
```

Optional: put a FlashAlpha API key in `flashalpha.key` (kept out of git) for dealer gamma levels, and set `X_BEARER_TOKEN` for X posts in the crowd panel.

Demo of the checklist on real NQ data: https://claude.ai/artifact/PEayQG4BLp3q725Mo4PmPA

Built by Srujan Gopalam, with Claude (Anthropic's AI) as a coding partner. Practice tool, not trading advice.
