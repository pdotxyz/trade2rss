# /// script
# requires-python = ">=3.10"
# dependencies = ["websocket-client", "numpy"]
# ///
"""Fetch daily trade data for symbols.txt and write an RSS feed to docs/trade.xml."""
import csv
import html
import io
import json
import os
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from websocket import create_connection

from pca_ri import pca_ri

EASTERN = ZoneInfo("America/New_York")
FEED = Path("docs/trade.xml")
CONGRESS_FEED = Path("docs/congress.xml")
NEWS_FEED = Path("docs/news.xml")
ALERTS_FEED = Path("docs/alerts.xml")
MAX_ITEMS = 30
NO_VOLUME_TYPES = {"index", "spread", "forex", "economic"}


# ---------- data sources: each returns (bars, type); bar = [t, o, h, l, c, v] ----------

def tv_bars(symbol, n=400, tf="1D"):
    """Bars from TradingView's public chart websocket (no login)."""
    def msg(f, p):
        s = json.dumps({"m": f, "p": p})
        return f"~m~{len(s)}~m~{s}"

    ws = create_connection("wss://data.tradingview.com/socket.io/websocket",
                           header={"Origin": "https://www.tradingview.com"}, timeout=10)
    cs = "cs_" + "".join(random.choices(string.ascii_lowercase, k=12))
    ws.send(msg("set_auth_token", ["unauthorized_user_token"]))
    ws.send(msg("chart_create_session", [cs, ""]))
    ws.send(msg("resolve_symbol", [cs, "sym1", "=" + json.dumps({"symbol": symbol, "adjustment": "splits"})]))
    ws.send(msg("create_series", [cs, "ser1", "s1", "sym1", tf, n]))
    buf, start = "", time.time()
    try:
        while time.time() - start < 20:
            r = ws.recv()
            if re.match(r"~m~\d+~m~~h~", r):  # heartbeat
                ws.send(r)
                continue
            buf += r
            if any(k in r for k in ("series_completed", "symbol_error", "series_error", "critical_error")):
                break
    finally:
        ws.close()
    m = re.search(r'"s":\[(.*?)\],"ns"', buf)
    if not m:
        raise RuntimeError("no data from TradingView")
    bars = [x["v"] for x in json.loads("[" + m.group(1) + "]")]
    t = re.search(r'"symbol_resolved".*?"type":"(\w+)"', buf)
    return bars, (t.group(1) if t else "")


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "trade2rss/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def coinmetrics_mvrv():
    d = get_json("https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
                 "?assets=btc&metrics=CapMVRVCur&frequency=1d&page_size=400&paging_from=end")
    return [[datetime.fromisoformat(x["time"][:10]).timestamp(), None, None, None,
             float(x["CapMVRVCur"]), None] for x in d["data"]], "economic"


def cmc_altseason():
    end = int(time.time())
    d = get_json(f"https://api.coinmarketcap.com/data-api/v3/altcoin-season/chart?start={end - 400 * 86400}&end={end}")
    return [[int(p["timestamp"]), None, None, None, float(p["altcoinIndex"]), None]
            for p in d["data"]["points"]], "economic"


def et_noon(d):
    """Timestamp at noon US-Eastern of date d (keeps the day label unambiguous)."""
    return datetime(d.year, d.month, d.day, 12, tzinfo=EASTERN).timestamp()


def et_daily(hourly):
    """Aggregate hourly bars into US-Eastern calendar days; drop first and current (partial) days."""
    days = {}
    for b in hourly:
        d = datetime.fromtimestamp(b[0], EASTERN).date()
        v = b[5] if len(b) > 5 else 0
        if d not in days:
            days[d] = [b[1], b[2], b[3], b[4], v]
        else:
            x = days[d]
            x[1], x[2], x[3], x[4] = max(x[1], b[2]), min(x[2], b[3]), b[4], x[4] + v
    today = datetime.now(EASTERN).date()
    out = []
    for d in sorted(days)[1:]:
        if d >= today:
            continue
        out.append([et_noon(d), *days[d]])
    return out


HOURS = 24 * 300


def bitfinex_premium():
    """BITFINEX:BTCUSD - avg(BINANCE:BTCUSDT, COINBASE:BTCUSD), hourly closes -> US-Eastern days."""
    legs = [{b[0]: b[4] for b in tv_bars(s, n=HOURS, tf="60")[0]}
            for s in ("BITFINEX:BTCUSD", "BINANCE:BTCUSDT", "COINBASE:BTCUSD")]
    hourly = []
    for t in sorted(set(legs[0]) & set(legs[1]) & set(legs[2])):
        p = legs[0][t] - (legs[1][t] + legs[2][t]) / 2
        hourly.append([t, p, p, p, p])
    return et_daily(hourly), "spread"


def btc_vwap_prem():
    """(US-Eastern day close - that day's VWAP) / VWAP %, Binance BTC perp, hourly hlc3*volume."""
    days = {}
    for b in tv_bars("BINANCE:BTCUSDT.P", n=HOURS, tf="60")[0]:
        x = days.setdefault(datetime.fromtimestamp(b[0], EASTERN).date(), [0.0, 0.0, 0.0])
        x[0] += (b[2] + b[3] + b[4]) / 3 * b[5]
        x[1] += b[5]
        x[2] = b[4]
    today = datetime.now(EASTERN).date()
    bars = []
    for d in sorted(days)[1:]:
        if d < today and days[d][1]:
            p = pct(days[d][2], days[d][0] / days[d][1])
            bars.append([et_noon(d), p, p, p, p])
    return bars, "spread"


def okx_btc_cvd():
    """Daily net taker volume (buy - sell) in BTC, OKX BTC-USDT perp, UTC days; drops the current day."""
    d = get_json("https://www.okx.com/api/v5/rubik/stat/taker-volume-contract"
                 "?instId=BTC-USDT-SWAP&period=1D&unit=0&limit=100")["data"]
    now = time.time()
    bars = []
    for ts, sell, buy in reversed(d):  # API returns newest first
        t = int(ts) / 1000
        if t + 86400 <= now:
            x = float(buy) - float(sell)
            bars.append([t, x, x, x, x])
    return bars, "economic"


def binance_us_book(metric):
    """Snapshot from Binance.US BTCUSDT top-5 order book (same formulas as spread_orderbook_zscore_alert.py,
    except spread = ask - bid so it is positive)."""
    d = get_json("https://api.binance.us/api/v3/depth?symbol=BTCUSDT&limit=5")
    bids = [(float(p), float(q)) for p, q in d["bids"]]
    asks = [(float(p), float(q)) for p, q in d["asks"]]
    mid = (bids[0][0] + asks[0][0]) / 2
    bid_vol, ask_vol = sum(q for _, q in bids), sum(q for _, q in asks)
    vwap = sum(p * q for p, q in bids + asks) / (bid_vol + ask_vol)
    x = {"spread": (asks[0][0] - bids[0][0]) / mid * 100,
         "imbalance": (bid_vol - ask_vol) / (bid_vol + ask_vol),
         "vwap_prem": (mid - vwap) / vwap * 100}[metric]
    return [[time.time(), None, None, None, x]], "economic"


OKX_BTC_CONTRACT = 0.01  # BTC per BTC-USDT-SWAP contract (OKX ctVal)


def okx_btc_liq_24h():
    """Total BTC liquidated in the last 24h on OKX BTC-USDT perp (OKX only keeps ~24h of liquidations)."""
    base = "https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&instFamily=BTC-USDT&state=filled&limit=100"
    cutoff, after, total = (time.time() - 86400) * 1000, None, 0.0
    while True:
        d = get_json(base + (f"&after={after}" if after else ""))["data"]
        details = d[0]["details"] if d else []
        if not details:
            break
        for x in details:
            if int(x["ts"]) >= cutoff:
                total += float(x["sz"]) * OKX_BTC_CONTRACT
        after = details[-1]["ts"]
        if int(after) < cutoff:
            break
        time.sleep(0.2)
    return [[time.time(), None, None, None, total]], "economic"


def fetch(source):
    if source == "coinmetrics:btc_mvrv":
        return coinmetrics_mvrv()
    if source == "cmc:altseason":
        return cmc_altseason()
    if source == "calc:bitfinex_premium":
        return bitfinex_premium()
    if source == "calc:btc_vwap_prem":
        return btc_vwap_prem()
    if source == "okx:btc_cvd":
        return okx_btc_cvd()
    if source.startswith("binanceus:btc_"):
        return binance_us_book(source.removeprefix("binanceus:btc_"))
    if source == "okx:btc_liq_24h":
        return okx_btc_liq_24h()
    bars, typ = tv_bars(source)
    if bars[-1][0] % 86400 == 0 and typ not in ("economic", "fundamental"):
        # 24/7 market on UTC days -> rebuild on US-Eastern days
        bars = et_daily(tv_bars(source, n=HOURS, tf="60")[0])
    return bars, typ


# ---------- metrics ----------

def pct(a, b):
    return (a - b) / abs(b) * 100 if b else None


SPARK_POINTS = 12
SPARK_DAYS = 26  # sparkline covers the same window as MA26


def spark(xs):
    """Unicode block sparkline: sample SPARK_POINTS evenly, scale to own min/max, map to 8 levels."""
    n = len(xs)
    pts = [xs[round(i * (n - 1) / (SPARK_POINTS - 1))] for i in range(SPARK_POINTS)]
    lo, hi = min(pts), max(pts)
    return "".join("▁▂▃▄▅▆▇█"[int((v - lo) / (hi - lo or 1) * 7)] for v in pts)


def spark_flow(xs):
    """Two-row sparkline around zero for flows, one char per value (last SPARK_POINTS):
    inflows grow up from the midline, outflows hang down; 3 levels each side, scaled to the largest |flow|."""
    v = xs[-SPARK_POINTS:]
    m = max(abs(x) for x in v) or 1
    lvl = lambda x: min(2, int(abs(x) / m * 3))
    up = "".join("▁▄█"[lvl(x)] if x > 0 else " " for x in v)
    dn = "".join("▔▀█"[lvl(x)] if x < 0 else " " for x in v)
    return f"<span style='font-family:monospace;white-space:pre;line-height:1'>{up}\n{dn}</span>"


def row(bars, typ):
    closes = [b[4] for b in bars]
    _, o, h, l, c = bars[-1][:5]
    v = bars[-1][5] if len(bars[-1]) > 5 else None
    ma = lambda n: sum(closes[-n:]) / n if len(closes) >= n else None
    ma9, ma26 = ma(9), ma(26)
    nz = lambda x, b: b[4] if x is None else x
    pca = pca_ri([nz(b[1], b) for b in bars], [nz(b[2], b) for b in bars], [nz(b[3], b) for b in bars], closes,
                 [b[5] if len(b) > 5 and b[5] is not None else float("nan") for b in bars]) if len(bars) > 1 else None
    return {
        "Close": c,
        "%Change": pct(c, closes[-2]) if len(closes) > 1 else None,
        "Open": o, "High": h, "Low": l,
        "Volume(USD)": v * c if v and typ not in NO_VOLUME_TYPES else None,
        "vs MA9 %": pct(c, ma9) if ma9 else None,
        "vs MA26 %": pct(c, ma26) if ma26 else None,
        "PCA-RI": pca,
        "Trend": spark(closes[-SPARK_DAYS:]) if len(closes) > 1 else None,
    }


