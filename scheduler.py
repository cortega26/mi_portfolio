"""
scheduler.py — Background job scheduler using APScheduler.
Replaces the Google Apps Script time-based triggers.

Jobs:
  1. fetch_and_detect  — runs every N minutes during NYSE market hours
  2. update_portfolio  — runs once at market close (4:05 PM ET) on trading days
  3. prune_old_data    — runs every Sunday at 02:00 ET
"""

import logging
import threading
import time
import yaml
from datetime import datetime, date, timedelta
from pathlib import Path
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pandas_market_calendars as mcal
import pytz

from database import (
    get_all_stocks, save_price, log_execution,
    get_pending_signals, mark_signals_notified, upsert_portfolio_row,
    get_setting, set_setting, get_portfolio_history,
    price_snapshot_exists,
)
from scraper import (
    fetch_prices, fetch_benchmark_prices, fetch_historical_prices,
    fetch_historical_prices_from_parquet,
)
from portfolio_engine import load_portfolio_states, project_portfolio_totals
from signals import compute_bands, detect_and_save
from notifier import send_signals

logger = logging.getLogger(__name__)
CONFIG_PATH = Path(__file__).parent / "config.yaml"

# ─── Thread-safe mtime-based config cache ────────────────────────────────────
# Avoids re-parsing config.yaml on every scheduler tick while still picking up
# changes within 1 tick (5 minutes).  A YAML syntax error during a live edit
# is caught here and logged clearly rather than crashing the job.
_config_cache: dict = {}
_config_mtime: float = 0.0
_config_lock = threading.Lock()   # protects the two globals above


def load_config() -> dict:
    """
    Load config.yaml with mtime-based caching.
    Re-parses only when the file has been modified since the last read.
    On YAML syntax errors, logs the error and returns the last known good config
    (or raises RuntimeError if no prior config exists).
    Thread-safe.
    """
    global _config_cache, _config_mtime
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError as exc:
        with _config_lock:
            if _config_cache:
                logger.warning("Cannot stat %s: %s — using cached config", CONFIG_PATH, exc)
                return _config_cache
        raise RuntimeError(f"Config file not found: {CONFIG_PATH}") from exc

    with _config_lock:
        if mtime == _config_mtime and _config_cache:
            return _config_cache

    try:
        with open(CONFIG_PATH) as f:
            cfg = yaml.safe_load(f)
        with _config_lock:
            _config_cache = cfg
            _config_mtime = mtime
        return cfg
    except yaml.YAMLError as exc:
        with _config_lock:
            if _config_cache:
                logger.error(
                    "Invalid YAML in %s: %s — using last known good config", CONFIG_PATH, exc
                )
                return _config_cache
        raise RuntimeError(f"Invalid YAML in {CONFIG_PATH}: {exc}") from exc


def get_market_calendar():
    """Return a fresh NYSE calendar instance.

    Not cached: mcal.get_calendar() is lightweight, and caching it would
    freeze the holiday list for the year the cache was populated — causing
    missed-holiday errors when the app runs across a year boundary without a
    restart.
    """
    return mcal.get_calendar("NYSE")


def get_market_schedule(start_day: date, end_day: date):
    return get_market_calendar().schedule(
        start_date=start_day.isoformat(),
        end_date=end_day.isoformat(),
    )


def is_market_open() -> bool:
    """
    Returns True if the NYSE is currently open.
    Uses the NYSE trading calendar, so holidays and early closes are respected.
    """
    cfg = load_config()
    tz = pytz.timezone(cfg["market"]["timezone"])
    now_local = datetime.now(tz)
    schedule = get_market_schedule(now_local.date(), now_local.date())
    if schedule.empty:
        return False

    session = schedule.iloc[0]
    now_utc = datetime.now(pytz.utc)
    open_time = session["market_open"].to_pydatetime()
    close_time = session["market_close"].to_pydatetime()
    return open_time <= now_utc < close_time


def is_business_day(day: date) -> bool:
    """Returns True when the NYSE has a trading session on the given date."""
    return not get_market_schedule(day, day).empty


def iter_business_days(start_day: date, end_day: date) -> list[date]:
    schedule = get_market_schedule(start_day, end_day)
    return [idx.date() for idx in schedule.index]


