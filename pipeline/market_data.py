"""Daily history in Yahoo v8 chart shape, from sources that work on cloud hosts.

Yahoo rate-limits datacenter IPs (cloud hosts get 429 on every call), so the chart
callers (prices.py, tech.py, macro.py) go through daily_chart() instead:

  1. CHART_CACHE file, if set (unchanged behaviour for replays)
  2. Tiingo end-of-day prices (needs TIINGO_API_KEY), kept in a local price store
     (price_store.json, persisted to Postgres by job.py) so daily runs stay inside
     the free plan's 50 requests/hour: one bulk IEX call appends the latest bar for
     every stored symbol, and a few symbols per run get re-pulled from the official
     EOD feed (which also backfills new symbols).
  3. Yahoo, one quick attempt — still works from residential IPs

CBOE's free delayed-quote JSON closed in Dec 2026 (cdn-api.cboe.com answers 403 to
everyone); _cboe() is kept for winner.py but is no longer in the chain.

Symbols keep their Yahoo spelling everywhere downstream; PROXY maps the index,
futures, FX and crypto symbols CBOE doesn't carry to the ETF that tracks them
(macro.py / factors.py labels say so). FRED was tried and stalls scripted clients.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
CBOE_HIST = "https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/{s}.json"
CBOE_QUOTE = "https://cdn.cboe.com/api/global/delayed_quotes/quotes/{s}.json"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?range={rng}&interval=1d"

CBOE_INDEX = {"^GSPC": "_SPX", "^VIX": "_VIX", "^RUT": "_RUT"}
PROXY = {"^NDX": "QQQ", "CL=F": "USO", "BTC-USD": "IBIT", "GC=F": "GLD", "HG=F": "CPER", "DX-Y.NYB": "UUP"}
# Tiingo carries no indices: trade the tracking ETF instead (labels in macro.py say so).
TIINGO_PROXY = {**PROXY, "^GSPC": "SPY", "^RUT": "IWM", "^VIX": "VIXY"}

TIINGO_KEY = os.environ.get("TIINGO_API_KEY", "").strip()
TIINGO_EOD = "https://api.tiingo.com/tiingo/daily/{s}/prices?startDate={start}&token={k}"
TIINGO_IEX = "https://api.tiingo.com/iex/?tickers={syms}&token={k}"
STORE_PATH = os.environ.get("PRICE_STORE", "price_store.json")
HOUR_CAP = int(os.environ.get("TIINGO_HOURLY", "45"))  # free plan: 50/hour, keep headroom
REFRESH_PER_RUN = int(os.environ.get("TIINGO_REFRESH", "15"))  # official-EOD re-pulls of IEX-patched symbols
# Waiting for the next hourly window is fine on Actions (first backfill); locally, fail fast.
WAIT_OK = os.environ.get("TIINGO_WAIT", "") == "1"

# CBOE 429s after ~50 back-to-back calls: space calls out and back off hard on 429.
MIN_GAP = float(os.environ.get("CBOE_MIN_GAP", "0.6"))
BACKOFF = (20, 45, 90)
# prices.py, tech.py and macro.py want the same histories; fetch each once per day.
DAY_CACHE = os.environ.get("MD_CACHE_DIR", ".md_cache")
_last_call = [0.0]

_CACHE_PATH = os.environ.get("CHART_CACHE")
_CACHE = json.load(open(_CACHE_PATH)) if _CACHE_PATH and os.path.exists(_CACHE_PATH) else None
SOURCES: dict[str, str] = {}  # symbol -> source actually used, for logging/provenance


def _get(url: str, timeout: int = 40, tries: int = 4) -> bytes:
    last = None
    for i in range(tries):
        wait = MIN_GAP - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (403, 404):
                raise
            delay = BACKOFF[min(i, len(BACKOFF) - 1)] if e.code == 429 else 3 * (i + 1)
        except Exception as e:  # timeouts, resets
            last = e
            delay = 3 * (i + 1)
        if i < tries - 1:
            print(f"  retry in {delay}s: {str(last)[:60]}  {url.split('?')[0][-60:]}", flush=True)
            time.sleep(delay)
    raise last


def _day_cache(sym: str, rng: str) -> str:
    safe = "".join(ch if ch.isalnum() else "_" for ch in sym)
    return os.path.join(DAY_CACHE, f"{dt.date.today().isoformat()}_{safe}_{rng}.json")


def _epoch(day: str) -> int:
    # 20:00 UTC ~ US close, so utcfromtimestamp() downstream lands on the same date
    return int(dt.datetime.strptime(day, "%Y-%m-%d").replace(hour=20, tzinfo=dt.timezone.utc).timestamp())


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _shape(sym: str, rows: list[tuple], rng_days: int, name: str | None = None) -> dict:
    """rows: [(YYYY-MM-DD, close, high, low, volume)] ascending -> Yahoo chart result."""
    cut = (dt.date.today() - dt.timedelta(days=rng_days)).isoformat()
    rows = [r for r in rows if r[0] >= cut and r[1] is not None]
    if not rows:
        raise ValueError(f"{sym}: no rows in range")
    closes = [r[1] for r in rows]
    yr = (dt.date.today() - dt.timedelta(days=365)).isoformat()
    y = [r for r in rows if r[0] >= yr] or rows
    return {
        "meta": {
            "symbol": sym, "currency": "USD", "longName": name,
            "regularMarketPrice": closes[-1], "regularMarketTime": _epoch(rows[-1][0]),
            "fiftyTwoWeekHigh": max((r[2] if r[2] is not None else r[1]) for r in y),
            "fiftyTwoWeekLow": min((r[3] if r[3] is not None else r[1]) for r in y),
            "chartPreviousClose": closes[-2] if len(closes) > 1 else None,
        },
        "timestamp": [_epoch(r[0]) for r in rows],
        "indicators": {"quote": [{"close": closes, "volume": [r[4] for r in rows]}]},
    }


def _cboe(sym: str, rng_days: int) -> dict:
    s = CBOE_INDEX.get(sym, PROXY.get(sym, sym)).replace(".", "/")
    data = json.loads(_get(CBOE_HIST.format(s=s))).get("data") or []
    rows = [(d["date"], _num(d.get("close")), _num(d.get("high")), _num(d.get("low")), _num(d.get("volume")))
            for d in data]
    rows = [r for r in rows if r[1]]
    # The history file lags a session; the quote carries the latest close.
    try:
        q = json.loads(_get(CBOE_QUOTE.format(s=s))).get("data") or {}
        day = (q.get("last_trade_time") or "")[:10]
        px = _num(q.get("close")) or _num(q.get("current_price"))
        if day and px and rows and day > rows[-1][0]:
            rows.append((day, px, _num(q.get("high")), _num(q.get("low")), _num(q.get("volume"))))
    except Exception:
        pass
    return _shape(sym, rows, rng_days)


# ---------------------------------------------------------------- Tiingo + price store
_store: dict | None = None


def _load_store() -> dict:
    global _store
    if _store is None:
        try:
            _store = json.load(open(STORE_PATH))
        except (OSError, ValueError):
            _store = {}
        _store.setdefault("syms", {})
        _store.setdefault("calls", [])
    return _store


def _save_store() -> None:
    tmp = STORE_PATH + ".tmp"
    json.dump(_store, open(tmp, "w"))
    os.replace(tmp, STORE_PATH)


def target_day(now: dt.datetime | None = None) -> str:
    """Latest US session whose close should be published: today after ~18:00 ET, else the
    previous weekday. Holidays just mean the newest bar is older; see 'chk' below."""
    now = now or dt.datetime.now(dt.timezone.utc)
    et = now - dt.timedelta(hours=5)  # EST; in EDT this is an hour early, which is harmless
    d = et.date() if et.hour >= 18 else et.date() - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def _tiingo_get(url: str):
    """One Tiingo call, under the hourly cap shared by every process via the store."""
    st = _load_store()
    now = time.time()
    st["calls"] = [t for t in st["calls"] if now - t < 3600]
    if len(st["calls"]) >= HOUR_CAP:
        wait = 3600 - (now - min(st["calls"])) + 5
        if not WAIT_OK:
            raise RuntimeError(f"tiingo hourly budget used ({len(st['calls'])}/{HOUR_CAP})")
        print(f"  tiingo: hourly budget used, waiting {wait/60:.0f} min", flush=True)
        time.sleep(wait)
        st["calls"] = [t for t in st["calls"] if time.time() - t < 3600]
    st["calls"].append(time.time())
    _save_store()
    req = urllib.request.Request(url, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # don't leak the token into logs
        raise RuntimeError(f"tiingo HTTP {e.code}") from None


def _iex_patch(day: str) -> None:
    """One bulk call: append the latest IEX bar to every stored symbol behind `day`."""
    st = _load_store()
    if st.get("iex_day") == dt.date.today().isoformat():
        return
    st["iex_day"] = dt.date.today().isoformat()
    behind = sorted(t for t, v in st["syms"].items() if v["rows"] and v["rows"][-1][0] < day)
    if not behind:
        _save_store(); return
    try:
        quotes = _tiingo_get(TIINGO_IEX.format(syms=",".join(behind), k=TIINGO_KEY))
    except Exception as e:
        print(f"  tiingo iex batch failed: {e}", flush=True); _save_store(); return
    n = 0
    for q in quotes or []:
        t = (q.get("ticker") or "").upper()
        rec = st["syms"].get(t)
        px = _num(q.get("tngoLast")) or _num(q.get("last"))
        qd = (q.get("timestamp") or "")[:10]
        if not rec or not px or not qd or qd <= rec["rows"][-1][0]:
            continue
        # IEX volume is one venue's, not consolidated: leave it blank until the EOD re-pull.
        rec["rows"].append([qd, px, _num(q.get("high")), _num(q.get("low")), None])
        rec["iex"] = True
        n += 1
    print(f"  tiingo iex batch: {n}/{len(behind)} symbols patched to {day}", flush=True)
    _save_store()


def _tiingo_eod(t: str, start: str) -> list:
    data = _tiingo_get(TIINGO_EOD.format(s=t.lower(), start=start, k=TIINGO_KEY))
    # adjusted series: splits/dividends are back-applied, like CBOE's split-adjusted history
    return [[d["date"][:10], _num(d.get("adjClose")), _num(d.get("adjHigh")), _num(d.get("adjLow")),
             _num(d.get("adjVolume"))] for d in data or [] if _num(d.get("adjClose"))]


def _tiingo(sym: str, rng_days: int) -> dict:
    t = TIINGO_PROXY.get(sym, sym).replace(".", "-").upper()
    st = _load_store()
    day, today = target_day(), dt.date.today().isoformat()
    rec = st["syms"].get(t)
    fresh = lambda r: r and r["rows"] and (r["rows"][-1][0] >= day or r.get("chk") == today)
    if rec and not fresh(rec):
        _iex_patch(day)
    want_start = (dt.date.today() - dt.timedelta(days=max(rng_days, 730) + 7)).isoformat()
    have_from = (dt.date.fromisoformat(want_start) + dt.timedelta(days=10)).isoformat()  # weekends/holidays
    need_full = not rec or not rec["rows"] or rec["rows"][0][0] > have_from
    refreshed = st.setdefault("refreshed", {}).get(today, 0)
    need_eod = need_full or not fresh(rec) or (rec.get("iex") and refreshed < REFRESH_PER_RUN)
    if need_eod:
        try:
            if need_full:
                start, base = want_start, []
            else:
                # from the first IEX-patched bar (no volume), so official closes replace them
                patched = [r[0] for r in rec["rows"] if r[4] is None]
                start, base = (min(patched) if patched else rec["rows"][-1][0]), rec["rows"]
                if rec.get("iex") and fresh(rec):
                    st["refreshed"] = {today: refreshed + 1}
            by = {r[0]: r for r in base}
            by.update({r[0]: r for r in _tiingo_eod(t, start)})
            rows = sorted(by.values())
            rec = st["syms"][t] = {"rows": rows, "chk": today, "iex": any(r[4] is None for r in rows[-30:])}
            _save_store()
        except Exception as e:
            if not rec or not rec["rows"]:
                raise
            print(f"  tiingo {t}: EOD pull failed ({e}); using stored rows to {rec['rows'][-1][0]}", flush=True)
    return _shape(sym, [tuple(r) for r in rec["rows"]], rng_days)


def _yahoo(sym: str, rng: str) -> dict:
    return json.loads(_get(YAHOO.format(s=sym, rng=rng), timeout=20, tries=1))["chart"]["result"][0]


def daily_chart(sym: str, rng: str = "2y") -> dict:
    """Yahoo-v8-shaped chart result for sym. Raises if every source fails."""
    if _CACHE and sym in _CACHE and _CACHE[sym].get("timestamp"):
        SOURCES[sym] = "cache"
        return _CACHE[sym]
    cached = _day_cache(sym, rng)
    if os.path.exists(cached):
        blob = json.load(open(cached))
        SOURCES[sym] = blob["source"]
        return blob["chart"]
    rng_days = int(rng[:-1]) * 365 if rng.endswith("y") else int(rng[:-2]) * 31 if rng.endswith("mo") else 730
    chain = [("yahoo", lambda: _yahoo(sym, rng))]
    if TIINGO_KEY:
        chain.insert(0, ("tiingo", lambda: _tiingo(sym, rng_days)))
    errors = []
    for name, fn in chain:
        try:
            out = fn()
            SOURCES[sym] = f"tiingo:{TIINGO_PROXY[sym]}" if name == "tiingo" and sym in TIINGO_PROXY else name
            os.makedirs(DAY_CACHE, exist_ok=True)
            json.dump({"source": SOURCES[sym], "chart": out}, open(cached, "w"))
            return out
        except Exception as e:
            errors.append(f"{name}: {str(e)[:60]}")
    raise RuntimeError(f"{sym}: all sources failed ({'; '.join(errors)})")


def cboe_json(url: str) -> dict:
    """Any CBOE delayed-quotes JSON, sharing the pacing/backoff above (options chains)."""
    return json.loads(_get(url, timeout=60))


def cboe_quote(sym: str) -> dict:
    """Latest CBOE delayed quote (current_price, close, iv30, ...)."""
    return json.loads(_get(CBOE_QUOTE.format(s=sym.replace(".", "/")), tries=2)).get("data") or {}
