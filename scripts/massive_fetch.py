#!/usr/bin/env python3
"""Massive (formerly Polygon) end-of-day fallback for data/prices.json.

Runs in GitHub Actions after the Twelve Data step. The API key comes ONLY
from the environment variable MASSIVE_API_KEY, mapped by the workflow from
the repository secret of the same name. With no key set, the script prints
one line and exits 0, so the workflow is unchanged until a key is added.

What it does:
  - One "grouped daily" call returns the daily bar of every US stock for a
    date (free Stocks Basic plan: 5 calls/minute; a day's bars are ready at
    about 8:15 PM ET; weekends and holidays return an empty list).
  - It finds the two most recent trading days (at most 5 calls, paced to
    stay under 5 per minute) to get the close and the previous close.
  - For every universe ticker that Twelve Data did not price for that day
    or later, it writes the Massive close into data/prices.json, marked
    with source "Massive end-of-day". Fresher Twelve Data quotes are kept.
"""
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://api.massive.com"
KEY = os.environ.get("MASSIVE_API_KEY", "")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ET = ZoneInfo("America/New_York")
MAX_CALLS = 5
GAP_SECONDS = 13  # 5 calls/minute on the free plan

calls = 0


def scrub(text):
    return text.replace(KEY, "***") if KEY else text


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def grouped(day):
    global calls
    if calls:
        time.sleep(GAP_SECONDS)
    calls += 1
    url = f"{API}/v2/aggs/grouped/locale/us/market/stocks/{day}?adjusted=true&apiKey={KEY}"
    req = urllib.request.Request(url, headers={"User-Agent": "earnings-terminal-actions/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return {r["T"]: r for r in (body.get("results") or []) if r.get("T") and r.get("c") is not None}


def load_universe():
    with open(os.path.join(ROOT, "data", "top100-universe-v1.csv"), newline="", encoding="utf-8") as f:
        return [t for t in ((row.get("ticker") or "").strip() for row in csv.DictReader(f)) if t]


def main():
    if not KEY:
        print("Massive fallback: MASSIVE_API_KEY not set; skipped.")
        return 0

    path = os.path.join(ROOT, "data", "prices.json")
    prices = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                prices = json.load(f)
        except Exception:
            prices = {}
    quotes = prices.get("quotes") or {}
    tickers = load_universe()

    # A day's bars are ready at ~8:15 PM ET; before that, start from yesterday.
    now_et = datetime.now(ET)
    day = now_et.date() if (now_et.hour, now_et.minute) >= (20, 30) else now_et.date() - timedelta(days=1)
    found = []  # [(date_str, {ticker: bar})], newest first
    while calls < MAX_CALLS and len(found) < 2:
        if day.weekday() < 5:
            ds = day.isoformat()
            try:
                bars = grouped(ds)
            except urllib.error.HTTPError as e:
                print(f"Massive grouped daily {ds}: FAILED HTTP {e.code}")
                if e.code in (401, 403) and not found:
                    print("Massive rejected the key or this date; check the MASSIVE_API_KEY secret.", file=sys.stderr)
                    return 1
                break
            except Exception as e:
                print(f"Massive grouped daily {ds}: FAILED {type(e).__name__}: {scrub(str(e))}")
                break
            print(f"Massive grouped daily {ds}: {len(bars)} tickers")
            if bars:
                found.append((ds, bars))
        day -= timedelta(days=1)

    if not found:
        print("Massive fallback: no trading-day data found; prices.json left untouched.")
        return 0

    latest, bars = found[0]
    prev_bars = found[1][1] if len(found) > 1 else {}
    filled = []
    for tk in tickers:
        have = ((quotes.get(tk) or {}).get("datetime") or "")[:10]
        if have and have >= latest:
            continue  # Twelve Data already has this day or newer
        bar = bars.get(tk)
        if not bar:
            continue
        close = float(bar["c"])
        prev = prev_bars.get(tk, {}).get("c")
        prev = float(prev) if prev is not None else None
        quotes[tk] = {
            "price": close,
            "prev_close": prev,
            "change_pct": round((close / prev - 1) * 100, 2) if prev else None,
            "datetime": latest,
            "market_open": False,
            "source": "Massive end-of-day",
        }
        filled.append(tk)

    if not filled:
        print(f"Massive fallback: Twelve Data already covers {latest}; nothing to fill.")
        return 0

    td_count = sum(1 for q in quotes.values() if q.get("source") != "Massive end-of-day")
    prices.update({
        "generated_at": now_iso(),
        "source": "Twelve Data + Massive end-of-day closes" if td_count else "Massive end-of-day closes",
        "basis": prices.get("basis") or "Delayed quotes - not real-time; always display with source and timestamp",
        "count": len(quotes),
        "quotes": quotes,
    })
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prices, f, indent=1)
    os.replace(tmp, path)
    print(f"wrote data/prices.json: filled {len(filled)} tickers with Massive closes for {latest}")
    print(f"done. Massive calls this run: {calls}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
