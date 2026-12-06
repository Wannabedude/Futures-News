# Futures News: pre-market checklist for NQ / MNQ

A Python tool that scores each trading morning before the 9:30 ET open on Nasdaq-100 futures (NQ / MNQ) and gives one verdict:

- **CLEAR TO TRADE YOUR PLAN**
- **TRADE WITH CAUTION**
- **STAND ASIDE AT THE OPEN**

It replaces a gut-feel morning routine with the same checks in the same order every day.

## What it checks

| Step | Checks |
|---|---|
| 1. Calendar | High/medium-impact US data inside the 9:30–11:00 window, FOMC and Fed speakers, mega-cap earnings (NVDA, MSFT, AAPL, AMZN, META, …) |
| 2. Overnight | Globex high/low, gap vs the prior regular-session close, gap size measured in daily ATR |
| 3. Levels | Prior day high/low/close, overnight high/low, Asia (18:00–02:00 ET) and London (02:00–08:00 ET) session highs and lows, prior week high/low |
| 3b. Order map | Where stops and breakout orders likely cluster beyond each high/low, today's and the prior day's VWAP, the prior session's volume-profile point of control and value area, dealer gamma levels (call wall, put wall, gamma flip) |
| 3c. First-touch guard | When price tags a major level, blocks entries until 3 closed 5-minute candles, then classifies the reaction as acceptance, a failed breakout (sweep and reclaim), or chop |
| 4. Context | Daily trend, ATR, mega-cap leaders vs NQ, 10-year yield, dollar index, VIX, crowd sentiment |
| 5. Plan | Suggested bias and verdict, plus a plan template to fill in before the open |

Thresholds live in one `RULES` dictionary so they're easy to tune.

## Design choices

- **Standard library only.** No pandas or third-party packages; runs on any Python 3.9+.
- **Pure scoring logic.** `assess()` does no I/O, so every rule is unit-testable with synthetic bars.
- **Fails soft.** Each data source (5-minute bars, daily bars, earnings, leaders) fails independently and is reported, instead of crashing the whole checklist. Failed requests are cached for 10 minutes so a dead source doesn't stall the refresh loop.
- **Honest about its inputs.** The order map is inferred from public price, volume and options data. It is a map of where orders probably sit, not a live order book.

## Run it

```bash
python3 -c "import premarket; premarket.selftest()"   # run the test suite
```

`premarket.build(get, quotes, cal_events, news_items)` fetches Yahoo Finance data through the `get(url) -> str` function you pass in, scores the morning, and returns a dict; `premarket.render_text(result)` prints it as a checklist.

Dealer gamma levels are read from an optional `gex.json` next to the script, filled in each morning from a free source such as QuantWheel:

```json
{"date": "2026-12-07", "call_wall": 27000, "put_wall": 26000, "gamma_flip": 26600, "source": "QuantWheel"}
```

## Status

This repo currently holds the checklist engine (`premarket.py`). The news screener, crowd-sentiment feed and web dashboard that call it are being added next.

Built by Srujan Gopalam, with Claude (Anthropic's AI) as a coding partner.
