"""Telegram bot: NPV (DCF) and liquidation value for a ticker.

Commands:
  /v ADBE [r=9 g=8 tg=3 y=10]   both NPV and liquidation
  /npv ADBE [...]              NPV only
  /liq ADBE                    liquidation only
  ADBE [...]                   plain text = /v
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re

from dotenv import load_dotenv
from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import founders as F
import scan as S
import valuation as V

load_dotenv()
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ALLOWED_USER_IDS", "")) if x}

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("npvbot")

HELP = (
    "<b>Send a ticker</b>, e.g. <code>ADBE</code>\n"
    "/npv ADBE: fair value only\n"
    "/liq ADBE: liquidation value with breakdown\n\n"
    "<b>Change assumptions</b> (in %):\n"
    "<code>ADBE r=9 g=8 tg=3 y=10</code>\n"
    "r: discount rate (default 10)\n"
    "g: year-1 growth (default: past growth, capped at 15)\n"
    "tg: long-term growth (default 2.5)\n"
    "y: years forecast (default 10)\n"
    "m: target cash-flow margin for the revenue model (default 20)\n"
    "Revenue model is used when cash flow is negative (e.g. ANT, AMZN).\n\n"
    "<b>Scan an index</b> (top 100 by market cap, ranked by upside):\n"
    "/scan sp: S&amp;P 500\n"
    "/scan ndx: Nasdaq-100\n"
    "/scan all: both combined\n"
    "/scan anthropic: ANT and its public backers/partners\n"
    "/scan ANT NVDA AMZN: any tickers you list\n"
    "Add <code>sbc</code> to rank after stock comp, plus any r/g/tg/y:\n"
    "<code>/scan ndx sbc r=9</code>\n"
    "Takes 1–3 minutes. Sends a CSV with every company.\n\n"
    "<b>Founder-led companies</b> (founder is CEO or chair):\n"
    "/founders or /big_ceo_energy: S&amp;P 500 + Nasdaq-100, all members\n"
    "/founders sp | ndx | ANT META TSLA\n"
    "Sorted by R&amp;D + capex as % of revenue. Add <code>growth</code> or <code>up</code> to sort differently.\n"
    "First run checks ~520 companies (several minutes), then cached 7 days."
)

SCAN_LOCK = asyncio.Lock()

TICKER_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,15}$")
KEYS = {"r", "g", "tg", "y", "m"}


class ArgError(Exception):
    pass


def parse(tokens: list[str]) -> tuple[str, dict]:
    if not tokens:
        raise ArgError("Ticker required. Example: /v ADBE")
    ticker = tokens[0]
    if not TICKER_RE.match(ticker):
        raise ArgError(f"Bad ticker: {ticker}")
    return ticker.upper(), parse_opts(tokens[1:])


def parse_opts(tokens: list[str]) -> dict:
    opts: dict = {}
    for tok in tokens:
        if "=" not in tok:
            raise ArgError(f"Bad param: {tok} (use key=value, e.g. r=9)")
        k, v = tok.split("=", 1)
        k = k.lower()
        if k not in KEYS:
            raise ArgError(f"Unknown param: {k} (allowed: r, g, tg, y, m)")
        try:
            num = float(v.rstrip("%"))
        except ValueError:
            raise ArgError(f"Not a number: {tok}")
        if k == "y":
            if not 1 <= num <= 30:
                raise ArgError("y must be 1..30")
            opts["years"] = int(num)
        else:
            opts[k] = num / 100
    r = opts.get("r", V.DISCOUNT_RATE)
    tg = opts.get("tg", V.TERMINAL_GROWTH)
    if r <= tg:
        raise ArgError("r must be greater than tg")
    return opts


def build(ticker: str, opts: dict, mode: str) -> str:
    f = V.fetch(ticker)
    parts = [V.fmt_header(f)]
    if mode in ("v", "npv"):
        parts.append(V.fmt_dcf(f, V.run_dcf(f, **opts)))
    if mode in ("v", "liq"):
        parts.append(V.fmt_liq(f, V.run_liq(f), detail=(mode == "liq")))
    return "\n\n".join(parts)


async def respond(update: Update, tokens: list[str], mode: str) -> None:
    if ALLOWED and update.effective_user and update.effective_user.id not in ALLOWED:
        return
    msg = update.effective_message
    try:
        ticker, opts = parse(tokens)
    except ArgError as e:
        await msg.reply_text(str(e))
        return
    try:
        text = await asyncio.to_thread(build, ticker, opts, mode)
    except V.DataError as e:
        await msg.reply_text(str(e))
        return
    except Exception:
        log.exception("failed %s %s", ticker, opts)
        await msg.reply_text(f"{ticker}: error fetching or computing. Try again.")
        return
    await msg.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


def make_cmd(mode: str):
    async def h(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await respond(update, ctx.args or [], mode)
    return h


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await respond(update, (update.effective_message.text or "").split(), "v")


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED and update.effective_user and update.effective_user.id not in ALLOWED:
        return
    msg = update.effective_message
    raw = ctx.args or []
    by_sbc = any(a.lower() == "sbc" for a in raw)
    words = [a for a in raw if "=" not in a and a.lower() != "sbc"]
    try:
        opts = parse_opts([a for a in raw if "=" in a])
    except ArgError as e:
        await msg.reply_text(str(e))
        return
    if not words:
        await msg.reply_text(
            "Usage: /scan sp | ndx | all | " + " | ".join(S.baskets()) +
            " | TICKER TICKER ...  [sbc] [r=.. g=.. tg=.. y=.. m=..]")
        return
    which = words[0].lower()
    custom: list[str] | None = None
    if which in S.baskets():
        b = S.baskets()[which]
        custom, title = b["tickers"], b.get("title", which)
    elif which not in ("sp", "ndx", "all"):
        bad = [w for w in words if not TICKER_RE.match(w)]
        if bad:
            await msg.reply_text(f"Bad ticker: {bad[0]}")
            return
        custom = list(dict.fromkeys(w.upper() for w in words))[:60]
        title, which = "Custom list", "custom"
    if SCAN_LOCK.locked():
        await msg.reply_text("A scan is already running. Try again when it finishes.")
        return

    if custom is None:
        title = {"sp": "S&P 500 top 100", "ndx": "Nasdaq-100", "all": "S&P 500 top 100 + Nasdaq-100"}[which]
    async with SCAN_LOCK:
        status = await msg.reply_text(f"{title}: loading index members…")
        loop = asyncio.get_running_loop()
        last = [0.0]

        def progress(done: int, total: int) -> None:
            now = loop.time()
            if done < total and now - last[0] < 3:
                return
            last[0] = now
            asyncio.run_coroutine_threadsafe(
                status.edit_text(f"{title}: valued {done}/{total}…"), loop)

        try:
            if custom is not None:
                tickers = custom
            elif which == "all":
                sp, ndx = await asyncio.gather(asyncio.to_thread(S.universe, "sp"),
                                               asyncio.to_thread(S.universe, "ndx"))
                tickers = list(dict.fromkeys(sp + ndx))
            else:
                tickers = await asyncio.to_thread(S.universe, which)
            await status.edit_text(f"{title}: valuing {len(tickers)} companies…")
            rows = await asyncio.to_thread(S.run_scan, tickers, opts, progress)
        except Exception:
            log.exception("scan failed")
            await status.edit_text(f"{title}: scan failed. Try again.")
            return

        ranked, rest = S.rank(rows, by_sbc)
        await status.edit_text(f"{title}: done, {len(ranked)} ranked.")
        await msg.reply_text(S.fmt_table(title, ranked, rest, by_sbc, opts), parse_mode=ParseMode.HTML)
        fname = f"scan_{which}{'_sbc' if by_sbc else ''}.csv"
        await msg.reply_document(S.to_csv(ranked, rest), filename=fname)


async def cmd_founders(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED and update.effective_user and update.effective_user.id not in ALLOWED:
        return
    msg = update.effective_message
    # ctx.args is None when reached via the /big-ceo-energy text alias
    raw = ctx.args if ctx.args is not None else (msg.text or "").split()[1:]
    sort = next((a.lower() for a in raw if a.lower() in F.SORTS), "reinvest")
    try:
        opts = parse_opts([a for a in raw if "=" in a])
    except ArgError as e:
        await msg.reply_text(str(e))
        return
    words = [a for a in raw if "=" not in a and a.lower() not in F.SORTS]
    which = words[0].lower() if words else "all"
    custom = None
    if which not in ("sp", "ndx", "all"):
        bad = [w for w in words if not TICKER_RE.match(w)]
        if bad:
            await msg.reply_text(f"Bad ticker: {bad[0]}")
            return
        custom = list(dict.fromkeys(w.upper() for w in words))[:60]
    title = {"sp": "S&P 500", "ndx": "Nasdaq-100", "all": "S&P 500 + Nasdaq-100"}.get(which, "Custom list")
    if SCAN_LOCK.locked():
        await msg.reply_text("A scan is already running. Try again when it finishes.")
        return

    async with SCAN_LOCK:
        status = await msg.reply_text(f"Founder-led, {title}: loading index members…")
        loop = asyncio.get_running_loop()
        last = [0.0]

        def progress(label: str, done: int, total: int) -> None:
            now = loop.time()
            if done < total and now - last[0] < 3:
                return
            last[0] = now
            asyncio.run_coroutine_threadsafe(status.edit_text(f"{label}: {done}/{total}…"), loop)

        try:
            tickers = custom if custom else await asyncio.to_thread(F.tickers_for, which)
            rows = await asyncio.to_thread(F.run, tickers, opts, progress)
        except Exception:
            log.exception("founders scan failed")
            await status.edit_text("Founder scan failed. Yahoo may be rate-limiting; try again in a few minutes.")
            return
        ranked = F.rank(rows, sort)
        await status.edit_text(f"Founder-led, {title}: done.")
        await msg.reply_text(F.fmt(title, ranked, sort, len(tickers)), parse_mode=ParseMode.HTML)
        await msg.reply_document(F.to_csv(ranked), filename=f"founders_{which}_{sort}.csv")


async def set_menu(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("v", "NPV + liquidation for a ticker"),
        BotCommand("npv", "Fair value (DCF) only"),
        BotCommand("liq", "Liquidation value with breakdown"),
        BotCommand("scan", "Rank an index or list by upside"),
        BotCommand("big_ceo_energy", "Founder-led companies by R&D + capex"),
        BotCommand("founders", "Same as /big_ceo_energy"),
        BotCommand("help", "Commands and assumptions"),
    ])


def main() -> None:
    if not TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env")
    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .post_init(set_menu).build())
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("v", make_cmd("v")))
    app.add_handler(CommandHandler("npv", make_cmd("npv")))
    app.add_handler(CommandHandler("liq", make_cmd("liq")))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler(["founders", "big_ceo_energy"], cmd_founders))
    # Telegram commands can't contain "-"; catch the typed form as text
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/big-ceo-energy(@\w+)?(\s|$)"), cmd_founders))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("bot running")
    app.run_polling()


if __name__ == "__main__":
    main()