def parse_iso_date(value: str) -> date:
    return datetime.fromisoformat(str(value)).date()


def get_close_snapshot_at(trading_day: date, cfg: dict) -> datetime:
    schedule = get_market_schedule(trading_day, trading_day)
    if not schedule.empty:
        tz = pytz.timezone(cfg["market"]["timezone"])
        market_close = schedule.iloc[0]["market_close"].to_pydatetime().astimezone(tz)
        return (market_close + timedelta(minutes=5)).replace(tzinfo=None)

    close_h, close_m = map(int, cfg["market"]["close"].split(":"))
    base = datetime.combine(trading_day, datetime.min.time())
    return base + timedelta(hours=close_h, minutes=close_m + 5)


def save_daily_close_prices(trading_day: date, prices: dict[str, float], stocks: list, cfg: dict) -> int:
    """Persist one idempotent end-of-day price snapshot per ticker."""
    saved = 0
    fetched_at = get_close_snapshot_at(trading_day, cfg)

    for stock in stocks:
        ticker = stock["ticker"]
        price = prices.get(ticker)
        if price is None or price_snapshot_exists(ticker, fetched_at):
            continue

        bottom = upper = None
        threshold = stock["threshold"]
        last_op_price = stock["last_op_price"]
        if threshold and last_op_price:
            bottom, upper = compute_bands(last_op_price, threshold)

        save_price(ticker, price, bottom, upper, fetched_at=fetched_at)
        saved += 1

    return saved


def get_portfolio_timeline(cfg: dict, target_day: date) -> tuple[date, dict[date, object]]:
    """Return the earliest day to consider plus existing portfolio rows keyed by date."""
    rows = get_portfolio_history(limit=10_000)
    if rows:
        existing = {}
        for row in rows:
            row_day = parse_iso_date(row["date"])
            if row_day <= target_day:
                existing[row_day] = row
        first_day = min(existing) if existing else target_day
        return first_day, existing

    baseline = cfg.get("portfolio", {}).get("baseline_date")
    if baseline:
        return parse_iso_date(baseline), {}
    return target_day, {}


def upsert_portfolio_snapshot(
    trading_day: date,
    avg_price: float,
    roi_portfolio: float,
    sp500_price: float,
    ndx_price: float,
    sp500_base: float,
    ndx_base: float,
):
    roi_sp500 = round(sp500_price / sp500_base, 9) if sp500_base else 1.0
    roi_ndx   = round(ndx_price   / ndx_base,   9) if ndx_base   else 1.0
    upsert_portfolio_row(
        trading_day,
        avg_price or 0.0,
        roi_portfolio or 1.0,
        sp500_price,
        roi_sp500,
        ndx_price,
        roi_ndx,
    )


