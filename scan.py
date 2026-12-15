"""Index scans: value the top N constituents by market cap and rank by upside."""
from __future__ import annotations

import csv
import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

import valuation as V

log = logging.getLogger("npvbot.scan")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
CACHE_FILE = Path(__file__).with_name("universe_cache.json")
BASKETS_FILE = Path(__file__).with_name("baskets.json")


def baskets() -> dict:
    try:
        return json.loads(BASKETS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
UNIVERSE_TTL = 24 * 3600
WORKERS = 4
# Secondary share classes: keep one line per company
DROP_CLASSES = {"GOOG", "FOX", "NWS"}

INDEXES = {
    "sp": "S&P 500",
    "ndx": "Nasdaq-100",
}


# ---------------- Constituents ----------------

def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text())
    except Exception:
        return {}


def _save_cache(c: dict) -> None:
    CACHE_FILE.write_text(json.dumps(c))


def _sp500_symbols() -> list[str]:
    html = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                        headers={"User-Agent": UA}, timeout=30).text
    df = pd.read_html(io.StringIO(html), attrs={"id": "constituents"})[0]
    return [s.replace(".", "-") for s in df["Symbol"].astype(str)]


def _mcap(sym: str) -> float:
    try:
        return float(yf.Ticker(sym).fast_info["marketCap"] or 0)
    except Exception:
        return 0.0


def _sp500_top() -> list[tuple[str, float]]:
    syms = [s for s in _sp500_symbols() if s not in DROP_CLASSES]
    with ThreadPoolExecutor(16) as ex:
        caps = list(ex.map(_mcap, syms))
    return sorted(zip(syms, caps), key=lambda x: -x[1])


def _ndx_top() -> list[tuple[str, float]]:
    r = requests.get("https://api.nasdaq.com/api/quote/list-type/nasdaq100",
                     headers={"User-Agent": UA, "Accept": "application/json"}, timeout=30)
    rows = r.json()["data"]["data"]["rows"]
    out = []
    for row in rows:
        sym = row["symbol"].replace(".", "-")
        if sym in DROP_CLASSES:
            continue
        cap = float(str(row.get("marketCap") or "0").replace(",", "") or 0)
        out.append((sym, cap))
    return sorted(out, key=lambda x: -x[1])


def universe(index: str, n: int | None = 100) -> list[str]:
    """Top-n tickers by market cap. Cached on disk for 24h."""
    c = _load_cache()
    hit = c.get(index)
    if not hit or time.time() - hit["ts"] > UNIVERSE_TTL:
        ranked = _sp500_top() if index == "sp" else _ndx_top()
        hit = {"ts": time.time(), "tickers": [s for s, cap in ranked if cap > 0]}
        c[index] = hit
        _save_cache(c)
    return hit["tickers"] if n is None else hit["tickers"][:n]


# ---------------- Scan ----------------

@dataclass
class Row:
    ticker: str
    name: str
    price: float
    value: float | None
    value_sbc: float | None
    implied_g: float | None
    g: float
    off_high: float | None   # % below 52w high, positive number
    financial: bool
    error: str | None = None
    model: str = "fcf"       # "fcf" or "rev" (revenue model, FCF <= 0)

    @property
    def upside(self) -> float | None:
        return None if self.value is None else self.value / self.price - 1

    @property
    def upside_sbc(self) -> float | None:
        return None if self.value_sbc is None else self.value_sbc / self.price - 1


def _one(sym: str, opts: dict) -> Row:
    try:
        f = V.fetch(sym)
        d = V.run_dcf(f, **opts)
        rev = d.per_share is None and d.rev_per_share is not None
        return Row(sym, f.name, f.price, d.best, d.per_share_sbc,
                   d.rev_implied_g if rev else d.implied_g, d.rev_g if rev else d.g,
                   (1 - f.price / f.high_52w) if f.high_52w else None, f.financial,
                   model="rev" if rev else "fcf")
    except Exception as e:
        return Row(sym, sym, 0, None, None, None, 0, None, False,
                   error=str(e) if isinstance(e, V.DataError) else e.__class__.__name__)


def run_scan(tickers: list[str], opts: dict, progress=None) -> list[Row]:
    rows: list[Row] = []
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = [ex.submit(_one, t, opts) for t in tickers]
        for i, fut in enumerate(as_completed(futs), 1):
            rows.append(fut.result())
            if progress and (i % 10 == 0 or i == len(tickers)):
                progress(i, len(tickers))
    return rows