def fmt(key, x):
    if x is None:
        return "-"
    if isinstance(x, str):
        return x
    if key.endswith("%") or key == "%Change":
        return f"{x:+.2f}%"
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if abs(x) >= div:
            return f"{x / div:.2f}{suf}"
    if abs(x) >= 100:
        return f"{x:,.2f}"
    return f"{x:.4g}" if abs(x) >= 0.01 else f"{x:.6f}"


# ---------- symbols / rss ----------

def load_symbols(path="symbols.txt"):
    sections, cur = {}, "default"
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1]
            continue
        label, _, src = line.rpartition("=")
        sections.setdefault(cur, []).append((label.strip(), src.strip()))
    return sections


def build_html(results):
    all_cols = ["Close", "%Change", "Trend", "PCA-RI", "Open", "High", "Low", "Volume(USD)", "vs MA9 %", "vs MA26 %"]
    td = "border:1px solid #ccc;padding:3px 6px;"

    def cell(c, x):
        color = ""
        if "%" in c and isinstance(x, float):
            color = "color:#0a7d32;" if x > 0 else "color:#c62828;" if x < 0 else ""
        elif c == "PCA-RI" and x is not None:
            color = "color:#0a7d32;" if x < 25 else "color:#c62828;" if x > 75 else ""
        return f"<td style='{td}text-align:right;{color}'>{fmt(c, x)}</td>"

    out = []
    for section, rows in results.items():
        has_vol = any(r and r["Volume(USD)"] is not None for _, r in rows)
        cols = [c for c in all_cols if has_vol or c != "Volume(USD)"]
        out.append(f"<h3 style='font-family:Arial,sans-serif'>{html.escape(section)}</h3>"
                   "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>")
        out.append("<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in ["Name", *cols]) + "</tr>")
        for label, r in rows:
            cells = "".join(cell(c, r.get(c)) for c in cols) if r else f"<td style='{td}' colspan='{len(cols)}'>error</td>"
            out.append(f"<tr><td style='{td}'>{html.escape(label)}</td>{cells}</tr>")
        out.append("</table>")
    return "\n".join(out)


CONGRESS_URL = "https://www.kadoa.com/congress/data/trades.json"  # data behind kadoa.com/congress/trades
CONGRESS_STATE = Path("docs/congress_state.json")


def congress_delta(today):
    """New filings by Filed date: unseen trades filed on/after the latest Filed date of the previous run.
    First run: filed since Monday of the current week. Re-running the same day gives the same list."""
    rows = get_json(CONGRESS_URL)
    st = json.loads(CONGRESS_STATE.read_text()) if CONGRESS_STATE.exists() else None
    if st and st["day"] == today:  # same-day rerun: keep today's baseline
        base, since = set(st["base"]), st["base_since"]
    elif st:  # new day
        base, since = set(st["ids"]), st["max_filed"]
    else:  # first run: this week
        d = date.fromisoformat(today)
        base, since = set(), (d - timedelta(days=d.weekday())).isoformat()
    new = [r for r in rows if r["id"] not in base and (r["filing_date"] or "") >= since]
    new.sort(key=lambda r: (r["filing_date"] or "", r["transaction_date"] or ""), reverse=True)
    return new, congress_records(rows), {"day": today, "base": sorted(base), "base_since": since,
                 "ids": sorted(r["id"] for r in rows), "max_filed": max(r["filing_date"] or "" for r in rows)}


def congress_records(rows):
    """{filer_id: closed-trade record}. A sale closes the filer's oldest open buy of the same ticker (FIFO);
    return = buy-to-sale price change (from both trades' ret_since); PnL = return x the buy's amount range."""
    by, closed = {}, {}
    for r in sorted(rows, key=lambda r: r["transaction_date"] or ""):
        if r["ticker"] and r["ret_since"] is not None and r["transaction_date"]:
            by.setdefault((r["filer_id"], r["ticker"]), []).append(r)
    for (f, _), rs in by.items():
        buys = []
        for r in rs:
            side = r["transaction_type"] or ""
            if side.startswith("Purchase"):
                buys.append(r)
            elif side.startswith("Sale") and buys:
                b = buys.pop(0)
                ret = (1 + b["ret_since"] / 100) / (1 + r["ret_since"] / 100) - 1
                lo = b["amount_range_low"] or 0
                closed.setdefault(f, []).append((ret, lo, b["amount_range_high"] or lo))
    out = {}
    for f, x in closed.items():
        w = sum(c[0] > 0 for c in x)
        pnl = sorted((sum(c[0] * c[1] for c in x), sum(c[0] * c[2] for c in x)))
        out[f] = (f"{w}W {len(x) - w}L ({w / len(x) * 100:.0f}%), avg {sum(c[0] for c in x) / len(x) * 100:+.1f}%, "
                  f"PnL {money(pnl[0])} ~ {money(pnl[1])}")
    return out


CONGRESS_ROWS = 50  # max rows shown per item (a mass late filing can be thousands); watched filers always shown
CONGRESS_WATCH = {"John James", "Jared Moskowitz"}  # kadoa filer_name; marked ⭐ and listed first


def congress_html(trades, records):
    td = "border:1px solid #ccc;padding:2px 5px;"
    cols = ["Filer", "Ticker", "Asset", "Side", "Amount", "Traded", "Filed", "Lag", "vs SPY", "Record (closed)", "Source"]
    out = [f"<h3 style='font-family:Arial,sans-serif'>congress trades (new: {len(trades)}"
           f"{f', showing {CONGRESS_ROWS}' if len(trades) > CONGRESS_ROWS else ''})</h3>",
           "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>",
           "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in cols) + "</tr>"]
    watch = [r for r in trades if r["filer_name"] in CONGRESS_WATCH]
    for r in watch + [r for r in trades if r["filer_name"] not in CONGRESS_WATCH][:max(0, CONGRESS_ROWS - len(watch))]:
        if r["branch"] == "congress":
            who = f"{(r['chamber'] or '').title()} {r['party'] or ''}-{r['state'] or ''}"
        else:
            who = r["agency"] or r["branch"] or ""
        owner = f" ({r['owner']})" if r["owner"] not in (None, "Self") else ""
        side = r["transaction_type"] or ""
        color = "color:#0a7d32;" if side.startswith("Purchase") else "color:#c62828;" if side.startswith("Sale") else ""
        ex = r["excess_since"]
        vs = "-" if ex is None else f"{ex:+.1f}%"
        vs_color = "" if ex is None else "color:#0a7d32;" if ex > 0 else "color:#c62828;"
        src = f"<a href='{html.escape(r['doc_url'])}'>doc</a>" if r["doc_url"] else ""
        cells = [("⭐ " if r["filer_name"] in CONGRESS_WATCH else "") + html.escape(f"{r['filer_name']}{owner}, {who}"),
                 html.escape(r["ticker"] or "-"),
                 html.escape((r["asset_name"] or "")[:60]), f"<span style='{color}'>{html.escape(side)}</span>",
                 html.escape(r["amount_range_label"] or ""), r["transaction_date"] or "", r["filing_date"] or "",
                 f"{r['days_to_file']}d" if r["days_to_file"] is not None else "",
                 f"<span style='{vs_color}'>{vs}</span>", records.get(r["filer_id"], "-"), src]
        out.append("<tr>" + "".join(f"<td style='{td}{'' if i in (0, 2, 9) else 'white-space:nowrap;'}'>{c}</td>"
                                    for i, c in enumerate(cells)) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


# ---------- 13F filings (SEC EDGAR) ----------

F13_STATE = Path("docs/13f_state.json")
SEC_UA = f"trade2rss {os.environ.get('SEC_CONTACT', '')}".strip()  # SEC requires a contact email in the UA (SEC_CONTACT secret)
F13_FUNDS = {  # CIK -> label; Renaissance (1037389) left out: thousands of quant positions
    1510387: "Joel Greenblatt (Gotham)",
    1029160: "George Soros (Soros Fund Mgmt)",
    1603466: "Steve Cohen (Point72)",
    1536411: "Stan Druckenmiller (Duquesne)",
    1709323: "Li Lu (Himalaya)",
    1656456: "David Tepper (Appaloosa)",
    1036325: "Shelby/Chris Davis (Davis Advisers)",
    732905: "Tweedy, Browne",
    1649339: "Michael Burry (Scion)",
}
F13_ROWS = 15  # biggest changes shown per fund


def sec_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": SEC_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    time.sleep(0.2)  # SEC limit: 10 requests/s
    return data


def f13_holdings(cik, acc):
    """{(cusip, put/call): [issuer, class, shares, value $]} from a filing's information table."""
    d = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/"
    files = json.loads(sec_get(d + "index.json"))["directory"]["item"]
    name = next(f["name"] for f in files if f["name"].endswith(".xml") and f["name"] != "primary_doc.xml")
    out = {}
    for t in ET.fromstring(sec_get(d + name)).iter():
        if not t.tag.endswith("}infoTable"):
            continue
        g = {c.tag.split("}")[1]: (c.text or "").strip() for c in t.iter()}
        k = (g["cusip"], g.get("putCall", "").upper())
        h = out.setdefault(k, [g["nameOfIssuer"], g["titleOfClass"], 0, 0])
        h[2] += float(g["sshPrnamt"])
        h[3] += float(g["value"])
    prices = sorted(h[3] / h[2] for h in out.values() if h[2])
    if prices and prices[len(prices) // 2] < 0.5:  # some filers still report value in $ thousands
        for h in out.values():
            h[3] *= 1000
    return out


def f13_delta(today):
    """New 13F-HR filings since the previous run's day, each diffed against the fund's prior 13F-HR.
    A fund seen for the first time reports its latest filing. Re-running the same day gives the same list."""
    st = json.loads(F13_STATE.read_text()) if F13_STATE.exists() else {}
    base = st.get("base", {}) if st.get("day") == today else st.get("seen", {})
    seen, new = {}, []
    for cik, label in F13_FUNDS.items():
        r = json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json"))["filings"]["recent"]
        fs = [(r["accessionNumber"][i], r["filingDate"][i], r["reportDate"][i])
              for i, f in enumerate(r["form"]) if f == "13F-HR"]
        if not fs:
            continue
        seen[str(cik)] = fs[0][0]
        if base.get(str(cik)) != fs[0][0]:
            new.append((cik, label, fs[0], fs[1] if len(fs) > 1 else None))
    return new, {"day": today, "base": base, "seen": seen}


def cusip_tickers(cusips):
    """{cusip: ticker} via OpenFIGI (free, no key: 10 ids per request, 25 requests/min). Missing on failure."""
    out = {}
    for i in range(0, len(cusips), 10):
        chunk = cusips[i:i + 10]
        body = json.dumps([{"idType": "ID_CINS" if c[0].isalpha() else "ID_CUSIP", "idValue": c, "exchCode": "US"}
                           for c in chunk]).encode()  # CINS = CUSIP of a non-US issuer (starts with a letter)
        req = urllib.request.Request("https://api.openfigi.com/v3/mapping", data=body,
                                     headers={"Content-Type": "application/json", "User-Agent": "trade2rss/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.load(r)
        except Exception as e:
            print(f"FAIL: OpenFIGI tickers: {e}", file=sys.stderr)
            break
        out |= {c: r["data"][0]["ticker"] for c, r in zip(chunk, res) if r.get("data")}
        time.sleep(2.5)
    return out


def f13_html(new):
    td = "border:1px solid #ccc;padding:2px 5px;"
    cols = ["Action", "Ticker", "Issuer", "Class", "Shares", "Chg", "Value", "% port", "Flow"]
    out = [f"<h3 style='font-family:Arial,sans-serif'>13F filings (new: {len(new)})</h3>"]
    for cik, label, (acc, filed, period), prev in new:
        cur = f13_holdings(cik, acc)
        old = f13_holdings(cik, prev[0]) if prev else {}
        total = sum(h[3] for h in cur.values()) or 1
        rows = []
        for k in cur.keys() | old.keys():
            c, o = cur.get(k), old.get(k)
            sh, sh0 = (c[2] if c else 0), (o[2] if o else 0)
            if sh == sh0:
                continue
            price = c[3] / c[2] if c and c[2] else (o[3] / o[2] if o[2] else 0)
            act = "NEW" if not o else "EXIT" if not c else "ADD" if sh > sh0 else "TRIM"
            rows.append(((sh - sh0) * price, act, c or o, k[1], sh, sh0, k[0]))
        rows.sort(key=lambda x: -abs(x[0]))
        tickers = cusip_tickers(sorted({r[6] for r in rows[:F13_ROWS]}))
        link = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/"
        out.append(f"<p style='font-family:Arial,sans-serif;font-size:13px'><b>{html.escape(label)}</b> - "
                   f"period {period}, filed {filed}, {money(total).lstrip('+')}, {len(cur)} positions, "
                   f"{len(rows)} changed (top {min(len(rows), F13_ROWS)}) <a href='{link}'>filing</a></p>")
        out += ["<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>",
                "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in cols) + "</tr>"]
        for flow, act, h, pc, sh, sh0, cusip in rows[:F13_ROWS]:
            color = "color:#0a7d32;" if flow > 0 else "color:#c62828;"
            chg = "" if act in ("NEW", "EXIT") else f"{(sh - sh0) / sh0 * 100:+.0f}%"
            val = h[3] if act != "EXIT" else 0
            tk = f"${tickers[cusip]}" if cusip in tickers else ""
            cells = [f"<span style='{color}'>{act}</span>", html.escape(tk), html.escape(h[0]), html.escape(pc or h[1]),
                     f"{sh:,.0f}", chg, money(val).lstrip("+"), f"{val / total * 100:.1f}%",
                     f"<span style='{color}'>{money(flow)}</span>"]
            out.append("<tr>" + "".join(f"<td style='{td}white-space:nowrap;'>{c}</td>" for c in cells) + "</tr>")
        out.append("</table>")
    return "\n".join(out)


# ---------- 13F 红黑榜: breadth red/black list (SEC Form 13F Data Sets) ----------

BREADTH_FEED = Path("docs/13f.xml")
BREADTH_STATE = Path("docs/13f_rank_state.json")
F13_SETS_PAGE = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
BREADTH_TOP = 0.01  # red list = top 1% by net change in holders, black list = bottom 1%
BREADTH_HISTORY = 8  # past quarters shown per name
BREADTH_KEEP = 0.8  # history stores percentiles only in the top/bottom 20%
csv.field_size_limit(10**7)


def f13_datasets():
    """Data set zip URLs, oldest first (names like 01sep2026-30nov2026_form13f.zip; older naming ignored)."""
    page = sec_get(F13_SETS_PAGE).decode("utf-8", "replace")
    pat = r'href="(/files/[^"]*-(\d{2}[a-z]{3}\d{4})_form13f\.zip)"'
    urls = {"https://www.sec.gov" + u: datetime.strptime(end, "%d%b%Y") for u, end in re.findall(pat, page)}
    return sorted(urls, key=urls.get)


def tsv_rows(zf, name):
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, "utf-8", errors="replace"), delimiter="\t", quoting=csv.QUOTE_NONE)


def f13_dataset_holders(url):
    """(quarter, {cusip: set of filer CIKs}, {cusip: issuer}) for the quarter most 13F-HRs in the data set report on.
    Per filer: latest original/restatement + later NEW HOLDINGS amendments. Options, bonds (PRN), bad CUSIPs skipped."""
    zf = zipfile.ZipFile(io.BytesIO(sec_get(url)))
    subs = {r["ACCESSION_NUMBER"]: r for r in tsv_rows(zf, "SUBMISSION.tsv") if r["SUBMISSIONTYPE"] in ("13F-HR", "13F-HR/A")}
    period = Counter(r["PERIODOFREPORT"] for r in subs.values() if r["SUBMISSIONTYPE"] == "13F-HR").most_common(1)[0][0]
    amend = {r["ACCESSION_NUMBER"]: r["AMENDMENTTYPE"] for r in tsv_rows(zf, "COVERPAGE.tsv") if r["REPORTTYPE"] != "13F NOTICE"}
    groups = defaultdict(list)
    for acc, r in subs.items():
        if r["PERIODOFREPORT"] == period and acc in amend:
            groups[r["CIK"]].append((datetime.strptime(r["FILING_DATE"], "%d-%b-%Y"), acc, amend[acc] == "NEW HOLDINGS"))
    use = {}
    for cik, fs in groups.items():
        fs.sort()
        base = max((i for i, f in enumerate(fs) if not f[2]), default=0)  # last full report
        use |= {acc: int(cik) for _, acc, _ in fs[base:]}
    holders, names = defaultdict(set), {}
    for r in tsv_rows(zf, "INFOTABLE.tsv"):
        cik, c = use.get(r["ACCESSION_NUMBER"]), r["CUSIP"].strip().upper()
        if cik is None or r["PUTCALL"].strip() or r["SSHPRNAMTTYPE"] != "SH" or len(c) != 9:
            continue
        holders[c].add(cik)
        names.setdefault(c, r["NAMEOFISSUER"].strip())
    d = datetime.strptime(period, "%d-%b-%Y")
    return f"{d.year}Q{(d.month - 1) // 3 + 1}", holders, names


def breadth_rank(prev, cur):
    """({cusip: (holders prev, holders cur)}, {new cusip: old cusip}, {cusip: (share below, share above)}).
    A CUSIP change looks like one CUSIP losing most holders and another gaining them: merged when at least
    half of the new CUSIP's holders held the old one."""
    gain = [c for c in cur if len(cur[c]) >= 20 and len(prev.get(c, ())) < len(cur[c]) / 2]
    lose = [c for c in prev if len(prev[c]) >= 20 and len(cur.get(c, ())) < len(prev[c]) / 2]
    alias = {}
    for n in gain:
        o = max((o for o in lose if o not in alias.values()), key=lambda o: len(prev[o] & cur[n]), default=None)
        if o and len(prev[o] & cur[n]) >= len(cur[n]) / 2:
            alias[n] = o
    empty = set()
    counts = {c: (len(prev.get(c, empty) | prev.get(alias.get(c), empty)), len(cur.get(c, empty) | cur.get(alias.get(c), empty)))
              for c in cur.keys() | prev.keys() if c not in alias.values()}
    xs = sorted(b - a for a, b in counts.values())
    n = len(xs)
    pct = {c: (bisect_left(xs, b - a) / n, (n - bisect_right(xs, b - a)) / n) for c, (a, b) in counts.items()}
    return counts, alias, pct


def breadth_hist(state, quarter, cusip):
    """Stored signed percentile (+ top side, - bottom side) for a CUSIP, following CUSIP changes back."""
    for _ in range(3):
        v = state["quarters"].get(quarter, {}).get(cusip)
        if v is not None or cusip not in state["alias"]:
            return v
        cusip = state["alias"][cusip]


def price_stats(ticker, since):
    """(% since the last close on/before `since`, % YTD, % below all-time high) for the latest close; None where unavailable.
    TradingView daily bars, plus monthly bars for the all-time high (intraday high)."""
    try:
        bars = tv_bars(ticker, n=300)[0]
    except Exception:
        return None, None, None
    last = bars[-1][4]
    day = lambda b: datetime.fromtimestamp(b[0], EASTERN).date()
    base = [b[4] for b in bars if day(b) <= since]
    ytd = [b[4] for b in bars if day(b).year < day(bars[-1]).year]
    try:
        ath = max(b[2] for b in tv_bars(ticker, n=1000, tf="1M")[0])
    except Exception:
        ath = None
    return (pct(last, base[-1]) if base else None, pct(last, ytd[-1]) if ytd else None, pct(last, ath) if ath else None)


def breadth_html(quarter, counts, pct, names, filers, state, url):
    td = "border:1px solid #ccc;padding:2px 5px;white-space:nowrap;"
    past = [q for q in sorted(state["quarters"]) if q < quarter][-BREADTH_HISTORY:]
    red = sorted((c for c in counts if pct[c][0] >= 1 - BREADTH_TOP), key=lambda c: counts[c][0] - counts[c][1])
    black = sorted((c for c in counts if pct[c][1] >= 1 - BREADTH_TOP and counts[c][1]),  # 0 holders = gone (acquired, delisted)
                   key=lambda c: counts[c][1] - counts[c][0])
    tickers = cusip_tickers(red + black)
    if not tickers:
        raise RuntimeError("OpenFIGI returned no tickers")  # retry next run instead of publishing empty lists
    red, black = [c for c in red if c in tickers], [c for c in black if c in tickers]  # only tradable (US ticker)
    y, q = int(quarter[:4]), int(quarter[-1])
    qend = date(y, 3 * q, 31 if q in (1, 4) else 30)
    with ThreadPoolExecutor(8) as ex:
        px = dict(zip(red + black, ex.map(lambda c: price_stats(tickers[c], qend), red + black)))
    out = [f"<h3 style='font-family:Arial,sans-serif'>13F {quarter} 红黑榜</h3>",
           f"<p style='font-family:Arial,sans-serif;font-size:13px'>{filers:,} filers, {len(counts):,} CUSIPs. "
           f"Ranked by net change in institutional holders (holders this quarter - last quarter), top/bottom "
           f"{BREADTH_TOP:.0%}; only names with a US ticker, black list without names now held by no one. "
           f"History: top (green) / bottom (red) 1, 5, 10, 20% in past quarters.</p>"]
    for title, rows, side, color in (("红榜 / most new holders", red, 0, "#0a7d32"), ("黑榜 / most holders lost", black, 1, "#c62828")):
        out += [f"<h4 style='font-family:Arial,sans-serif'>{title} ({len(rows)})</h4>",
                "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>",
                "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{h}</th>" for h in
                ["Rank", "Ticker", "Issuer", "Holders", "Chg", f"Px since {qend:%m-%d}", "YTD", "vs ATH"] + [q[2:] for q in past]) + "</tr>"]
        for c in rows:
            a, b = counts[c]
            tk = html.escape(tickers[c])
            link = f"<a href='https://13fpulse.com/en/stock/{tk}/'>{tk}</a>"
            hist = []
            for q in past:
                v = breadth_hist(state, q, c)
                k = next((k for k in (1, 5, 10, 20) if v is not None and abs(v) >= 1 - k / 100), None)
                hist.append(f"<span style='color:{'#0a7d32' if v > 0 else '#c62828'}'>{k}</span>" if k else "")
            rank = round(pct[c][1 - side] * len(counts)) + 1  # ties share a rank; black list counts from the bottom
            cells = [rank, link, html.escape(names.get(c, "")[:32]), f"{a:,} → {b:,}",
                     f"<span style='color:{color}'>{b - a:+,}</span>",
                     ] + ["-" if x is None else f"<span style='color:{'#0a7d32' if x >= 0 else '#c62828'}'>{x:+.1f}%</span>"
                          for x in px[c]] + hist
            out.append("<tr>" + "".join(f"<td style='{td}'>{x}</td>" for x in cells) + "</tr>")
        out.append("</table>")
    out.append(f"<p style='font-family:Arial,sans-serif;font-size:12px'>Source: <a href='{url}'>SEC 13F data set</a> "
               f"(<a href='{F13_SETS_PAGE}'>all data sets</a>) · method like "
               f"<a href='https://13fpulse.com/en/methodology/'>13FPulse</a></p>")
    return "\n".join(out)


def breadth_delta():
    """(html, state) when SEC has published a 13F data set not yet ranked, else None.
    Rankings for the past BREADTH_HISTORY quarters are filled in on the first run (one ~100MB zip per quarter)."""
    state = json.loads(BREADTH_STATE.read_text()) if BREADTH_STATE.exists() else {"urls": {}, "quarters": {}, "alias": {}}
    urls = f13_datasets()[-(BREADTH_HISTORY + 2):]
    if urls[-1] in state["urls"]:
        return None
    start = min(i for i in range(1, len(urls)) if urls[i] not in state["urls"]) - 1
    prev = prev_names = None
    for u in urls[start:]:
        quarter, cur, names = f13_dataset_holders(u)
        print(f"13F 红黑榜: {quarter} <- {u}")
        if prev is not None:
            counts, alias, pct = breadth_rank(prev, cur)
            state["urls"][u] = quarter
            state["alias"] |= alias
            state["quarters"][quarter] = {c: round(p if p >= q else -q, 4) for c, (p, q) in pct.items()
                                          if max(p, q) >= BREADTH_KEEP}
        prev, prev_names = cur, names | {k: v for k, v in (prev_names or {}).items() if k not in names}
    keep = sorted(state["quarters"])[-(BREADTH_HISTORY + 1):]
    state["quarters"] = {q: state["quarters"][q] for q in keep}
    state["urls"] = {u: q for u, q in state["urls"].items() if q in keep}
    filers = len(set().union(*cur.values()))
    return breadth_html(quarter, counts, pct, prev_names, filers, state, urls[-1]), state


# ---------- insider cluster buys (Form 4) + new 13D filings (SEC EDGAR daily index) ----------

EDGAR_STATE = Path("docs/edgar_state.json")
CLUSTER_VALUE = 100_000  # total open-market buys by insiders (any number, may act together) in one company ...
CLUSTER_DAYS = 30  # ... filed within this many days
INSIDER_MIN = 10_000  # ignore smaller buys (plan/ESPP-style noise)
INSIDER_RECORD = Path("docs/insider_record.json")  # past buys per insider, written by insider_backtest.py
RECORD_MIN = 3  # fewer past buys than this = too few to judge
# whale marks: insiders putting real money in after a big drop (not a penny stock), or a known investor /
# a listed company taking a non-controlling 13D stake
WHALE_VALUE, WHALE_DROP, WHALE_PRICE = 250_000, 25, 1.0
WHALE_13D = ("muddy waters", "icahn", "elliott", "pershing square", "starboard", "trian", "valueact", "third point",
             "jana partners", "engaged capital", "ancora", "saba capital", "greenlight", "scion", "berkshire hathaway",
             "baupost", "corvex", "sachem head", "legion partners", "politan", "mantle ridge", "irenic", "impactive",
             "cevian", "land & buildings", "hindenburg", "kerrisdale", "citron")


def year_high(ticker):
    """(last close, % below 1-year high) from TradingView daily bars; (None, None) if unavailable."""
    try:
        bars = tv_bars(ticker, n=252)[0]
    except Exception:
        return None, None
    return bars[-1][4], pct(bars[-1][4], max(b[2] for b in bars))


def edgar_index(d):
    """[(form, path)] of Form 4 and initial 13D filings in EDGAR's daily index for date d, one per accession.
    None if the index isn't published (weekend, holiday, not yet)."""
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{(d.month - 1) // 3 + 1}/form.{d:%Y%m%d}.idx"
    try:
        txt = sec_get(url).decode("latin-1")
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):  # missing file = 403 on SEC's S3
            return None
        raise
    out = {}
    for m in re.finditer(r"^(4|SC 13D|SCHEDULE 13D) {2,}.*?(edgar/data/\S+\.txt)", txt, re.M):
        out.setdefault(m.group(2).rsplit("/", 1)[1], (m.group(1), m.group(2)))  # each filing is listed per party
    return list(out.values())


def form4_buy(path, filed):
    """Open-market purchases (code P) in one Form 4, summed; None if there are none."""
    t = sec_get("https://www.sec.gov/Archives/" + path).decode("utf-8", "replace")
    m = re.search(r"<XML>\s*(.*?)\s*</XML>", t, re.S)
    if not m:
        return None
    doc = ET.fromstring(m.group(1).encode())
    val, days = 0.0, []
    for tx in doc.iter("nonDerivativeTransaction"):
        if tx.findtext("transactionCoding/transactionCode") != "P":
            continue
        n = float(tx.findtext("transactionAmounts/transactionShares/value") or 0)
        val += n * float(tx.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
        days.append((tx.findtext("transactionDate/value") or "")[:10])
    if not days:
        return None
    own = doc.find("reportingOwner")
    rel = own.find("reportingOwnerRelationship")
    yes = lambda tag: (rel.findtext(tag) or "").strip().lower() in ("1", "true")
    role = (rel.findtext("officerTitle") or "").strip() or ("Director" if yes("isDirector") else
                                                             "10% owner" if yes("isTenPercentOwner") else "")
    return {"acc": path.rsplit("/", 1)[1][:-4], "filed": filed, "cik": doc.findtext("issuer/issuerCik").lstrip("0"),
            "ticker": (doc.findtext("issuer/issuerTradingSymbol") or "").strip(),
            "issuer": doc.findtext("issuer/issuerName"), "owner": own.findtext("reportingOwnerId/rptOwnerCik"),
            "name": own.findtext("reportingOwnerId/rptOwnerName"), "role": role, "value": val, "date": max(days)}


def sc13d(path, filed):
    t = sec_get("https://www.sec.gov/Archives/" + path).decode("utf-8", "replace")
    name = lambda part: re.search(part + r":.*?COMPANY CONFORMED NAME:\s*([^\n]+)", t, re.S).group(1).strip()
    pct = re.search(r"<percentOfClass>\s*([\d.]+)", t)
    return {"subject": name("SUBJECT COMPANY"), "by": name("FILED BY"), "filed": filed,
            "cik": re.search(r"SUBJECT COMPANY:.*?CENTRAL INDEX KEY:\s*(\d+)", t, re.S).group(1).lstrip("0"),
            "by_cik": re.search(r"FILED BY:.*?CENTRAL INDEX KEY:\s*(\d+)", t, re.S).group(1).lstrip("0"),
            "pct": pct.group(1) if pct else "", "path": path}


def edgar_delta(today):
    """Scans the daily indexes published since the previous run (first run: last 4 days, up to yesterday).
    Returns (new clusters, new 13Ds, state). Re-running the same day gives the same list."""
    st = json.loads(EDGAR_STATE.read_text()) if EDGAR_STATE.exists() else None
    base = (st["base"] if st["day"] == today else st["cur"]) if st else None
    d0 = date.fromisoformat(today)
    last = date.fromisoformat(base["last"]) if base else d0 - timedelta(days=5)
    new_buys, d13 = [], []
    d = last + timedelta(days=1)
    while d < d0:
        idx = edgar_index(d)
        if idx is not None:
            for form, path in idx:
                try:
                    if form == "4":
                        b = form4_buy(path, d.isoformat())
                        if b and b["value"] >= INSIDER_MIN and b["ticker"].upper() not in ("", "NONE", "N/A"):
                            new_buys.append(b)
                    else:
                        d13.append(sc13d(path, d.isoformat()))
                except Exception as e:
                    print(f"FAIL: EDGAR {path}: {e}", file=sys.stderr)
            last = d
        d += timedelta(days=1)
    cutoff = (d0 - timedelta(days=CLUSTER_DAYS)).isoformat()
    buys = [b for b in (base["buys"] if base else []) + new_buys if b["filed"] >= cutoff]
    fresh = {b["cik"] for b in new_buys}
    groups = {}
    for b in buys:
        groups.setdefault(b["cik"], []).append(b)
    # whales are remembered: an insider once in a whale group, or a 13D filer once marked, stays marked
    whales = dict(base.get("whales", {})) if base else {}  # insider owner CIK -> "name (ticker)"
    whales13 = dict(base.get("whales13d", {})) if base else {}  # 13D filer CIK -> name
    px = {}
    for c, g in groups.items():  # whole 30-day window, so older groups seed the list too
        if sum(b["value"] for b in g) >= WHALE_VALUE:
            px[c] = last_px, drop = year_high(g[0]["ticker"])
            if last_px is not None and last_px >= WHALE_PRICE and drop <= -WHALE_DROP:
                whales |= {b["owner"]: f"{b['name']} (${b['ticker']})" for b in g}
    clusters = [g for c, g in groups.items() if c in fresh and (sum(b["value"] for b in g) >= CLUSTER_VALUE
                                                                  or any(b["owner"] in whales for b in g))]
    clusters.sort(key=lambda g: -sum(b["value"] for b in g))
    for i, g in enumerate(clusters):  # copy g[0] so price/whale don't end up in the saved state
        clusters[i][0] = {**g[0], "px": px.get(g[0]["cik"]) or year_high(g[0]["ticker"]),
                          "whale": any(b["owner"] in whales for b in g)}
    if d13:
        tk = {str(v["cik_str"]): v["ticker"] for v in json.loads(sec_get("https://www.sec.gov/files/company_tickers.json")).values()}
        for r in d13:
            r["ticker"] = tk.get(r["cik"], "")
            by = r["by"].lower()
            pct_ = float(r["pct"]) if r["pct"] else 100
            r["whale"] = ("known investor" if any(w in by for w in WHALE_13D) else
                          "watched" if r["by_cik"] in whales13 else
                          "listed company" if r["by_cik"] in tk and pct_ < 20
                          and r["by"].split()[0].lower() != r["subject"].split()[0].lower() else "")
            if r["whale"]:
                whales13[r["by_cik"]] = r["by"]
    return clusters, d13, {"day": today, "base": base, "cur": {"last": last.isoformat(), "buys": buys,
                                                                "whales": whales, "whales13d": whales13}}


def insider_record(group, people):
    """One line per buyer with a past record: times up / buys, $-weighted return, $ bought."""
    out = []
    for o, name in {b["owner"].lstrip("0"): b["name"] for b in group}.items():
        if o in people:
            n, up, ret, usd, nopx = people[o]
            out.append(html.escape(name) + f": {up}/{n} 涨, 加权 {ret:+d}%, {money(usd).lstrip('+')}" +
                       (f", 另 {nopx} 次无股价" if nopx else "") + (" (样本少)" if n < RECORD_MIN else ""))
    return "<br>".join(out) or "-"


def edgar_html(clusters, d13):
    rec = json.loads(INSIDER_RECORD.read_text()) if INSIDER_RECORD.exists() else {"people": {}}
    td = "border:1px solid #ccc;padding:2px 5px;"
    table = "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>"
    head = lambda cols: "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in cols) + "</tr>"
    out = [f"<h3 style='font-family:Arial,sans-serif'>insider buys (total {money(CLUSTER_VALUE).lstrip('+')}+, "
           f"{CLUSTER_DAYS}d; new: {len(clusters)})</h3>",
           f"<p style='font-family:Arial,sans-serif;font-size:12px'>🐋 = includes a remembered whale insider (once bought "
           f"{money(WHALE_VALUE).lstrip('+')}+ total in a ${WHALE_PRICE:.0f}+ stock {WHALE_DROP}%+ below its 1y high)"
           + (f"<br>历史战绩 = 该买家 {rec['from']} 至 {rec['to']} 的买入, 申报 6 个月后股价是否上涨; 加权 = 按买入金额加权的平均收益"
              if rec["people"] else "") + "</p>", table,
           head(["Ticker", "Company", "Insiders", "Total", "vs 1y high", "Buyers", "历史战绩", "Last filed", "Source"])]
    for g in sorted(clusters, key=lambda g: not g[0].get("whale")):  # whales first, stable by total
        whale, (last, drop) = g[0].get("whale"), g[0].get("px", (None, None))  # only on g[0]: read before re-sorting
        g = sorted(g, key=lambda b: b["filed"], reverse=True)
        buyers = "<br>".join(html.escape(f"{b['name']}" + (f" ({b['role']})" if b["role"] else "")) +
                             f" {money(b['value']).lstrip('+')} {b['date']}" for b in g)
        link = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={g[0]['cik']}&type=4"
        cells = [("🐋 " if whale else "") + html.escape(g[0]["ticker"] and f"${g[0]['ticker']}"),
                 html.escape(g[0]["issuer"] or ""), str(len({b["owner"] for b in g})),
                 money(sum(b["value"] for b in g)).lstrip("+"), "-" if drop is None else f"{drop:+.0f}%", buyers, insider_record(g, rec["people"]),
                 g[0]["filed"], f"<a href='{html.escape(link)}'>Form 4</a>"]
        out.append("<tr>" + "".join(f"<td style='{td}{'' if i in (1, 5, 6) else 'white-space:nowrap;'}'>{c}</td>"
                                    for i, c in enumerate(cells)) + "</tr>")
    out += ["</table>", f"<h3 style='font-family:Arial,sans-serif'>new 13D filings (new: {len(d13)})</h3>", table,
            head(["Company", "Ticker", "Filed by", "% class", "Filed", "Source"])]
    for r in sorted(d13, key=lambda r: (bool(r.get("whale")), r["filed"]), reverse=True):  # whales first
        acc = r["path"].rsplit("/", 1)[1][:-4]
        link = f"https://www.sec.gov/Archives/edgar/data/{r['path'].split('/')[2]}/{acc.replace('-', '')}/"
        cells = [("🐋 " if r.get("whale") else "") + html.escape(r["subject"]),
                 html.escape(r["ticker"] and f"${r['ticker']}"),
                 html.escape(r["by"]) + (f" ({r['whale']})" if r.get("whale") else ""),
                 f"{r['pct']}%" if r["pct"] else "", r["filed"], f"<a href='{link}'>filing</a>"]
        out.append("<tr>" + "".join(f"<td style='{td}'>{c}</td>" for c in cells) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


# ---------- investor news (Google News RSS, translated to Chinese) ----------

NEWS_STATE = Path("docs/news_state.json")
NEWS_QUERIES = {  # investor -> (Google News query, word the headline must contain)
    "Jim Simons": ('"Jim Simons"', "Simons"),
    "Joel Greenblatt": ('"Joel Greenblatt"', "Greenblatt"),
    "Jim Rogers": ('"Jim Rogers" (investor OR commodities OR gold) -"Mister Rogers"', "Rogers"),
    "George Soros": ('"George Soros" (fund OR stake OR investor OR market)', "Soros"),
    "Rick Guerin": ('"Rick Guerin"', "Guerin"),
    "Julian Robertson": ('"Julian Robertson" (Tiger OR hedge)', "Robertson"),
    "Steve Cohen": ('"Steve Cohen" Point72', "Cohen"),
    "Stan Druckenmiller": ("Druckenmiller", "Druckenmiller"),
    "Peter Lynch": ('"Peter Lynch" (Fidelity OR Magellan)', "Lynch"),
    "Li Lu": ('"Li Lu" (Himalaya OR Buffett OR Munger)', "Li Lu"),
    "Michael Burry": ('"Michael Burry"', "Burry"),
    "David Tepper": ('"David Tepper" (Appaloosa OR stocks OR market)', "Tepper"),
    "Michael Steinhardt": ('"Michael Steinhardt" (investor OR hedge OR fund)', "Steinhardt"),
    "Shelby Davis": ('"Shelby Davis" OR "Davis Advisors"', "Davis"),
    "Stan Perlmeter": ('"Stan Perlmeter"', "Perlmeter"),
    "Bruce Kovner": ('"Bruce Kovner"', "Kovner"),
    "Tweedy, Browne": ('"Tweedy, Browne" OR "Tweedy Browne"', "Tweedy"),
    "Lou Simpson": ('"Lou Simpson" (GEICO OR investor OR Buffett)', "Simpson"),
    "Mark Minervini": ('"Mark Minervini" -"Trend Template" -ChartMill', "Minervini"),
}


def to_zh(text):
    url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode(
        {"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": text})
    return "".join(seg[0] for seg in get_json(url)[0])


def news_search(q):
    """[{title, link, src, pub}] for the last 7 days: Google News, falling back to Bing News when Google fails."""
    def get(url):
        time.sleep(1)  # Google News rate-limits bursts (HTTP 429)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "trade2rss/1.0"}), timeout=20) as r:
            return ET.fromstring(r.read()).findall("./channel/item")

    def pub(i):
        return datetime.strptime(i.findtext("pubDate"), "%a, %d %b %Y %H:%M:%S %Z").strftime("%Y-%m-%d")

    zh = re.search(r"[一-鿿]", q)  # Chinese query needs the Chinese edition
    loc = {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"} if zh else {"hl": "en-US", "gl": "US", "ceid": "US:en"}
    try:
        items = get("https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q + " when:7d", **loc}))
        out = []
        for i in items:
            src = i.findtext("source") or ""
            out.append({"title": i.findtext("title").removesuffix(" - " + src), "link": i.findtext("link"),
                        "src": src, "pub": pub(i)})
        return out
    except Exception as e:
        print(f"Google News failed ({e}), using Bing: {q}", file=sys.stderr)
    items = get("https://www.bing.com/news/search?" + urllib.parse.urlencode(
        {"q": q, "format": "rss", "qft": 'interval="8"'}))  # interval 8 = past week
    out = []
    for i in items:
        href = i.findtext("link")
        link = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("url", [href])[0]  # unwrap Bing click link
        src = next((c.text for c in i if c.tag.endswith("Source")), "") or ""
        out.append({"title": i.findtext("title"), "link": link, "src": src, "pub": pub(i)})
    return out


def gnews(queries, state_path, today):
    """One news headline per query (every one if the query's 3rd item is "all") from the last 7 days, never repeating one (same link or title) sent on an earlier day; "all" takes only today's and yesterday's.
    Headline must contain the query's word (every word, if a tuple). Re-running the same day gives the same picks.
    A query that fails on both Google and Bing is listed as failed; all failing raises."""
    st = json.loads(state_path.read_text()) if state_path.exists() else {}
    picks, empty, failed = [], [], 0
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    for name, (q, word, *mode) in queries.items():
        try:
            items = news_search(q)
        except Exception as e:
            print(f"FAIL: news search {name}: {e}", file=sys.stderr)
            empty.append(f"{name} (fetch failed)")
            failed += 1
            continue
        items = [i for i in items if st.get(i["link"], today) == today and st.get(i["title"], today) == today
                 and (mode != ["all"] or i["pub"] >= yesterday)  # "all": only new news, not older items Google surfaces late
                 and all(w.lower() in i["title"].lower() for w in ([word] if isinstance(word, str) else word))]
        if not items:
            empty.append(name)
            continue
        if mode == ["all"]:  # every unsent headline, newest first
            items.sort(key=lambda i: i["pub"], reverse=True)
        for it in items if mode == ["all"] else items[:1]:
            if {it["link"], it["title"]} & {x for p in picks for x in (p["link"], p["title"])}:
                continue  # Google lists one article under several links
            zh = "" if re.search(r"[一-鿿]", it["title"]) else to_zh(it["title"])  # already Chinese: no translation
            picks.append({"name": name, "zh": zh, **it})
    if failed == len(queries):
        raise RuntimeError("all news searches failed")
    cutoff = (date.fromisoformat(today) - timedelta(days=30)).isoformat()
    state = {k: v for k, v in st.items() if v >= cutoff} | {k: st.get(k, today) for p in picks for k in (p["link"], p["title"])}
    return picks, empty, state


ALERTS_STATE = Path("docs/alerts_state.json")
TOPIC_QUERIES = {  # topic -> (Google News query, word the headline must contain[, "all" = every headline])
    "CMBS": ("CMBS", "CMBS"),
    "Twilio": ("Twilio", "Twilio"),
    "Venice AI": ('"Venice AI" OR "Venice.ai"', "Venice"),
    "Kevin Durant": ('"Kevin Durant"', "Durant"),
    "Joel Embiid": ('"Joel Embiid"', "Embiid"),
    "杜兰特 (虎扑)": ("杜兰特 流言板 site:hupu.com", ("杜兰特", "[流言板]"), "all"),  # 流言板 = Hupu news, not forum posts
    "恩比德 (虎扑)": ("恩比德 流言板 site:hupu.com", ("恩比德", "[流言板]"), "all"),
}


def news_html(picks, empty, heading="investor news / 投资人新闻"):
    f = "font-family:Arial,sans-serif;"
    out = [f"<h3 style='{f}'>{heading} ({len(picks)})</h3>"]
    for p in picks:
        out.append(f"<p style='{f}font-size:13px;margin:0 0 10px'><b>{html.escape(p['name'])}</b> "
                   f"<span style='color:#888'>{p['pub']} · {html.escape(p['src'])}</span><br>"
                   f"<a href='{html.escape(p['link'])}'>{html.escape(p['title'])}</a><br>{html.escape(p['zh'])}</p>")
    if empty:
        out.append(f"<p style='{f}font-size:12px;color:#888'>no new news / 无新消息: {html.escape(', '.join(empty))}</p>")
    return "\n".join(out)


def write_feed(path, name, description, now):
    day = f"{path.stem}-" + now.strftime("%Y-%m-%d")
    guid = day + now.strftime("-%H%M")  # new guid per run so readers alert on reruns; one item per day kept
    old = []
    if path.exists():
        old = [i for i in ET.parse(path).getroot().iter("item") if not (i.findtext("guid") or "").startswith(day)]
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = f"trade2rss {name}"
    ET.SubElement(ch, "link").text = "https://github.com/"
    ET.SubElement(ch, "description").text = f"Daily {name}"
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(now)
    item = ET.SubElement(ch, "item")
    ET.SubElement(item, "title").text = f"{name.capitalize()} " + now.strftime("%Y-%m-%d")
    ET.SubElement(item, "guid", isPermaLink="false").text = guid
    ET.SubElement(item, "pubDate").text = format_datetime(now)
    ET.SubElement(item, "description").text = description
    ch.extend(old[:MAX_ITEMS - 1])
    path.parent.mkdir(exist_ok=True)
    ET.ElementTree(rss).write(path, encoding="utf-8", xml_declaration=True)


# ---------- FINRA (top of trade.xml) ----------

FINRA_SHORT = ["SPY", "QQQ"]
FINRA_DAYS = 26
FINRA_MARGIN_URL = "https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"


def finra_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def finra_short_day(d):
    """{symbol: short volume / total volume %} for one day, None if there is no file (holiday / not out yet)."""
    try:
        text = finra_get(f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d:%Y%m%d}.txt")
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise
    rows = (line.split("|") for line in text.splitlines())
    return {x[1]: float(x[2]) / float(x[4]) * 100 for x in rows if len(x) > 4 and x[1] in FINRA_SHORT}


def finra_short(today):
    """Table rows, latest trading day."""
    end = date.fromisoformat(today)
    days = [d for d in (end - timedelta(i) for i in range(45, -1, -1)) if d.weekday() < 5]
    with ThreadPoolExecutor(4) as ex:
        data = [(d, x) for d, x in zip(days, ex.map(finra_short_day, days)) if x][-FINRA_DAYS:]
    if len(data) < FINRA_DAYS:
        raise RuntimeError(f"only {len(data)} daily short volume files")
    asof, rows = data[-1][0].isoformat(), []
    for s in FINRA_SHORT:
        v = [x[s] for _, x in data]
        rows.append([f"{s} short volume ratio ({FINRA_DAYS} days)", asof, f"{v[-1]:.1f}%", f"{v[-1] - v[-2]:+.1f} pts",
                     f"{v[-1] - sum(v) / len(v):+.1f} pts", f"{min(v):.1f}% – {max(v):.1f}%", spark(v)])
    return rows


def finra_margin(today):
    """Table row, latest month."""
    text = re.sub(r"<[^>]+>", " ", finra_get(FINRA_MARGIN_URL))
    data = re.findall(r"\b([A-Z][a-z]{2}-\d\d)\s+([\d,]+)\s+[\d,]+\s+[\d,]+", text)[::-1]  # oldest first, $ millions
    if len(data) < 2:
        raise RuntimeError("margin debt table not found")
    asof, v = data[-1][0], [float(x.replace(",", "")) * 1e6 for _, x in data]
    return [[f"Margin debt ({len(v)} months)", asof, f"${fmt('', v[-1])}", f"{pct(v[-1], v[-2]):+.1f}%",
             f"{pct(v[-1], sum(v) / len(v)):+.1f}%", f"${fmt('', min(v))} – ${fmt('', max(v))}", spark(v)]]


def finra_html(today):
    rows = []
    for name, source in (("Margin debt", finra_margin), ("Short volume ratio", finra_short)):
        try:
            rows += source(today)
        except Exception as e:
            print(f"FAIL: FINRA {name}: {e}", file=sys.stderr)
            rows.append([name, "error", *["-"] * 5])
    td = "border:1px solid #ccc;padding:3px 6px;"
    out = ["<h3 style='font-family:Arial,sans-serif'>FINRA</h3>"
           "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>"
           "<tr style='background:#f0f0f0'>"
           + "".join(f"<th style='{td}'>{c}</th>" for c in ["Name", "As of", "Latest", "vs Prev", "vs Avg", "Low – High", "Trend"])
           + "</tr>"]
    for r in rows:
        out.append("<tr>" + "".join(f"<td style='{td}{'' if i == 0 else 'text-align:right;'}'>{html.escape(x)}</td>"
                                    for i, x in enumerate(r)) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


# ---------- ETF flows ----------

ETF_STATE = Path("docs/etf_flows_state.json")
EQUITY = "c05f85d35d1cd0be6ebb2af4be16e06a"  # TradingView scanner asset_class ids
CRYPTO = "1af0389838508d7016a9841eb6273962"
HYPE_ETFS = {"HYPG", "BHYP", "THYP"}
BIG_ETFS = ["VOO", "IVV", "SPY", "VTI", "QQQ"]


def scan_etfs():
    """All US ETFs from TradingView's screener: {symbol: [name, asset_class, aum, ytd_flow]}."""
    req = urllib.request.Request(
        "https://scanner.tradingview.com/america/scan", headers={"User-Agent": "trade2rss/1.0"},
        data=json.dumps({"filter": [{"left": "typespecs", "operation": "has", "right": ["etf"]}],
                         "columns": ["name", "asset_class", "aum", "fund_flows.YTD"], "range": [0, 20000]}).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return {x["s"]: [*x["d"][:3], None if x["d"][3] is None else round(x["d"][3])]  # whole USD keeps state small
                for x in json.load(r)["data"]}


def ytd_delta(now, base, syms):
    """Flow between two runs = change in YTD flow, summed over syms (None if no overlap)."""
    xs = [now[s] - base[s] for s in syms if now.get(s) is not None and base.get(s) is not None]
    return sum(xs) if xs else None


def flow_stats(vals, n_sum, n_avg):
    """vals oldest->newest (None = unknown). Returns last, prev, sum of n_sum, avg of n_avg, last/avg, streak."""
    v = [x for x in vals if x is not None]
    if not v:
        return [None] * 6
    s_sum = sum(v[-n_sum:]) if len(v) >= n_sum else None
    avg = sum(v[-n_avg:]) / n_avg if len(v) >= n_avg else None
    streak = 0
    for x in reversed(v):
        if x == 0 or (streak and (x > 0) != (streak > 0)):
            break
        streak += 1 if x > 0 else -1
    return [v[-1], v[-2] if len(v) > 1 else None, s_sum, avg,
            v[-1] / abs(avg) if avg else None, f"{streak:+d}" if streak else None]


def money(x):
    if x is None:
        return "-"
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= div:
            return f"{x / div:+,.2f}{suf}"
    return f"{x:+,.0f}"


def etf_flows(today):
    """Returns (html, new_state). Crypto: daily; US equity: weekly (Monday's run closes the previous week)."""
    st = json.loads(ETF_STATE.read_text()) if ETF_STATE.exists() else {}
    rerun = st.get("day") == today
    etfs = scan_etfs()
    ytd = {s: d[3] for s, d in etfs.items()}
    name = {s: d[0] for s, d in etfs.items()}
    aum = {s: d[2] for s, d in etfs.items()}
    crypto = [s for s, d in etfs.items() if d[1] == CRYPTO]
    hype = [s for s in crypto if name[s] in HYPE_ETFS]
    equity = [s for s, d in etfs.items() if d[1] == EQUITY]
    big = {name[s]: s for s in etfs if name[s] in BIG_ETFS}
    same_year = lambda d: d and d[:4] == today[:4]

    # crypto, daily: change in YTD flow since the previous run's snapshot
    cb = st.get("crypto_base") if rerun else st.get("crypto_now")
    daily = [e for e in st.get("daily", []) if e["day"] != today]
    if cb and same_year(cb["day"]):
        e = {"day": today, "HYPE": ytd_delta(ytd, cb["ytd"], hype), "Total": ytd_delta(ytd, cb["ytd"], crypto)}
        if e["HYPE"] or e["Total"]:  # skip runs with no new data (weekend / holiday)
            daily.append(e)
    crypto_now = {"day": today, "ytd": {s: ytd[s] for s in crypto}}

    # US equity, weekly: first run of a new ISO week closes the week since the previous week's base
    iso = lambda d: date.fromisoformat(d).isocalendar()[:2]
    wb = st.get("week_base")
    weekly, wf, wf_prev = st.get("weekly", []), st.get("week_flows", {}), st.get("week_flows_prev", {})
    new_week = not wb or wb["day"] == today or iso(wb["day"]) != iso(today)
    if new_week:
        base = st.get("week_prev_base") if wb and wb["day"] == today else wb
        if wb and wb["day"] != today:
            wf_prev = wf
        weekly, wf = [w for w in weekly if w["day"] != today], {}
        if base and same_year(base["day"]):
            wf = {s: ytd[s] - base["ytd"][s] for s in ytd
                  if ytd[s] is not None and base["ytd"].get(s) is not None}
            rows = {"Total all US ETFs": sum(wf.values()),
                    "Total US equity ETFs": sum(wf.get(s, 0) for s in equity),
                    **{n: wf.get(s) for n, s in big.items()}}
            weekly.append({"day": today, "from": base["day"], "rows": rows})
        wb_new, wpb = {"day": today, "ytd": ytd}, base
    else:
        wb_new, wpb = wb, st.get("week_prev_base")

    td = "border:1px solid #ccc;padding:3px 6px;"
    color = lambda x: "" if not isinstance(x, (int, float)) else "color:#0a7d32;" if x > 0 else "color:#c62828;" if x < 0 else ""

    def table(title, cols, rows):
        out = [f"<h3 style='font-family:Arial,sans-serif'>{html.escape(title)}</h3>"
               "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>",
               "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in cols) + "</tr>"]
        for r in rows:
            if isinstance(r, str):  # sub-heading row
                out.append(f"<tr><td style='{td}background:#fafafa' colspan='{len(cols)}'><b>{html.escape(r)}</b></td></tr>")
                continue
            cells = [f"<td style='{td}'>{html.escape(r[0])}</td>"]
            for x in r[1:]:
                txt = x if isinstance(x, str) else "-" if x is None else x[0] if isinstance(x, tuple) else money(x)
                c = color(x[1]) if isinstance(x, tuple) else color(x) if not isinstance(x, str) else \
                    color(int(x)) if x.lstrip("+-").isdigit() else ""
                cells.append(f"<td style='{td}text-align:right;{c}'>{txt}</td>")
            out.append("<tr>" + "".join(cells) + "</tr>")
        out.append("</table>")
        return "\n".join(out)

    ratio = lambda x: None if x is None else (f"{x:+.1f}x", x)
    trend = lambda vals: (lambda v: spark_flow(v) if len(v) > 1 else None)([x for x in vals if x is not None])
    pct_aum = lambda f, a: None if f is None or not a else (f"{f / a * 100:+.2f}%", f)

    crow = []
    for asset in ("BTC", "ETH"):
        usd = [b[4] for b in tv_bars(f"GLASSNODE:{asset}_TOTAL_USSPOTETFFLOWSUSD", n=60)[0] if b[4]]  # 0 = holiday
        coin = [b[4] for b in tv_bars(f"GLASSNODE:{asset}_TOTAL_USSPOTETFFLOWS", n=60)[0] if b[4]]
        last, prev, s5, a20, rt, stk = flow_stats(coin, 5, 20)  # comparisons in coin units
        c = lambda x: None if x is None else (f"{x:+,.0f} {asset}", x)
        crow.append([f"{asset} spot ETFs (Glassnode)", usd[-1], c(last), trend(coin), c(prev), c(s5), c(a20), ratio(rt), stk])
    for key, label in (("HYPE", "HYPE ETFs (HYPG+BHYP+THYP)"), ("Total", f"Total all US crypto ETFs ({len(crypto)})")):
        last, prev, s5, a20, rt, stk = flow_stats([e[key] for e in daily], 5, 20)
        crow.append([label, last, None, trend([e[key] for e in daily]), prev, s5, a20, ratio(rt), stk])
    out = [table("etf-flows crypto (daily, previous US trading day; HYPE / Total comparisons in USD)",
                 ["Name", "Net Flow (USD)", "Net Flow (coin)", "Trend", "Prev Day (coin)", "5D Sum (coin)", "20D Avg (coin)", "vs 20D Avg", "Streak (days)"],
                 crow)]

    wk = weekly[-1] if weekly else None
    erow = []
    for label in ["Total all US ETFs", "Total US equity ETFs", *BIG_ETFS]:
        last, prev, s4, a13, rt, stk = flow_stats([w["rows"].get(label) for w in weekly], 4, 13)
        if wk and wk["rows"].get(label) is None:
            last = None
        a = sum(aum[s] or 0 for s in etfs) if label.startswith("Total all") else \
            sum(aum[s] or 0 for s in equity) if label.startswith("Total") else aum.get(big.get(label))
        erow.append([label, last, trend([w["rows"].get(label) for w in weekly]), prev, s4, a13, ratio(rt), stk, a and (money(a).lstrip("+"), 0), pct_aum(last, a)])
    if wf:
        top = sorted(wf, key=wf.get)
        mover = lambda s: [name[s], wf[s], None, wf_prev.get(s), None, None, None, None,
                           aum[s] and (money(aum[s]).lstrip("+"), 0), pct_aum(wf[s], aum[s])]
        erow += ["Top 5 inflows", *[mover(s) for s in reversed(top[-5:])],
                 "Top 5 outflows", *[mover(s) for s in top[:5]]]
    period = f"{wk['from']} -> {wk['day']} runs" if wk else "builds after the first full week"
    cols = ["Name", "Week Flow", "Trend", "Prev Week", "4W Sum", "13W Avg", "vs 13W Avg", "Streak (wks)", "AUM", "Flow % AUM"]
    out.append(table(f"etf-flows US (weekly, {period})", cols, erow))

    new_state = {"day": today, "crypto_base": cb, "crypto_now": crypto_now, "daily": daily[-60:],
                 "week_base": wb_new, "week_prev_base": wpb, "weekly": weekly[-26:],
                 "week_flows": wf, "week_flows_prev": wf_prev}
    return "\n".join(out), new_state


# ---------- exchange net inflow ----------

CEX_TOP = 10  # exchanges shown, by assets


def cex_flows():
    """Exchange net inflow table (USD, all coins) from DefiLlama."""
    keys = ["currentTvl", "inflows_24h", "inflows_1w", "inflows_1m"]
    cexs = [x for x in get_json("https://api.llama.fi/cexs")["cexs"] if x.get("currentTvl")]
    top = sorted(cexs, key=lambda x: -x["currentTvl"])[:CEX_TOP]
    if not top:
        raise RuntimeError("no exchange data")
    rows = [[x["name"], *(x.get(k) for k in keys)] for x in top]
    rows.append([f"Total (top {len(top)})", *(None if None in c else sum(c) for c in list(zip(*rows))[1:])])
    td = "border:1px solid #ccc;padding:3px 6px;"

    def cell(x, text):
        color = "color:#0a7d32;" if x and x > 0 else "color:#c62828;" if x and x < 0 else ""
        return f"<td style='{td}text-align:right;{color}'>{text}</td>"

    out = ["<h3 style='font-family:Arial,sans-serif'>Exchange net inflow (USD, all coins)</h3>"
           "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px'>"
           "<tr style='background:#f0f0f0'>"
           + "".join(f"<th style='{td}'>{c}</th>" for c in ["Exchange", "Assets", "24h", "7D", "30D", "30D % of assets"]) + "</tr>"]
    for name, assets, *flows in rows:
        share = None if flows[-1] is None else flows[-1] / assets * 100
        out.append(f"<tr><td style='{td}'>{html.escape(name)}</td><td style='{td}text-align:right;'>${fmt('', assets)}</td>"
                   + "".join(cell(x, money(x)) for x in flows)
                   + cell(share, "-" if share is None else f"{share:+.1f}%") + "</tr>")
    out.append("</table>")
    return "\n".join(out)


# ---------- Hyperliquid whales ----------

WHALE_STATE = Path("docs/whale_state.json")
HL_API = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"  # unofficial, ~40MB
WHALE_TOP_N, WHALE_MIN_EQUITY = 20, 1_000_000  # top N by 30D PnL with equity >= this
WHALE_PINNED = {"0x7fdafde5cfb5465924316eced2d3715494c517d1": "BobbyBigSize"}  # always tracked
WHALE_DEXES = ["", "xyz"]  # main perps + xyz (stocks / commodities)
WHALE_CHANGE_PCT = 0.05  # position change shown if >= 5% of the whale's gross exposure


def hl_post(body):
    for i in range(4):
        try:
            req = urllib.request.Request(HL_API, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if i == 3:
                raise
            time.sleep(3 * (i + 1))


def hl_whale(addr, since_ms):
    eq, pos = 0.0, {}
    for dex in WHALE_DEXES:
        s = hl_post({"type": "clearinghouseState", "user": addr, "dex": dex})
        eq += float(s["marginSummary"]["accountValue"])
        for p in s["assetPositions"]:
            p = p["position"]
            pos[p["coin"]] = {"szi": float(p["szi"]), "val": float(p["positionValue"]),
                              "upnl": float(p["unrealizedPnl"]), "lev": p["leverage"]["value"]}
    fills = hl_post({"type": "userFillsByTime", "user": addr, "startTime": since_ms, "aggregateByTime": True})
    return eq, pos, fills


def win_days(hist):
    """(winning days, days with PnL) over 30D, from the cumulative PnL curve bucketed by US-Eastern day."""
    last = {}
    for t, v in hist:
        last[datetime.fromtimestamp(t / 1000, EASTERN).date()] = float(v)
    vals = [last[d] for d in sorted(last)]
    d = [b - a for a, b in zip(vals, vals[1:]) if b != a]
    return sum(x > 0 for x in d), len(d)


def whale_style(fills, holding):
    """Trading style from the last 24h of fills (one page, max 2000; same-time fills merged).
    MM = many coins, mostly maker, buys ~= sells; HFT = many coins otherwise; Algo = many fills, few coins."""
    if not fills:
        return "Holding" if holding else "Flat"
    v = lambda x: float(x["px"]) * float(x["sz"])
    tot = sum(v(x) for x in fills) or 1
    maker = sum(v(x) for x in fills if not x["crossed"]) / tot
    buy = sum(v(x) for x in fills if x["side"] == "B")
    if len(fills) >= 300 and len({x["coin"] for x in fills}) >= 30:
        style = "MM" if maker >= 0.6 and abs(2 * buy - tot) / tot < 0.15 else "HFT"
    else:
        style = "Algo" if len(fills) >= 300 else "Low-freq"
    return f"{style} (maker {maker:.0%})"


def hl_whales(today):
    """Returns (html, new_state). Diffs positions against the previous run's snapshot."""
    st = json.loads(WHALE_STATE.read_text()) if WHALE_STATE.exists() else {}
    base = st.get("base") if st.get("day") == today else st.get("now")  # rerun: diff vs the same base
    for i in range(3):  # ~40MB download, retry on dropped connections
        try:
            with urllib.request.urlopen(HL_LEADERBOARD, timeout=120) as r:
                rows = json.load(r)["leaderboardRows"]
            break
        except Exception:
            if i == 2:
                raise
            time.sleep(5)
    perf = lambda r, k: float(dict(r["windowPerformances"])[k]["pnl"])
    board = {r["ethAddress"].lower(): r for r in rows}
    ranked = sorted((r for r in rows if float(r["accountValue"]) >= WHALE_MIN_EQUITY), key=lambda r: -perf(r, "month"))
    # The leaderboard's 30D PnL counts free spot tokens (e.g. MAX airdrops) as profit, so re-rank the top
    # candidates by the official portfolio 30D PnL (what app.hyperliquid.xyz shows).
    cands = list(dict.fromkeys([r["ethAddress"].lower() for r in ranked[:WHALE_TOP_N * 3]] + list(WHALE_PINNED)))
    port = {}
    for a in cands:
        try:
            pf = dict(hl_post({"type": "portfolio", "user": a}))
            m = pf["month"]
            port[a] = (float(m["pnlHistory"][-1][1]), float(m["accountValueHistory"][-1][1]), win_days(m["pnlHistory"]),
                       float(pf["day"]["pnlHistory"][-1][1]))
        except Exception as e:
            print(f"FAIL: whale portfolio {a}: {e}")
    order = sorted((a for a in port if port[a][1] >= WHALE_MIN_EQUITY), key=lambda a: -port[a][0])
    rank = {a: i + 1 for i, a in enumerate(order)}
    addrs = list(dict.fromkeys(list(WHALE_PINNED) + order[:WHALE_TOP_N]))
    since = int(time.time() * 1000) - 86400000
    snap, rows_out, changes, agg, traded = {}, [], [], {}, {}
    for a in addrs:
        try:
            eq, pos, fills = hl_whale(a, since)
        except Exception as e:
            print(f"FAIL: whale {a}: {e}")
            continue
        b = board.get(a)
        name = WHALE_PINNED.get(a) or (b and b.get("displayName")) or a[:6] + ".." + a[-4:]
        snap[a] = {coin: [p["szi"], p["val"]] for coin, p in pos.items()}
        long_ = sum(p["val"] for p in pos.values() if p["szi"] > 0)
        short = sum(p["val"] for p in pos.values() if p["szi"] < 0)
        gross = long_ + short
        top = sorted(pos.items(), key=lambda kv: -kv[1]["val"])[:3]
        top_txt = ", ".join(f"{c} {'L' if p['szi'] > 0 else 'S'} {money(p['val']).lstrip('+')} ({money(p['upnl'])})" for c, p in top)
        prev = (base or {}).get("pos", {}).get(a)
        m30, eq, wd, d1 = port.get(a, (None, eq, (0, 0), None))  # portfolio equity = perps + spot, as on the app
        info = {"rank": rank.get(a), "m30": m30, "wd": wd, "lev": gross / eq if eq else None, "style": whale_style(fills, bool(pos))}
        rows_out.append({**info, "name": name, "addr": a, "eq": eq, "d1": d1, "net": long_ - short, "gross": gross,
                         "upnl": sum(p["upnl"] for p in pos.values()),
                         "dnet": None if prev is None else 0.0, "top": top_txt})
        for coin, p in pos.items():
            g = agg.setdefault(coin, [0.0, 0.0, 0, 0])
            if p["szi"] > 0:
                g[0] += p["val"]; g[2] += 1
            else:
                g[1] += p["val"]; g[3] += 1
        if prev is not None:  # position changes since the previous run
            pg = sum(v for _, v in prev.values()) or gross
            for coin in set(prev) | set(pos):
                s0, v0 = prev.get(coin, [0.0, 0.0])
                s1, v1 = (pos[coin]["szi"], pos[coin]["val"]) if coin in pos else (0.0, 0.0)
                side = lambda s: "long" if s > 0 else "short"
                if s0 == 0 and s1 != 0:
                    act, amt = f"Open {side(s1)}", v1
                elif s0 != 0 and s1 == 0:
                    act, amt = f"Close {side(s0)}", -v0
                elif (s0 > 0) != (s1 > 0):
                    act, amt = f"Flip {side(s0)} -> {side(s1)}", v1
                else:
                    px = v1 / abs(s1)  # value change at today's price, so price moves don't count as trades
                    amt = (abs(s1) - abs(s0)) * px
                    g = (abs(s1) / abs(s0) - 1) * 100
                    act = f"{'Add' if amt > 0 else 'Reduce'} {side(s1)} " + (f"{g:+.0f}%" if g < 1000 else f"(from {money(v0).lstrip('+')})")
                d = (s1 - s0) * (v1 / abs(s1) if s1 else v0 / abs(s0) if s0 else 0)  # size change x price: trades only
                rows_out[-1]["dnet"] += d
                traded[coin] = traded.get(coin, 0.0) + d
                if abs(amt) >= WHALE_CHANGE_PCT * max(pg, gross, 1):
                    changes.append([name, coin, act, amt, v1, pos[coin]["lev"] if coin in pos else None, info])
        time.sleep(0.5)

    td = "border:1px solid #ccc;padding:3px 6px;"
    f = "font-family:Arial,sans-serif;"
    color = lambda x: "" if not isinstance(x, (int, float)) else "color:#0a7d32;" if x > 0 else "color:#c62828;" if x < 0 else ""

    def table(title, cols, rows):
        out = [f"<h3 style='{f}'>{html.escape(title)}</h3>",
               f"<table style='border-collapse:collapse;{f}font-size:12px'>",
               "<tr style='background:#f0f0f0'>" + "".join(f"<th style='{td}'>{c}</th>" for c in cols) + "</tr>"]
        for r in rows:
            cells = []
            for i, x in enumerate(r):
                if isinstance(x, tuple):  # (html, number for color)
                    txt, c = x
                else:
                    txt, c = ("-" if x is None else html.escape(str(x))), None
                al = "" if i == 0 or isinstance(x, str) else "text-align:right;"
                cells.append(f"<td style='{td}{al}{color(c)}'>{txt}</td>")
            out.append("<tr>" + "".join(cells) + "</tr>")
        out.append("</table>")
        return "\n".join(out)

    m = lambda x: None if x is None else (money(x), x)
    u = lambda x: None if x is None else (money(x).lstrip("+"), None)
    link = lambda r: (f"<a href='https://www.coinglass.com/hyperliquid/{r['addr']}'>{html.escape(r['name'])}</a>", None)
    rows_out.sort(key=lambda r: -(r["m30"] or 0))
    rk = lambda r: f"#{r['rank']}" if r["rank"] else None
    wdt = lambda r: f"{r['wd'][0]}/{r['wd'][1]} ({r['wd'][0] / r['wd'][1]:.0%})" if r["wd"][1] else None
    out = [table(f"hyperliquid whales (top {WHALE_TOP_N} by 30D PnL, equity >= {money(WHALE_MIN_EQUITY).lstrip('+')}, + pinned)",
                 ["Trader", "Rank", "Style (24h fills)", "Equity", "24h PnL", "30D PnL", "Win Days 30D", "Net Exposure", "Net Traded vs Prev",
                  "Gross", "Account Lev (actual)", "Unrealized PnL", "Top Positions (size, uPnL)"],
                 [[link(r), rk(r), r["style"], u(r["eq"]), m(r["d1"]), m(r["m30"]), wdt(r), m(r["net"]), m(r["dnet"]),
                   u(r["gross"]), None if r["lev"] is None else f"{r['lev']:.1f}x", m(r["upnl"]), r["top"]] for r in rows_out])]
    if base is None:
        out.append(f"<p style='{f}font-size:12px;color:#888'>position changes: first run, baseline saved</p>")
    else:
        changes.sort(key=lambda c: -abs(c[3]))
        out.append(table(f"hyperliquid whale position changes (since {base['day']} run, >= {WHALE_CHANGE_PCT:.0%} of gross)",
                         ["Trader", "Style (24h fills)", "Rank", "30D PnL", "Win Days 30D", "Coin", "Action", "Change (USD)", "Position Now",
                          "Coin Lev (setting)", "Account Lev (actual)"],
                         [[c[0], c[6]["style"], rk(c[6]), m(c[6]["m30"]), wdt(c[6]), c[1], c[2], m(c[3]), u(c[4]) if c[4] else None,
                           f"{c[5]}x" if c[5] else None, f"{c[6]['lev']:.1f}x" if c[6]["lev"] else None] for c in changes]
                         or [["no material changes"] + [None] * 10]))
    lst = {a: [rank.get(a), r["name"]] for r in rows_out for a in [r["addr"]]}  # watchlist: addr -> [rank, name]
    if base is not None and "list" in base:
        lk = lambda a, nm: (f"<a href='https://www.coinglass.com/hyperliquid/{a}'>{html.escape(nm)}</a>", None)
        rows = [[lk(a, lst[a][1]), "New", f"#{lst[a][0]}" if lst[a][0] else None, None,
                 m(port[a][0]) if a in port else None, f"entered top {WHALE_TOP_N}"]
                for a in lst if a not in base["list"]]
        for a, (r0, nm) in base["list"].items():
            if a in lst:
                continue
            why = ("equity < " + money(WHALE_MIN_EQUITY).lstrip("+") if a in port and port[a][1] < WHALE_MIN_EQUITY
                   else f"rank fell to #{rank[a]}" if a in rank else f"out of leaderboard top {WHALE_TOP_N * 3}")
            rows.append([lk(a, nm), "Dropped", f"#{rank[a]}" if a in rank else None, f"#{r0}" if r0 else None,
                         m(port[a][0]) if a in port else None, why])
        out.append(table(f"hyperliquid whale list changes (since {base['day']} run)",
                         ["Trader", "Status", "Rank Now", "Rank Prev", "30D PnL", "Reason"],
                         rows or [["no list changes"] + [None] * 5]))
    top_coins = sorted(agg.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:10]
    prev_net = {}  # previous run's whale list, net per coin (at that run's prices)
    for ps in (base or {}).get("pos", {}).values():
        for coin, (sz, v) in ps.items():
            prev_net[coin] = prev_net.get(coin, 0.0) + (v if sz > 0 else -v)
    out.append(table("hyperliquid whales by coin (top 10 by gross; Net vs Prev includes list changes, Traded vs Prev = same whales' trades only)",
                     ["Coin", "Long", "Short", "Net", "Net vs Prev", "Traded vs Prev", "Whales L / S"],
                     [[c, u(g[0]), u(g[1]), m(g[0] - g[1]), m(g[0] - g[1] - prev_net.get(c, 0.0)) if base else None,
                       m(traded.get(c, 0.0)) if base else None, f"{g[2]} / {g[3]}"] for c, g in top_coins]))
    new_state = {"day": today, "base": base, "now": {"day": today, "pos": snap, "list": lst}}
    return "\n".join(out), new_state


def main():
    results, ok = {}, 0
    for section, items in load_symbols().items():
        results[section] = []
        for label, src in items:
            try:
                try:
                    data = fetch(src)
                except Exception:  # one retry for transient network errors
                    time.sleep(3)
                    data = fetch(src)
                r = row(*data)
                ok += 1
                print(f"ok: {label}")
            except Exception as e:
                r = None
                print(f"FAIL: {label} ({src}): {e}", file=sys.stderr)
            results[section].append((label, r))
    now = datetime.now(EASTERN)
    body, etf_state = build_html(results), None
    try:
        flows_html, etf_state = etf_flows(now.strftime("%Y-%m-%d"))
        body += "\n" + flows_html
    except Exception as e:
        print(f"FAIL: etf flows: {e}", file=sys.stderr)
    try:
        body += "\n" + cex_flows()
    except Exception as e:
        print(f"FAIL: exchange flows: {e}", file=sys.stderr)
    body = finra_html(now.strftime("%Y-%m-%d")) + "\n" + body
    whale_state = None
    try:
        whales_html, whale_state = hl_whales(now.strftime("%Y-%m-%d"))
        body += "\n" + whales_html
    except Exception as e:
        print(f"FAIL: hyperliquid whales: {e}", file=sys.stderr)
    write_feed(FEED, "trade report", body, now)
    if etf_state:
        ETF_STATE.write_text(json.dumps(etf_state))  # save only after the feed is written
    if whale_state:
        WHALE_STATE.write_text(json.dumps(whale_state))
    print(f"wrote {FEED}: {ok} symbols ok")
    parts, states, n_new = [], [], 0
    try:
        trades, records, congress_state = congress_delta(now.strftime("%Y-%m-%d"))
        parts.append(congress_html(trades, records))
        states.append((CONGRESS_STATE, congress_state))
        n_new += len(trades)
        print(f"congress: {len(trades)} new trades")
    except Exception as e:
        print(f"FAIL: congress trades: {e}", file=sys.stderr)
    try:
        filings, f13_state = f13_delta(now.strftime("%Y-%m-%d"))
        parts.append(f13_html(filings))
        states.append((F13_STATE, f13_state))
        n_new += len(filings)
        print(f"13F: {len(filings)} new filings")
    except Exception as e:
        print(f"FAIL: 13F filings: {e}", file=sys.stderr)
    try:
        clusters, d13, edgar_state = edgar_delta(now.strftime("%Y-%m-%d"))
        parts.append(edgar_html(clusters, d13))
        states.append((EDGAR_STATE, edgar_state))
        n_new += len(clusters) + len(d13)
        print(f"EDGAR: {len(clusters)} insider clusters, {len(d13)} new 13D")
    except Exception as e:
        print(f"FAIL: insider buys / 13D: {e}", file=sys.stderr)
    if parts and n_new:
        write_feed(CONGRESS_FEED, "congress trades, 13F, insider buys & 13D", "\n".join(parts), now)
        print(f"wrote {CONGRESS_FEED}")
    elif parts:
        print(f"skipped {CONGRESS_FEED}: nothing new")
    for path, state in states:  # save after the feed is written (or skipped: nothing new to lose)
        path.write_text(json.dumps(state))
    try:
        picks, empty, news_state = gnews(NEWS_QUERIES, NEWS_STATE, now.strftime("%Y-%m-%d"))
        write_feed(NEWS_FEED, "investor news", news_html(picks, empty), now)
        NEWS_STATE.write_text(json.dumps(news_state))  # save only after the feed is written
        print(f"wrote {NEWS_FEED}: {len(picks)} investors")
    except Exception as e:
        print(f"FAIL: investor news: {e}", file=sys.stderr)
    try:
        picks, empty, alerts_state = gnews(TOPIC_QUERIES, ALERTS_STATE, now.strftime("%Y-%m-%d"))
        write_feed(ALERTS_FEED, "topic news", news_html(picks, empty, "topic news / 主题新闻"), now)
        ALERTS_STATE.write_text(json.dumps(alerts_state))  # save only after the feed is written
        print(f"wrote {ALERTS_FEED}: {len(picks)} items")
    except Exception as e:
        print(f"FAIL: topic news: {e}", file=sys.stderr)
    try:
        b = breadth_delta()
        if b:
            write_feed(BREADTH_FEED, "13F 红黑榜", b[0], now)
            BREADTH_STATE.write_text(json.dumps(b[1]))  # save only after the feed is written
            print(f"wrote {BREADTH_FEED}")
        else:
            print("13F 红黑榜: no new SEC data set")
    except Exception as e:
        print(f"FAIL: 13F 红黑榜: {e}", file=sys.stderr)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