def job_fetch_and_detect():
    """
    Main recurring job:
      1. Retry any undelivered signals from previous cycles
      2. Fetch live prices for all tracked stocks
      3. Detect BUY/SELL signals
      4. Send email notifications if signals found
      5. Log execution
    """
    if not is_market_open():
        log_execution("main_execution", 0, True, "skipped: Market Closed")
        return

    cfg       = load_config()
    stocks    = get_all_stocks()
    tickers   = [s["ticker"] for s in stocks]
    notif_cfg = cfg.get("notifications", {})
    gsheets_url = cfg.get("data_sources", {}).get("google_sheets_prices_url", "")
    tz_name   = cfg.get("market", {}).get("timezone", "America/New_York")
    notify_buy  = notif_cfg.get("both") or notif_cfg.get("buy",  True)
    notify_sell = notif_cfg.get("both") or notif_cfg.get("sell", True)

    t0 = time.time()

    # ── FIX F-03: Retry undelivered signals from previous cycles ─────
    # get_pending_signals() is called BEFORE detect_and_save() so it only
    # contains signals from prior cycles — not the new ones about to be
    # created. This prevents double-sending within a single cycle.
    stale_pending = get_pending_signals()
    if stale_pending:
        stale_list = [dict(s) for s in stale_pending]
        if send_signals(stale_list, notify_buy, notify_sell, tz_name=tz_name):
            mark_signals_notified([s["id"] for s in stale_list])
            logger.info(
                "Delivered %d previously-pending signal(s) from prior cycle(s)",
                len(stale_list),
            )
        else:
            logger.warning(
                "%d signal(s) still undelivered — will retry next cycle",
                len(stale_list),
            )

    # ── Fetch prices ──────────────────────────────────────────────────
    t1 = time.time()
    prices = fetch_prices(tickers, gsheets_url=gsheets_url)
    fetch_ms = (time.time() - t1) * 1000
    fetched_n = sum(1 for v in prices.values() if v is not None)
    fetch_ok = fetched_n > 0
    if not fetch_ok:
        logger.warning(
            "Fetch cycle returned 0 prices for %d tickers — "
            "possible yfinance rate limit or outage.", len(tickers)
        )
    log_execution("scraper_fetch", fetch_ms, fetch_ok,
                  f"{fetched_n}/{len(tickers)} quotes")

    # ── Detect signals ────────────────────────────────────────────────
    t2 = time.time()
    new_signals = detect_and_save(prices)
    detect_ms = (time.time() - t2) * 1000
    log_execution("detect_signals", detect_ms, True, f"{len(new_signals)} signals")

    # ── Send email notifications for new signals ──────────────────────
    email_sent = False
    if new_signals:
        email_sent = send_signals(new_signals, notify_buy, notify_sell, tz_name=tz_name)
        if email_sent:
            new_ids = [s["id"] for s in new_signals if s.get("id")]
            if new_ids:
                mark_signals_notified(new_ids)

    # ── Log overall execution ─────────────────────────────────────────
    total_ms = (time.time() - t0) * 1000
    log_execution(
        "main_execution", total_ms, fetch_ok,
        f"{fetched_n} quotes, {len(new_signals)} signals, emailSent={str(email_sent).lower()}"
    )
    logger.debug("Fetch cycle complete in %.0f ms", total_ms)


