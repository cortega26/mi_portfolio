"""
main.py — Entry point for the Portafolio de Acciones app.

Starts two things simultaneously:
  1. APScheduler (background thread) — fetches prices, detects signals, sends emails
  2. Dash web dashboard (main thread) — serves the browser UI on port 8050

Usage:
  python main.py                  # production mode
  python main.py --debug          # debug mode (auto-reload, verbose)
  python main.py --port 8080      # custom port
  python main.py --no-scheduler   # dashboard only (no background fetching)
"""

import argparse
import logging
import logging.handlers
import signal
import sys
from pathlib import Path

# ─── Logging setup ─────────────────────────────────────────────────────────────
_log_file = Path(__file__).parent / "app.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.handlers.RotatingFileHandler(
            _log_file,
            maxBytes=5_000_000,   # 5 MB per file
            backupCount=3,        # keep app.log + app.log.1 + app.log.2 + app.log.3
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)


# ─── Stock sync ────────────────────────────────────────────────────────────────

def sync_stocks_from_config():
    """
    Ensure every stock defined in config.yaml exists in the stocks DB table.

    This closes the gap between config.yaml (human-facing config) and the
    stocks table (runtime source of truth). Before this fix, adding a stock
    to config.yaml and restarting the app had zero effect on a running system
    — the scheduler and dashboard only read from the DB.

    Uses upsert_stock with last_op_price=None so the COALESCE logic in the
    upsert preserves any existing last_op_price.  It is always safe to call
    this on startup: it will never overwrite a manually-set or
    signal-updated reference price.
    """
    from scheduler import load_config
    from database import upsert_stock
    try:
        cfg = load_config()
    except RuntimeError as exc:
        logger.warning("Could not load config.yaml for stock sync: %s", exc)
        return

    stocks_cfg = cfg.get("stocks", {})
    if not stocks_cfg:
        logger.warning("No stocks defined in config.yaml — nothing to sync.")
        return

    synced = 0
    for ticker, props in stocks_cfg.items():
        if not props:
            props = {}
        upsert_stock(
            ticker=str(ticker),
            type_=props.get("type", "signal"),
            threshold=props.get("threshold"),
            threshold2=props.get("threshold2"),
            color=props.get("color"),
            last_op_price=None,   # COALESCE in upsert preserves existing value
        )
        synced += 1

    logger.info("Synced %d stock(s) from config.yaml to DB.", synced)


# ─── Pre-flight checks ─────────────────────────────────────────────────────────

def check_env():
    from dotenv import load_dotenv
    load_dotenv()
    env_file = Path(__file__).parent / ".env"
    if not env_file.exists():
        logger.warning(".env file not found. Email notifications will be disabled.")
        logger.warning("Copy .env.example → .env and fill in your Gmail credentials.")

    db_file = Path(__file__).parent / "portfolio.db"
    if not db_file.exists():
        logger.info("No database found — initializing fresh DB …")
        from database import init_db
        init_db()
        logger.info("Database ready. Run 'python migrate.py --xlsx <file>' to import history.")
    else:
        # Always ensure the schema is up to date (runs additive migrations).
        from database import init_db
        init_db()

    # Sync stock definitions from config.yaml to the DB so that adding a stock
    # to config.yaml + restarting the app is sufficient to activate it.
    sync_stocks_from_config()


def _populate_history_if_needed():
    """
    One-time startup task: populate the portfolio + benchmark history from
    the parquet cache and Stooq if the data is missing or incomplete.
    """
    import threading

    def _do_populate():
        try:
            from database import get_conn, get_setting
            with get_conn() as conn:
                row_count = conn.execute("SELECT COUNT(*) FROM portfolio").fetchone()[0]
                zero_benchmarks = conn.execute(
                    "SELECT COUNT(*) FROM portfolio WHERE sp500_price = 0 OR sp500_price IS NULL"
                ).fetchone()[0]

            if row_count == 0:
                logger.info("Portfolio table is empty — running initial data load …")
                from scheduler import job_update_portfolio
                job_update_portfolio(force=True)
                logger.info("Initial data load complete.")

            if zero_benchmarks > 0:
                logger.info(
                    "%d portfolio row(s) have missing benchmark prices — "
                    "syncing S&P 500 / NASDAQ-100 history from Stooq …",
                    zero_benchmarks,
                )
                import sync_benchmark_history
                sync_benchmark_history.main()
                logger.info("Benchmark sync complete.")
        except Exception as exc:
            logger.error("Startup history population failed: %s", exc)

    t = threading.Thread(target=_do_populate, name="startup-populate", daemon=True)
    t.start()


def main():
    parser = argparse.ArgumentParser(description="Portafolio de Acciones App")
    parser.add_argument("--debug",        action="store_true", help="Enable debug mode")
    parser.add_argument("--port",         type=int, default=8050, help="Dashboard port (default: 8050)")
    parser.add_argument("--host",         default="127.0.0.1", help="Dashboard host (default: 127.0.0.1)")
    parser.add_argument("--no-scheduler", action="store_true", help="Start dashboard only, no background scheduler")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    check_env()

    import os
    in_reloader_child = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    scheduler = None
    if not args.no_scheduler and (not args.debug or in_reloader_child):
        from scheduler import start_scheduler
        scheduler = start_scheduler()
        logger.info("Scheduler running in background")
        _populate_history_if_needed()
    elif args.debug and not in_reloader_child:
        logger.info("Scheduler deferred — waiting for Werkzeug child process")
    else:
        logger.info("Scheduler disabled (--no-scheduler)")

    def shutdown(sig, frame):
        logger.info("Shutting down …")
        if scheduler and scheduler.running:
            scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT,  shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    from dashboard import create_app
    app = create_app()

    logger.info("Dashboard starting at http://%s:%d", args.host, args.port)
    app.run(
        debug=args.debug,
        host=args.host,
        port=args.port,
        use_reloader=args.debug,
    )


if __name__ == "__main__":
    main()