def rank(rows: list[Row], by_sbc: bool) -> tuple[list[Row], list[Row]]:
    """(ranked, unranked). Unranked = negative cash flow, financials, errors."""
    key = (lambda r: r.upside_sbc) if by_sbc else (lambda r: r.upside)
    ok = [r for r in rows if not r.error and not r.financial and key(r) is not None]
    rest = [r for r in rows if r not in ok]
    return sorted(ok, key=key, reverse=True), rest


# ---------------- Output ----------------

def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{x*100:+.0f}%"


def _n(x: float | None) -> str:
    if x is None:
        return "n/a"
    return f"{x:.0f}" if abs(x) >= 1000 else f"{x:.2f}"


def fmt_table(title: str, ranked: list[Row], rest: list[Row], by_sbc: bool, opts: dict,
              top: int = 25, bottom: int = 10) -> str:
    """Telegram HTML message. Fits under 4096 chars."""
    import html
    r = opts.get("r", V.DISCOUNT_RATE)
    tg = opts.get("tg", V.TERMINAL_GROWTH)
    g = opts.get("g")
    sort_lbl = "upside after stock comp" if by_sbc else "upside"
    growth = f"{g*100:.1f}%" if g is not None else "past growth (max 15%)"
    head = (f"<b>{html.escape(title)}: sorted by {sort_lbl}</b>\n"
            f"Discount rate {r*100:.1f}%. Growth: {growth}, slowing to {tg*100:.1f}%.\n"
            f"{len(ranked)} companies ranked.\n")

    def line(i: int, x: Row) -> str:
        val = x.value_sbc if by_sbc else x.value
        up = x.upside_sbc if by_sbc else x.upside
        alt = x.upside if by_sbc else x.upside_sbc
        tk = x.ticker + ("*" if x.model == "rev" and not by_sbc else "")
        return f"{i:>3} {tk:<6}{_n(x.price):>7}{_n(val):>8}{_p(up):>6}{_p(alt):>6}"

    alt_lbl = "Base" if by_sbc else "-SBC"
    hdr = f"{'#':>3} {'Ticker':<6}{'Price':>7}{'Value':>8}{'Up':>6}{alt_lbl:>6}"
    body = [hdr]
    for i, x in enumerate(ranked[:top], 1):
        body.append(line(i, x))
    if len(ranked) > top + bottom:
        body.append(f"{'...':>3}")
        start = len(ranked) - bottom
        for i, x in enumerate(ranked[start:], start + 1):
            body.append(line(i, x))
    else:
        for i, x in enumerate(ranked[top:], top + 1):
            body.append(line(i, x))

    notes = []
    neg = [x.ticker for x in rest if not x.error and not x.financial]
    fin = [x.ticker for x in rest if x.financial and not x.error]
    err = [x.ticker for x in rest if x.error]
    if neg:
        notes.append("Negative cash flow: " + ", ".join(neg))
    if fin:
        notes.append("Banks/insurers/brokers (skipped): " + ", ".join(fin))
    if err:
        notes.append("No data: " + ", ".join(err))
    if not by_sbc and any(x.model == "rev" for x in ranked):
        notes.append("* = negative cash flow, valued on revenue model (20% target margin).")
    other = "base cash flow" if by_sbc else "cash flow minus stock comp"
    notes.append(f"Value = fair value per share. Up = upside vs price. "
                 f"{alt_lbl} = upside using {other}. Every company is in the CSV.")
    return head + "<pre>" + html.escape("\n".join(body)) + "</pre>\n" + html.escape("\n".join(notes))


def to_csv(ranked: list[Row], rest: list[Row]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["rank", "ticker", "name", "price", "value", "upside_pct",
                "value_after_sbc", "upside_after_sbc_pct", "growth_used_pct",
                "price_implied_growth_pct", "below_52w_high_pct", "model", "note"])
    pct = lambda x: "" if x is None else round(x * 100, 1)
    num = lambda x: "" if x is None else round(x, 2)
    for i, x in enumerate(ranked, 1):
        w.writerow([i, x.ticker, x.name, num(x.price), num(x.value), pct(x.upside),
                    num(x.value_sbc), pct(x.upside_sbc), pct(x.g), pct(x.implied_g),
                    pct(x.off_high), x.model, ""])
    for x in rest:
        note = x.error or ("bank/insurer" if x.financial else "negative cash flow")
        w.writerow(["", x.ticker, x.name, num(x.price) if x.price else "", num(x.value),
                    pct(x.upside), num(x.value_sbc), pct(x.upside_sbc), pct(x.g) if not x.error else "",
                    pct(x.implied_g), pct(x.off_high), x.model, note])
    return buf.getvalue().encode("utf-8-sig")