def job_update_portfolio(force: bool = False):
    """
    End-of-day job: persist business-day stock closes and portfolio history.

    Args:
        force: if True, skips the is_business_day() guard so the job can be
               triggered manually from the dashboard on any day.
    """
    today = date.today()
    if not force and not is_business_day(today):
        log_execution("update_portfolio", 0, True, "skipped: not a business day")
        return

    cfg = load_config()
    benchmarks = cfg.get("benchmarks", {})
    data_sources = cfg.get("data_sources", {})
    parquet_path = data_sources.get("historical_prices_parquet", "")
    # Resolve relative paths against the project directory, not the process cwd.
    # Without this, launching the app from a different directory (e.g.
    # `python /opt/portfolio/main.py` from /home/user) silently fails to find
    # the parquet cache and falls back to yfinance for all historical data.
    if parquet_path and not Path(parquet_path).is_absolute():
        parquet_path = str(Path(__file__).parent / parquet_path)
    workbook_path = data_sources.get(
        "portfolio_workbook",
        str(Path(__file__).parent / "portafolio_de_acciones.xlsx"),
    )
    if not Path(workbook_path).expanduser().exists():
        logger.warning(
            "Portfolio workbook not found: %s — portfolio states will be empty "
            "and ROI chart may be blank. Update data_sources.portfolio_workbook in "
            "config.yaml to the correct path.",
            workbook_path,
        )
    stocks = get_all_stocks()
    stock_tickers = [stock["ticker"] for stock in stocks]
    sp500_ticker = benchmarks.get("sp500", "^GSPC")
    ndx_ticker = benchmarks.get("nasdaq100", "^NDX")
    t0 = time.time()

    sp500_base = float(get_setting("sp500_baseline", "0") or 0)
    ndx_base   = float(get_setting("ndx_baseline",   "0") or 0)

    first_day, existing_rows = get_portfolio_timeline(cfg, today)

    # Auto-derive baselines from the earliest portfolio row if still missing.
    if (not sp500_base or not ndx_base) and existing_rows:
        earliest_row = existing_rows[min(existing_rows)]
        if not sp500_base:
            sp500_base = float(earliest_row["sp500_price"] or 0)
            if sp500_base:
                set_setting("sp500_baseline", str(sp500_base))
                logger.info("Auto-set sp500_baseline = %.4f from earliest portfolio row", sp500_base)
        if not ndx_base:
            ndx_base = float(earliest_row["ndx_price"] or 0)
            if ndx_base:
                set_setting("ndx_baseline", str(ndx_base))
                logger.info("Auto-set ndx_baseline = %.4f from earliest portfolio row", ndx_base)

    if not sp500_base:
        logger.warning(
            "sp500_baseline is 0 — benchmark ROI chart will be flat. "
            "Run 'python migrate.py --xlsx ...' or set sp500_baseline in the settings table."
        )
    if not ndx_base:
        logger.warning(
            "ndx_baseline is 0 — benchmark ROI chart will be flat. "
            "Run 'python migrate.py --xlsx ...' or set ndx_baseline in the settings table."
        )

    business_days = iter_business_days(first_day, today)
    missing_days = [day for day in business_days if day not in existing_rows]
    historical_missing_days = [day for day in missing_days if day < today]

    saved_portfolio_days = 0
    saved_price_rows = 0

    benchmark_history = {sp500_ticker: {}, ndx_ticker: {}}
    stock_history = {ticker: {} for ticker in stock_tickers}

    price_start_day = first_day
    price_end_day = today

    if historical_missing_days:
        start_day = historical_missing_days[0]
        end_day = historical_missing_days[-1]
        benchmark_history = fetch_historical_prices(
            [sp500_ticker, ndx_ticker], start_day, end_day
        )

    if stock_tickers:
        stock_history = fetch_historical_prices_from_parquet(
            parquet_path, stock_tickers, price_start_day, price_end_day
        )
        missing_history = [ticker for ticker in stock_tickers if not stock_history.get(ticker)]
        if missing_history:
            fallback_history = fetch_historical_prices(missing_history, price_start_day, price_end_day)
            for ticker, day_prices in fallback_history.items():
                stock_history[ticker].update(day_prices)

    last_sp500_price = 0.0
    last_ndx_price = 0.0
    latest_existing_day = max(existing_rows) if existing_rows else None
    if latest_existing_day:
        latest_existing = existing_rows[latest_existing_day]
        last_sp500_price = float(latest_existing["sp500_price"] or 0.0)
        last_ndx_price = float(latest_existing["ndx_price"] or 0.0)

    if stock_tickers:
        gsheets_url = cfg.get("data_sources", {}).get("google_sheets_prices_url", "")
        live_prices = fetch_prices(stock_tickers, gsheets_url=gsheets_url)
        missing_today_tickers = [ticker for ticker, price in live_prices.items() if price is None]
        if missing_today_tickers:
            parquet_today = fetch_historical_prices_from_parquet(
                parquet_path, missing_today_tickers, today, today
            )
            for ticker in missing_today_tickers:
                parquet_price = parquet_today.get(ticker, {}).get(today)
                if parquet_price is not None:
                    live_prices[ticker] = parquet_price
        saved_price_rows += save_daily_close_prices(today, live_prices, stocks, cfg)
        for ticker, price in live_prices.items():
            if price is not None:
                stock_history.setdefault(ticker, {})[today] = price

    portfolio_states = load_portfolio_states(workbook_path)
    portfolio_totals = project_portfolio_totals(business_days, portfolio_states, stock_history)
    baseline_day = parse_iso_date(cfg.get("portfolio", {}).get("baseline_date", str(first_day)))
    baseline_total = portfolio_totals.get(baseline_day)

    if baseline_total is None:
        logger.warning(
            "baseline_total not found for %s — portfolio ROI will default to 1.0. "
            "Check that baseline_date in config.yaml matches a row in the workbook "
            "and that the parquet/yfinance prices are available for that date.",
            baseline_day,
        )

    bench = fetch_benchmark_prices(sp500_ticker=sp500_ticker, ndx_ticker=ndx_ticker)
    sp500_price = bench.get("sp500") or last_sp500_price
    ndx_price = bench.get("ndx") or last_ndx_price

    for trading_day in business_days:
        existing = existing_rows.get(trading_day)
        if existing:
            last_sp500_price = float(existing["sp500_price"] or last_sp500_price)
            last_ndx_price = float(existing["ndx_price"] or last_ndx_price)

        if trading_day < today and stock_tickers:
            day_prices = {
                ticker: stock_history.get(ticker, {}).get(trading_day)
                for ticker in stock_tickers
            }
            saved_price_rows += save_daily_close_prices(trading_day, day_prices, stocks, cfg)

        day_total = portfolio_totals.get(trading_day)
        if day_total is None:
            if existing:
                avg_price = float(existing["avg_price"] or 0.0)
                roi_portfolio = float(existing["roi_portfolio"] or 1.0)
            else:
                avg_price = 0.0
                roi_portfolio = 1.0
        else:
            avg_price = day_total
            roi_portfolio = round(day_total / baseline_total, 9) if baseline_total else 1.0

        if trading_day == today:
            if existing and existing["sp500_price"] and existing["ndx_price"]:
                day_sp500_price = sp500_price or float(existing["sp500_price"])
                day_ndx_price = ndx_price or float(existing["ndx_price"])
            else:
                day_sp500_price = sp500_price or last_sp500_price
                day_ndx_price = ndx_price or last_ndx_price
        elif existing and existing["sp500_price"] and existing["ndx_price"]:
            day_sp500_price = float(existing["sp500_price"])
            day_ndx_price = float(existing["ndx_price"])
        else:
            day_sp500_price = benchmark_history.get(sp500_ticker, {}).get(trading_day) or last_sp500_price
            day_ndx_price = benchmark_history.get(ndx_ticker, {}).get(trading_day) or last_ndx_price

        upsert_portfolio_snapshot(
            trading_day,
            avg_price,
            roi_portfolio,
            day_sp500_price,
            day_ndx_price,
            sp500_base,
            ndx_base,
        )
        saved_portfolio_days += 1
        last_sp500_price = day_sp500_price
        last_ndx_price = day_ndx_price

    total_ms = (time.time() - t0) * 1000
    benchmark_note = ""
    if bench.get("sp500") is None or bench.get("ndx") is None:
        benchmark_note = " (benchmark carry-forward used)"
    log_execution(
        "update_portfolio",
        total_ms,
        True,
        f"{saved_portfolio_days} portfolio day(s), {saved_price_rows} stock close(s), "
        f"S&P={sp500_price:.2f} NDX={ndx_price:.2f}{benchmark_note}"
    )


