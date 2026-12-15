"""Founder-led company scanner.

"Maniac CEO" proxy, measurable from public data:
  1. Gate: a founder is still CEO or chair (Yahoo officer titles contain "Founder").
  2. Reinvestment: (R&D + capex) / revenue. How hard the company bets on the future.
  3. Revenue growth (latest quarter, year over year).
  4. Insider ownership (CSV only: Yahoo undercounts dual-class founders like META).
Plus NPV upside from valuation.py.
"""
from __future__ import annotations

import csv
import html
import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

import scan as S
import valuation as V

log = logging.getLogger("npvbot.founders")

CACHE_FILE = Path(__file__).with_name("founders_cache.json")
CACHE_TTL = 7 * 24 * 3600  # leadership changes rarely
WORKERS = 4


def _retry(fn, *a):
    for wait in (5, 15, 30, None):
        try:
            return fn(*a)
        except YFRateLimitError:
            if wait is None:
                raise
            time.sleep(wait)


# ---------------- Stage 1: who is founder-led ----------------

def _role(title: str) -> str | None:
    t = title.lower()
    if "founder" not in t:
        return None
    if "ceo" in t or "chief executive" in t:
        return "CEO"
    if "chair" in t:
        return "Chair"
    return None


def _leadership(sym: str) -> dict:
    info = _retry(lambda: yf.Ticker(sym).info or {})
    best = None
    for o in info.get("companyOfficers") or []:
        role = _role(o.get("title") or "")
        if role and (best is None or (role == "CEO" and best["role"] != "CEO")):
            best = {"role": role, "founder": " ".join((o.get("name") or "").split())}
    return {
        "ticker": sym,
        "name": info.get("shortName") or sym,
        "insider": info.get("heldPercentInsiders"),
        **(best or {"role": None, "founder": None}),
    }


def founder_universe(tickers: list[str], progress=None) -> list[dict]:
    """Leadership for each ticker; cached per ticker for 7 days."""
    try:
        cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    now = time.time()
    todo = [t for t in tickers if t not in cache or now - cache[t]["ts"] > CACHE_TTL]
    done = len(tickers) - len(todo)
    if progress:
        progress("Checking leadership", done, len(tickers))
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(_leadership, t): t for t in todo}
        for fut in as_completed(futs):
            done += 1
            try:
                cache[futs[fut]] = {"ts": now, **fut.result()}
            except Exception as e:
                log.warning("leadership %s: %s", futs[fut], e)
            if progress and done % 10 == 0:
                progress("Checking leadership", done, len(tickers))
    CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")
    return [cache[t] for t in tickers if t in cache and cache[t].get("role")]


# ---------------- Stage 2: metrics ----------------

@dataclass
class FRow:
    ticker: str
    name: str
    founder: str
    role: str
    insider: float | None
    price: float | None = None
    reinvest: float | None = None   # (R&D + capex) / revenue
    rd: float | None = None         # R&D / revenue
    capex: float | None = None      # capex / revenue
    growth: float | None = None
    value: float | None = None
    model: str = ""
    error: str | None = None

    @property
    def upside(self) -> float | None:
        return None if self.value is None or not self.price else self.value / self.price - 1


def _metrics(lead: dict, opts: dict) -> FRow:
    r = FRow(lead["ticker"], lead["name"], lead["founder"], lead["role"], lead["insider"])
    try:
        f = V.fetch(r.ticker)
        d = V.run_dcf(f, **opts)
        r.price, r.growth = f.price, f.rev_growth
        r.value = d.best
        r.model = "rev" if d.per_share is None and d.rev_per_share is not None else "fcf"
        inc = _retry(lambda: yf.Ticker(r.ticker).income_stmt)
        rd = rev_a = None
        if inc is not None and not inc.empty:
            for name in ("Research And Development", "Research Development"):
                if name in inc.index and not pd.isna(inc.loc[name].iloc[0]):
                    rd = float(inc.loc[name].iloc[0])
                    break
            for name in ("Total Revenue", "Operating Revenue"):
                if name in inc.index and not pd.isna(inc.loc[name].iloc[0]):
                    rev_a = float(inc.loc[name].iloc[0])
                    break
        if rev_a and rev_a > 0:          # same statement, same currency
            r.rd = (rd or 0.0) / rev_a
        elif f.revenue and f.revenue > 0:  # Yahoo often omits revenue here; use TTM (converted)
            r.rd = (rd or 0.0) * f.fx / f.revenue
        if f.revenue and f.revenue > 0:
            r.capex = f.capex / f.revenue
        if r.rd is not None or r.capex is not None:
            r.reinvest = (r.rd or 0.0) + (r.capex or 0.0)
    except Exception as e:
        r.error = str(e) if isinstance(e, V.DataError) else e.__class__.__name__
    return r


