"""Valuation engine: DCF (NPV of free cash flow) and liquidation value.

Data: Yahoo Finance via yfinance. All money values in the company's reporting currency.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

# ---- Defaults (override per request) ----
DISCOUNT_RATE = 0.10      # r
TERMINAL_GROWTH = 0.025   # tg
YEARS = 10                # explicit forecast horizon; growth fades linearly from g to tg
GROWTH_CAP = (-0.05, 0.15)  # clamp for auto-derived growth
# Revenue model (used when free cash flow <= 0, e.g. ANT, AMZN)
TARGET_MARGIN = 0.20      # m: mature FCF margin
REV_GROWTH_CAP = 0.40     # clamp for auto-derived revenue growth
MARGIN_RAMP_YEARS = 7     # years to reach target margin

# Liquidation recovery rates (orderly liquidation, conservative)
RECOVERY = {
    "cash": 1.00,
    "receivables": 0.75,
    "inventory": 0.50,
    "other_current": 0.25,
    "ppe": 0.40,
    "goodwill_intangibles": 0.00,
    "other_noncurrent": 0.10,
}

CACHE_TTL = 3600  # seconds
_cache: dict[str, tuple[float, "Fundamentals"]] = {}


class DataError(Exception):
    pass


def _row(df: pd.DataFrame | None, *names: str, col: int = 0) -> float | None:
    """First non-NaN value among candidate row names at column index `col`."""
    if df is None or df.empty or col >= df.shape[1]:
        return None
    for n in names:
        if n in df.index:
            v = df.loc[n].iloc[col]
            if v is not None and not pd.isna(v):
                return float(v)
    return None


def _ttm(qdf: pd.DataFrame | None, name: str) -> float | None:
    """Sum of last 4 quarters for a flow item; None if any quarter missing."""
    if qdf is None or qdf.empty or name not in qdf.index or qdf.shape[1] < 4:
        return None
    vals = qdf.loc[name].iloc[:4]
    if vals.isna().any():
        return None
    return float(vals.sum())


@dataclass
class Fundamentals:
    ticker: str
    name: str
    currency: str
    price: float
    high_52w: float | None
    shares: float
    fcf: float
    fcf_source: str
    sbc: float
    fcf_hist: list[float]          # annual FCF, oldest -> newest
    revenue: float | None          # TTM revenue
    rev_growth: float | None       # latest quarter YoY revenue growth
    capex: float                   # capital spending, positive number, same period as fcf
    cash: float
    debt: float
    bs_date: str
    financial: bool = False
    fin_ccy: str = ""
    fx: float = 1.0
    bs: dict = field(default_factory=dict)  # balance sheet items for liquidation


class RateLimited(DataError):
    pass


_RETRY_WAITS = (5, 15, 30)


def fetch(ticker: str) -> Fundamentals:
    """Cached fetch with retry when Yahoo rate-limits."""
    ticker = ticker.upper().strip()
    hit = _cache.get(ticker)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    for wait in (*_RETRY_WAITS, None):
        try:
            f = _fetch(ticker)
            break
        except YFRateLimitError:
            if wait is None:
                raise RateLimited(f"{ticker}: Yahoo is rate-limiting. Try again in a few minutes.")
            time.sleep(wait)
    _cache[ticker] = (time.time(), f)
    return f


# Yahoo "Financial Services" includes V, MA, SPGI, which have normal cash flows.
# Only these industries make FCF DCF / liquidation meaningless.
_FIN_INDUSTRIES = ("Banks", "Insurance", "Capital Markets", "Mortgage Finance", "Asset Management")


def _fetch(ticker: str) -> Fundamentals:
    t = yf.Ticker(ticker)
    try:
        info = t.info or {}
    except YFRateLimitError:
        raise
    except Exception as e:  # yfinance raises on bad tickers / network
        raise DataError(f"{ticker}: no data ({e.__class__.__name__})")

    price = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
    if not price:
        raise DataError(f"{ticker}: no price. Check the ticker.")

    acf, qcf = t.cashflow, t.quarterly_cashflow
    abs_, qbs = t.balance_sheet, t.quarterly_balance_sheet
    if acf is None or acf.empty or abs_ is None or abs_.empty:
        raise DataError(f"{ticker}: no financial statements.")

    # Free cash flow: TTM if 4 quarters available, else latest fiscal year
    fcf = _ttm(qcf, "Free Cash Flow")
    sbc = _ttm(qcf, "Stock Based Compensation")
    fcf_source = "TTM"
    if fcf is None:
        fcf = _row(acf, "Free Cash Flow")
        if fcf is None:
            ocf = _row(acf, "Operating Cash Flow")
            capex = _row(acf, "Capital Expenditure") or 0.0
            if ocf is None:
                raise DataError(f"{ticker}: no cash flow data.")
            fcf = ocf + capex  # capex is negative
        sbc = _row(acf, "Stock Based Compensation")
        fcf_source = f"FY{acf.columns[0].year}"
    if sbc is None:
        sbc = _row(acf, "Stock Based Compensation")
    sbc = sbc or 0.0
    capex = _ttm(qcf, "Capital Expenditure") if fcf_source == "TTM" else _row(acf, "Capital Expenditure")
    capex = abs(capex or 0.0)

    hist = []
    if "Free Cash Flow" in acf.index:
        hist = [float(v) for v in acf.loc["Free Cash Flow"].iloc[::-1] if not pd.isna(v)]

    # Balance sheet: latest quarter if available
    bs = qbs if qbs is not None and not qbs.empty else abs_
    bs_date = str(bs.columns[0].date())

    # impliedSharesOutstanding covers all share classes (GOOGL, META, BRK)
    shares = (info.get("impliedSharesOutstanding") or info.get("sharesOutstanding")
              or _row(bs, "Ordinary Shares Number", "Share Issued"))
    if not shares:
        raise DataError(f"{ticker}: share count unavailable.")

    cash = _row(bs, "Cash Cash Equivalents And Short Term Investments",
                "Cash And Cash Equivalents") or 0.0
    debt = _row(bs, "Total Debt") or 0.0

    total_assets = _row(bs, "Total Assets")
    current_assets = _row(bs, "Current Assets")
    total_liab = _row(bs, "Total Liabilities Net Minority Interest")
    if total_assets is None or total_liab is None:
        raise DataError(f"{ticker}: balance sheet incomplete.")

    receivables = _row(bs, "Receivables", "Accounts Receivable") or 0.0
    inventory = _row(bs, "Inventory") or 0.0
    ppe = _row(bs, "Net PPE") or 0.0
    gw_int = _row(bs, "Goodwill And Other Intangible Assets")
    if gw_int is None:
        gw_int = (_row(bs, "Goodwill") or 0.0) + (_row(bs, "Other Intangible Assets") or 0.0)
    if current_assets is None:
        current_assets = cash + receivables + inventory
    other_current = max(current_assets - cash - receivables - inventory, 0.0)
    other_noncurrent = max(total_assets - current_assets - ppe - gw_int, 0.0)

    # Currency: convert statement values into the quote currency (ADRs etc.)
    px_ccy = info.get("currency") or "USD"
    price = float(price)
    high_52w = info.get("fiftyTwoWeekHigh")
    if px_ccy in ("GBp", "GBX"):  # London quotes in pence
        price, px_ccy = price / 100, "GBP"
        high_52w = high_52w / 100 if high_52w else None
    fin_ccy = info.get("financialCurrency") or px_ccy
    fx = 1.0
    if fin_ccy != px_ccy:
        try:
            fx = float(yf.Ticker(f"{fin_ccy}{px_ccy}=X").fast_info["lastPrice"])
        except Exception:
            fx = 0.0
        if not fx or math.isnan(fx):
            raise DataError(f"{ticker}: no FX rate {fin_ccy}->{px_ccy}.")
    if fx != 1.0:
        fcf, sbc, cash, debt = fcf * fx, sbc * fx, cash * fx, debt * fx
        hist = [h * fx for h in hist]
        total_assets, current_assets, total_liab = total_assets * fx, current_assets * fx, total_liab * fx
        receivables, inventory, ppe, gw_int = receivables * fx, inventory * fx, ppe * fx, gw_int * fx
        other_current, other_noncurrent = other_current * fx, other_noncurrent * fx

    equity = (_row(bs, "Stockholders Equity", "Common Stock Equity") or 0.0) * fx

    f = Fundamentals(
        ticker=ticker,
        name=info.get("shortName") or ticker,
        currency=px_ccy + (f" (stmts {fin_ccy} @ {fx:.4g})" if fx != 1.0 else ""),
        price=price,
        high_52w=high_52w,
        financial=(info.get("industry") or "").startswith(_FIN_INDUSTRIES),
        fin_ccy=fin_ccy, fx=fx,
        shares=float(shares),
        fcf=fcf,
        fcf_source=fcf_source,
        sbc=sbc,
        fcf_hist=hist,
        revenue=(info.get("totalRevenue") * fx) if info.get("totalRevenue") else None,
        rev_growth=info.get("revenueGrowth"),
        capex=capex * fx,
        cash=cash,
        debt=debt,
        bs_date=bs_date,
        bs=dict(
            cash=cash, receivables=receivables, inventory=inventory,
            other_current=other_current, ppe=ppe,
            goodwill_intangibles=gw_int, other_noncurrent=other_noncurrent,
            current_assets=current_assets, total_assets=total_assets,
            total_liab=total_liab,
            equity=equity,
        ),
    )
    return f


# ---------------- DCF ----------------

def hist_growth(hist: list[float]) -> float | None:
    """FCF CAGR over available annual history; None if not computable."""
    if len(hist) < 2 or hist[0] <= 0 or hist[-1] <= 0:
        return None
    n = len(hist) - 1
    return (hist[-1] / hist[0]) ** (1 / n) - 1


def dcf_equity(fcf0: float, g: float, r: float, tg: float, years: int,
               cash: float, debt: float) -> float:
    """Equity value = PV(FCF yrs 1..N) + PV(terminal) + cash - debt.
    Growth fades linearly from g (year 1) to tg (year N)."""
    if r <= tg:
        raise ValueError("discount rate must exceed terminal growth")
    pv, f = 0.0, fcf0
    for y in range(1, years + 1):
        gy = g + (tg - g) * (y - 1) / max(years - 1, 1)
        f *= 1 + gy
        pv += f / (1 + r) ** y
    tv = f * (1 + tg) / (r - tg)
    pv += tv / (1 + r) ** years
    return pv + cash - debt


def implied_growth(f: Fundamentals, fcf0: float, r: float, tg: float, years: int) -> float | None:
    """Year-1 growth that makes DCF value == market price (bisection)."""
    if fcf0 <= 0:
        return None
    target = f.price * f.shares
    lo, hi = -0.5, 1.0
    val = lambda g: dcf_equity(fcf0, g, r, tg, years, f.cash, f.debt)
    if val(lo) > target or val(hi) < target:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if val(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@dataclass
class DCFResult:
    g: float
    g_source: str
    r: float
    tg: float
    years: int
    per_share: float | None          # FCF basis
    per_share_sbc: float | None      # FCF minus SBC basis
    implied_g: float | None
    implied_g_sbc: float | None
    # revenue model (None unless FCF <= 0 or m given)
    rev_per_share: float | None = None
    rev_g: float | None = None
    rev_g_src: str = ""
    margin_now: float | None = None
    m: float | None = None
    rev_implied_g: float | None = None

    @property
    def best(self) -> float | None:
        return self.per_share if self.per_share is not None else self.rev_per_share


def rev_equity(rev0: float, margin0: float, g: float, m: float, r: float, tg: float,
               years: int, cash: float, debt: float) -> float:
    """Revenue grows g -> tg (linear fade); FCF margin ramps margin0 -> m over
    MARGIN_RAMP_YEARS. Terminal value on final-year FCF."""
    if r <= tg:
        raise ValueError("discount rate must exceed terminal growth")
    ramp = min(MARGIN_RAMP_YEARS, years)
    pv, rev, fcf = 0.0, rev0, 0.0
    for y in range(1, years + 1):
        gy = g + (tg - g) * (y - 1) / max(years - 1, 1)
        rev *= 1 + gy
        my = margin0 + (m - margin0) * min(y / ramp, 1.0)
        fcf = rev * my
        pv += fcf / (1 + r) ** y
    pv += fcf * (1 + tg) / (r - tg) / (1 + r) ** years
    return pv + cash - debt


def run_dcf(f: Fundamentals, r: float | None = None, g: float | None = None,
            tg: float | None = None, years: int | None = None,
            m: float | None = None) -> DCFResult:
    user_g = g
    r = DISCOUNT_RATE if r is None else r
    tg = TERMINAL_GROWTH if tg is None else tg
    years = YEARS if years is None else years
    if g is None:
        hg = hist_growth(f.fcf_hist)
        if hg is None:
            g, src = 0.05, "default"
        else:
            g = min(max(hg, GROWTH_CAP[0]), GROWTH_CAP[1])
            src = f"hist CAGR {hg*100:.1f}%" + (", capped" if g != hg else "")
    else:
        src = "user"

    def ps(fcf0):
        if fcf0 <= 0:
            return None
        return dcf_equity(fcf0, g, r, tg, years, f.cash, f.debt) / f.shares

    fcf_x = f.fcf - f.sbc
    d = DCFResult(
        g=g, g_source=src, r=r, tg=tg, years=years,
        per_share=ps(f.fcf), per_share_sbc=ps(fcf_x),
        implied_g=implied_growth(f, f.fcf, r, tg, years),
        implied_g_sbc=implied_growth(f, fcf_x, r, tg, years),
    )
    if (d.per_share is None or m is not None) and f.revenue and f.revenue > 0:
        mm = TARGET_MARGIN if m is None else m
        if user_g is not None:
            rg, rsrc = user_g, "your input"
        elif f.rev_growth is not None:
            rg = min(max(f.rev_growth, 0.0), REV_GROWTH_CAP)
            rsrc = f"latest revenue growth {f.rev_growth*100:.0f}%" + (", capped" if rg != f.rev_growth else "")
        else:
            rg, rsrc = 0.05, "default"
        m0 = min(max(f.fcf / f.revenue, -0.5), mm)
        d.rev_per_share = rev_equity(f.revenue, m0, rg, mm, r, tg, years, f.cash, f.debt) / f.shares
        d.rev_g, d.rev_g_src, d.margin_now, d.m = rg, rsrc, f.fcf / f.revenue, mm
        target = f.price * f.shares
        val = lambda x: rev_equity(f.revenue, m0, x, mm, r, tg, years, f.cash, f.debt)
        lo, hi = -0.5, 5.0
        if val(lo) <= target <= val(hi):
            for _ in range(80):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if val(mid) < target else (lo, mid)
            d.rev_implied_g = (lo + hi) / 2
    return d


# ---------------- Liquidation ----------------

@dataclass
class LiqResult:
    lines: list[tuple[str, float, float, float]]  # label, book, rate, recovered
    recovered: float
    liabilities: float
    per_share: float
    ncav_per_share: float
    tangible_book_per_share: float


def run_liq(f: Fundamentals) -> LiqResult:
    b = f.bs
    labels = [
        ("Cash & investments", "cash"),
        ("Receivables", "receivables"),
        ("Inventory", "inventory"),
        ("Other current assets", "other_current"),
        ("Property & equipment", "ppe"),
        ("Goodwill & intangibles", "goodwill_intangibles"),
        ("Other long-term assets", "other_noncurrent"),
    ]
    lines, rec = [], 0.0
    for label, k in labels:
        book, rate = b[k], RECOVERY[k]
        lines.append((label, book, rate, book * rate))
        rec += book * rate
    liab = b["total_liab"]
    return LiqResult(
        lines=lines, recovered=rec, liabilities=liab,
        per_share=(rec - liab) / f.shares,
        ncav_per_share=(b["current_assets"] - liab) / f.shares,
        tangible_book_per_share=(b["equity"] - b["goodwill_intangibles"]) / f.shares,
    )


# ---------------- Formatting (Telegram HTML) ----------------
import html as _html

_SYM = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥", "HKD": "HK$"}


def _ccy(f: Fundamentals) -> str:
    return f.currency.split()[0]


def _money(f: Fundamentals, x: float, big: bool = True) -> str:
    """$1.23B / $672.29. big=True -> compact (B/T/M)."""
    sym = _SYM.get(_ccy(f))
    neg, a = x < 0, abs(x)
    if big and a >= 1e12:
        n = f"{a/1e12:.2f}T"
    elif big and a >= 1e9:
        n = f"{a/1e9:.1f}B"
    elif big and a >= 1e6:
        n = f"{a/1e6:.0f}M"
    elif a == 0:
        n = "0"
    else:
        n = f"{a:,.2f}"
    n = f"{sym}{n}" if sym else f"{n} {_ccy(f)}"
    return ("−" if neg else "") + n


def _updown(value: float, price: float) -> str:
    pct = (value / price - 1) * 100
    word = "upside" if pct >= 0 else "downside"
    return f"{word} {pct:+.0f}%"


def _pct(x: float) -> str:
    return f"{x*100:.1f}%"


def fmt_header(f: Fundamentals) -> str:
    s = f"<b>{_html.escape(f.ticker)}</b> · {_html.escape(f.name)}\n"
    s += f"Price <b>{_money(f, f.price, big=False)}</b>"
    if f.high_52w:
        off = (1 - f.price / f.high_52w) * 100
        s += f" · {off:.0f}% below 52-week high ({_money(f, f.high_52w, big=False)})"
    s += f"\nMarket cap {_money(f, f.price * f.shares)}"
    if " " in f.currency:
        s += f"\n<i>Financials converted from {f.fin_ccy} at {f.fx:.4g}</i>"
    if f.financial:
        s += "\n⚠️ Bank/insurer: cash-flow and liquidation models don't apply."
    return s


def _value_line(f: Fundamentals, label: str, v: float | None) -> str:
    if v is None:
        return f"• {label}: n/a (cash flow is negative)"
    return f"• {label}: <b>{_money(f, v, big=False)}</b> → {_updown(v, f.price)}"


def fmt_dcf(f: Fundamentals, d: DCFResult) -> str:
    lines = [
        "<b>Fair value (DCF)</b>",
        _value_line(f, "Base", d.per_share),
        _value_line(f, "After stock comp", d.per_share_sbc),
    ]
    if d.rev_per_share is not None:
        lines += [
            _value_line(f, "Revenue model", d.rev_per_share),
            f"Revenue {_money(f, f.revenue)} growing {_pct(d.rev_g)} ({d.rev_g_src}), "
            f"slowing to {_pct(d.tg)}. Cash-flow margin {_pct(d.margin_now)} now, "
            f"reaching {_pct(d.m)} by year {min(MARGIN_RAMP_YEARS, d.years)}.",
        ]
        if d.rev_implied_g is not None:
            lines.append(f"Today's price assumes {_pct(d.rev_implied_g)} revenue growth in year 1, "
                         f"slowing to {_pct(d.tg)} over {d.years}y.")
    if d.implied_g is not None:
        lines.append(f"Today's price assumes {_pct(d.implied_g)} cash-flow growth in year 1.")
    if d.g_source == "user":
        gsrc = "your input"
    elif d.g_source == "default":
        gsrc = "default, no usable history"
    else:
        hg = hist_growth(f.fcf_hist)
        gsrc = f"{len(f.fcf_hist)-1}y history {_pct(hg)}" + (", capped" if d.g != hg else "")
    period = "last 12 months" if f.fcf_source == "TTM" else f.fcf_source
    lines += [
        "",
        "<b>Inputs</b>",
        f"Free cash flow ({period}): {_money(f, f.fcf)}",
        f"Stock comp ({period}): {_money(f, f.sbc)}",
        f"Cash {_money(f, f.cash)} · Debt {_money(f, f.debt)}",
        f"Discount rate {_pct(d.r)}",
    ]
    if d.per_share is not None:
        lines.insert(-1, f"Growth {_pct(d.g)} ({gsrc}), slowing to {_pct(d.tg)} over {d.years}y")
    return "\n".join(lines)


def fmt_liq(f: Fundamentals, l: LiqResult, detail: bool = False) -> str:
    lines = [
        "<b>Liquidation value</b>",
        (f"• Per share: <b>{_money(f, l.per_share, big=False)}</b> → {_updown(l.per_share, f.price)}"
         if l.per_share > 0 else
         f"• Per share: <b>{_money(f, 0)}</b>, nothing left for shareholders"),
        f"Assets sold for {_money(f, l.recovered)} vs {_money(f, l.liabilities)} owed",
        f"Tangible book: {_money(f, l.tangible_book_per_share, big=False)}/share",
    ]
    if detail:
        lines += ["", f"<b>Breakdown</b> (balance sheet {f.bs_date})"]
        for label, book, rate, rec in l.lines:
            if book:
                lines.append(f"{label}: {_money(f, book)} × {rate*100:.0f}% = {_money(f, rec)}")
        lines += [
            f"Total liabilities: −{_money(f, l.liabilities)}",
            f"Net current assets − all liabilities: {_money(f, l.ncav_per_share, big=False)}/share",
        ]
    else:
        lines.append(f"Breakdown: /liq {f.ticker}")
    return "\n".join(lines)