def job_prune_old_data():
    """
    Weekly maintenance job: delete old price snapshots and execution log entries.

    Keeps prices for the last 90 days (~13 tickers × 78 cycles/day × 90 days
    ≈ 91k rows max) and execution log entries for the last 30 days.
    Without periodic pruning both tables grow indefinitely.
    """
    from database import prune_old_prices, prune_execution_log
    t0 = time.time()
    prices_deleted = prune_old_prices(days_to_keep=90)
    logs_deleted   = prune_execution_log(days_to_keep=30)
    total_ms = (time.time() - t0) * 1000
    log_execution(
        "prune_old_data", total_ms, True,
        f"prices deleted: {prices_deleted}, log entries deleted: {logs_deleted}"
    )
    logger.info("Pruned %d price rows and %d log rows", prices_deleted, logs_deleted)


def start_scheduler() -> BackgroundScheduler:
    """Start the background scheduler and return the scheduler instance."""
    cfg      = load_config()
    interval = cfg.get("scheduler", {}).get("interval_minutes", 5)
    tz_name  = cfg.get("market", {}).get("timezone", "America/New_York")

    scheduler = BackgroundScheduler(timezone=pytz.timezone(tz_name))

    scheduler.add_job(
        job_fetch_and_detect,
        trigger=IntervalTrigger(minutes=interval),
        id="fetch_and_detect",
        name=f"Fetch prices every {interval} min",
        replace_existing=True,
        misfire_grace_time=60,
    )

    scheduler.add_job(
        job_update_portfolio,
        trigger=CronTrigger(
            day_of_week="mon-fri", hour=16, minute=5,
            timezone=pytz.timezone(tz_name)
        ),
        id="update_portfolio",
        name="End-of-day portfolio update",
        replace_existing=True,
    )

    scheduler.add_job(
        job_prune_old_data,
        trigger=CronTrigger(
            day_of_week="sun", hour=2, minute=0,
            timezone=pytz.timezone(tz_name)
        ),
        id="prune_old_data",
        name="Weekly DB maintenance (prune prices + log)",
        replace_existing=True,
    )

    scheduler.start()
    logger.info(
        "Scheduler started — fetch every %d min, EOD update at 16:05 ET, prune Sundays 02:00",
        interval,
    )
    return scheduler
