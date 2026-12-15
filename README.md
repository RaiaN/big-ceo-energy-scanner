# NPV / Liquidation Telegram bot

## Run
1. Telegram -> @BotFather -> `/newbot` -> copy token.
2. `copy .env.example .env` and paste the token.
3. `.venv\Scripts\python bot.py` (first time: `python -m venv .venv` and `.venv\Scripts\pip install -r requirements.txt`).
4. Message your bot: `ADBE`, `/v NOW r=9 g=12`, `/npv CRM`, `/liq INTC`, `/help`.
5. Index scans: `/scan sp` (S&P 500 top 100 by market cap), `/scan ndx` (Nasdaq-100), `/scan all` (both). Add `sbc` to rank by value after stock comp; `r=`/`g=`/`tg=`/`y=` work too. Replies with a ranked table plus a CSV of every company.

## Method
**NPV (DCF)**
- Base FCF = TTM (last 4 quarters), else latest fiscal year. FCF = operating cash flow - capex.
- Year-1 growth `g` = historical annual FCF CAGR clamped to -5%..15% (5% if not computable), or `g=` override.
- Growth fades linearly from `g` to terminal `tg` over `y` years (default 10). Gordon terminal value.
- Equity = PV(FCF) + PV(TV) + cash & ST investments - total debt. Divided by shares outstanding.
- Shown twice: on FCF and on FCF minus stock-based comp (matters for ADBE/NOW/CRM).
- Implied g @price = year-1 growth the market price implies (reverse DCF).

**Liquidation**
- Latest quarterly balance sheet. Recovery: cash 100%, receivables 75%, inventory 50%, other current 25%, PP&E 40%, goodwill/intangibles 0%, other non-current 10%. Minus total liabilities.
- Also NCAV (current assets - total liabilities) and tangible book per share.
- Recovery rates: `RECOVERY` in `valuation.py`. Defaults: top of `valuation.py`.

6. Baskets and lists: `/scan anthropic` (ANT + public backers/partners, edit `baskets.json`), `/scan ANT NVDA AMZN`.
7. Founder-led: `/big_ceo_energy` or `/founders` (all S&P 500 + Nasdaq-100 members; `/big-ceo-energy` typed as text also works), `/founders ndx`, `/founders ANT META TSLA`; add `growth` or `up` to change sort.

## Revenue model
Used when free cash flow is negative (ANT, AMZN, ORCL). Revenue grows at the latest YoY rate (capped 40%, or `g=`), slowing to `tg`. Cash-flow margin moves from today's to `m` (default 20%) by year 7. Same discount and terminal value as the DCF. Scan tables mark these with `*`.

## Founder scanner
- Gate: a Yahoo officer title contains "Founder" and "CEO" or "Chair".
- Reinvestment = (latest annual R&D + capex) / revenue. Revenue growth = latest quarter YoY. Insider % in CSV only (Yahoo undercounts dual-class founders, e.g. META 0.2%).
- Leadership cached 7 days in `founders_cache.json`. CEO "expressiveness" is not measured: no data source for it.

## Scan sources
- S&P 500 members: Wikipedia list, ranked by Yahoo market cap. Nasdaq-100 members and caps: api.nasdaq.com. Member lists cached 24h in `universe_cache.json`.
- Secondary share classes dropped (GOOG, FOX, NWS).
- Not ranked: negative cash flow, banks/insurers/brokers/asset managers, missing data.

## Limits
- Data from Yahoo Finance (yfinance, unofficial). Cached 1 hour per ticker. Yahoo rate-limits heavy use; the bot retries with backoff (5s/15s/30s).
- Banks, insurers, brokers and asset managers flagged (V, MA, SPGI, PYPL are valued normally): FCF DCF and liquidation don't apply.
- ADRs: statement values converted to quote currency at spot FX.