def run(tickers: list[str], opts: dict, progress=None) -> list[FRow]:
    leads = founder_universe(tickers, progress)
    out: list[FRow] = []
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = [ex.submit(_metrics, l, opts) for l in leads]
        for i, fut in enumerate(as_completed(futs), 1):
            out.append(fut.result())
            if progress and (i % 5 == 0 or i == len(leads)):
                progress("Measuring founder-led companies", i, len(leads))
    return out


SORTS = {
    "reinvest": ("reinvestment (R&D + capex as % of revenue)", lambda r: r.reinvest),
    "growth": ("revenue growth", lambda r: r.growth),
    "up": ("upside", lambda r: r.upside),
}


def rank(rows: list[FRow], sort: str) -> list[FRow]:
    key = SORTS[sort][1]
    return sorted(rows, key=lambda r: (key(r) is None, -(key(r) or 0)))


# ---------------- Output ----------------

def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{x*100:.0f}%"


def _ps(x: float | None) -> str:
    return "n/a" if x is None else f"{x*100:+.0f}%"


def fmt(title: str, rows: list[FRow], sort: str, scanned: int, top: int = 40) -> str:
    head = (f"<b>Founder-led: {html.escape(title)}</b>\n"
            f"{len(rows)} of {scanned} companies have a founder as CEO or chair.\n"
            f"Sorted by {SORTS[sort][0]}.\n")
    lines = [f"{'#':>3} {'Ticker':<7}{'Role':<6}{'Reinv':>6}{'Growth':>7}{'Up':>6}"]
    for i, r in enumerate(rows[:top], 1):
        tk = r.ticker + ("*" if r.model == "rev" else "")
        lines.append(f"{i:>3} {tk:<7}{r.role:<6}{_p(r.reinvest):>6}{_ps(r.growth):>7}{_ps(r.upside):>6}")
    if len(rows) > top:
        lines.append(f"... {len(rows) - top} more in the CSV")
    notes = [
        "Reinv = R&D + capex as % of revenue. Growth = revenue, latest quarter vs a year ago. "
        "Up = NPV upside vs price.",
    ]
    if any(r.model == "rev" for r in rows[:top]):
        notes.append("* = valued on revenue model (negative cash flow).")
    err = [r.ticker for r in rows if r.error]
    if err:
        notes.append("No data: " + ", ".join(err))
    notes.append("Founder names and insider ownership are in the CSV.")
    return head + "<pre>" + html.escape("\n".join(lines)) + "</pre>\n" + html.escape("\n".join(notes))


def to_csv(rows: list[FRow]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["rank", "ticker", "name", "founder", "role", "reinvest_pct", "rd_pct", "capex_pct",
                "revenue_growth_pct", "insider_pct", "price", "value", "upside_pct", "model", "note"])
    pct = lambda x: "" if x is None else round(x * 100, 1)
    num = lambda x: "" if x is None else round(x, 2)
    for i, r in enumerate(rows, 1):
        w.writerow([i, r.ticker, r.name, r.founder, r.role, pct(r.reinvest), pct(r.rd), pct(r.capex),
                    pct(r.growth), pct(r.insider), num(r.price), num(r.value), pct(r.upside),
                    r.model, r.error or ""])
    return buf.getvalue().encode("utf-8-sig")


def tickers_for(which: str) -> list[str]:
    """Full index membership (not just top 100): founders are often mid-caps."""
    if which == "sp":
        return S.universe("sp", None)
    if which == "ndx":
        return S.universe("ndx", None)
    return list(dict.fromkeys(S.universe("sp", None) + S.universe("ndx", None)))
