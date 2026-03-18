"""
dashboard.py — Dash web dashboard for the portfolio tracker.

Tabs:
  1. Portfolio   — Positions panel (shares, values, cash, total) + ROI chart + KPI cards
  2. Prices      — Live prices table; color only for open positions
  3. Señales     — Signal history (BUY/SELL) + scraper health indicator
  4. Operaciones — Register purchases, sales, dividends, deposits, withdrawals
  5. Config      — Edit thresholds
"""

import logging
import threading
from datetime import datetime, date
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import pytz
import dash
from dash import dcc, html, dash_table, Input, Output, State, ctx
import dash_bootstrap_components as dbc

from database import (
    get_portfolio_history, get_latest_prices_all, get_recent_signals,
    get_recent_logs, get_all_stocks, update_threshold,
    set_setting, get_setting,
    save_operation_and_update_price,  # atomic: saves op + updates last_op_price
    get_recent_operations,
    get_cash_balance, get_share_positions, get_avg_cost_basis,
)
from portfolio_engine import load_portfolio_states

logger = logging.getLogger(__name__)

# ─── Theme constants ──────────────────────────────────────────────────────────
BG       = "#0d1117"
SURFACE  = "#161b22"
BORDER   = "#30363d"
PRIMARY  = "#2E75B6"
GREEN    = "#3fb950"
RED      = "#f85149"
AMBER    = "#d29922"
TEXT     = "#e6edf3"
MUTED    = "#8b949e"
ACCENT   = "#58a6ff"

TABLE_STYLE = {
    "backgroundColor": SURFACE,
    "color": TEXT,
    "border": f"1px solid {BORDER}",
    "fontFamily": "Arial, sans-serif",
    "fontSize": "13px",
}
TABLE_HEADER = {
    "backgroundColor": "#21262d",
    "color": MUTED,
    "fontWeight": "bold",
    "textTransform": "uppercase",
    "fontSize": "11px",
    "border": f"1px solid {BORDER}",
}
TABLE_CELL = {
    "backgroundColor": SURFACE,
    "color": TEXT,
    "border": f"1px solid {BORDER}",
    "padding": "8px 12px",
}

# ─── FIX B-03: module-level timezone for dashboard timestamps ─────────────────
# The refresh callback previously used datetime.now() (naive, server-local).
# On UTC servers that is misleading alongside ET-stamped signals.  We default
# to ET (NYSE timezone) which is the natural timezone for US market data.
_DEFAULT_DISPLAY_TZ = pytz.timezone("America/New_York")


# ─── Workbook cache (mtime-based) ─────────────────────────────────────────────
_active_tickers_cache: set[str] = set()
_active_tickers_mtime: float = 0.0
_active_tickers_lock = threading.Lock()


def _get_active_tickers() -> set[str]:
    """
    Return the set of tickers that currently have an open position.
    Result is cached and invalidated only when the workbook file changes.
    Falls back to all signal-type tickers with a known last_op_price if the
    workbook cannot be read.
    """
    global _active_tickers_cache, _active_tickers_mtime

    from scheduler import load_config
    try:
        cfg = load_config()
        workbook = cfg.get("data_sources", {}).get(
            "portfolio_workbook",
            str(Path(__file__).parent / "portafolio_de_acciones.xlsx"),
        )
        workbook_path = Path(workbook).expanduser()

        with _active_tickers_lock:
            try:
                mtime = workbook_path.stat().st_mtime
            except OSError:
                mtime = None

            if mtime and mtime == _active_tickers_mtime and _active_tickers_cache:
                return _active_tickers_cache

            if workbook_path.exists():
                states = load_portfolio_states(str(workbook_path))
                if states:
                    latest_state = states[max(states)]
                    result = {t for t, saldo in latest_state.saldos.items() if abs(saldo) > 1e-2}
                    _active_tickers_cache = result
                    _active_tickers_mtime = mtime or 0.0
                    return result
    except Exception as e:
        logger.warning("Could not determine active tickers from workbook: %s", e)

    # Fallback: all signal stocks with a last_op_price
    return {
        s["ticker"] for s in get_all_stocks()
        if s["type"] == "signal" and s["last_op_price"]
    }


# ─── Portfolio composition panel ─────────────────────────────────────────────

def build_positions_panel():
    """
    Build the live portfolio composition panel.

    Shows:
    - One row per ticker with open position: shares held, current price,
      current market value, weighted-average cost, and unrealized P&L.
    - A summary footer with total stocks value, cash balance, and grand total.

    All values are derived directly from the operations table (single source
    of truth). No workbook parsing required.
    """
    positions  = get_share_positions()    # {ticker: net_shares}
    cash       = get_cash_balance()       # float
    avg_costs  = get_avg_cost_basis()     # {ticker: avg_cost_per_share}

    # Build latest-price lookup from the most recent scraped snapshot
    latest_prices = {r["ticker"]: float(r["price"]) for r in get_latest_prices_all()}

    has_data = bool(positions) or cash != 0.0
    if not has_data:
        return html.Div(
            "Sin operaciones registradas. Registrá un depósito o compra en la "
            "pestaña Operaciones para ver la composición del portafolio aquí.",
            style={"color": MUTED, "padding": "16px 0", "fontSize": "13px"},
        )

    rows_data = []
    total_stocks_value = 0.0
    total_cost_basis   = 0.0

    for ticker in sorted(positions):
        shares   = positions[ticker]
        price    = latest_prices.get(ticker)
        avg_cost = avg_costs.get(ticker)

        mkt_value  = round(shares * price,    2) if price    is not None else None
        cost_total = round(shares * avg_cost, 2) if avg_cost is not None else None

        if mkt_value  is not None: total_stocks_value += mkt_value
        if cost_total is not None: total_cost_basis   += cost_total

        if mkt_value is not None and cost_total is not None and cost_total > 0:
            pnl     = round(mkt_value - cost_total, 2)
            pnl_pct = round((mkt_value / cost_total - 1) * 100, 2)
            sign    = "+" if pnl >= 0 else ""
            pnl_str = f"{sign}${abs(pnl):,.2f} ({sign}{pnl_pct:.1f}%)"
            pnl_sign = "pos" if pnl >= 0 else "neg"
        else:
            pnl_str  = "—"
            pnl_sign = "neutral"

        rows_data.append({
            "Ticker":         ticker,
            "Acciones":       f"{shares:,.4f}",
            "Precio Actual":  f"${price:,.2f}"    if price    is not None else "—",
            "Valor Actual":   f"${mkt_value:,.2f}" if mkt_value is not None else "—",
            "Costo Prom.":    f"${avg_cost:,.2f}" if avg_cost  is not None else "—",
            "P&L No Realiz.": pnl_str,
            "_pnl_sign":      pnl_sign,
        })

    total_portfolio = round(total_stocks_value + cash, 2)
    total_pnl       = round(total_stocks_value - total_cost_basis, 2) if total_cost_basis > 0 else None

    # ── Positions DataTable ───────────────────────────────────────────
    display_cols = [
        "Ticker", "Acciones", "Precio Actual",
        "Valor Actual", "Costo Prom.", "P&L No Realiz.",
    ]
    hidden_cols = ["_pnl_sign"]

    if rows_data:
        table = dash_table.DataTable(
            data=rows_data,
            columns=[
                *[{"name": c, "id": c} for c in display_cols],
                *[{"name": c, "id": c, "hideable": False} for c in hidden_cols],
            ],
            hidden_columns=hidden_cols,
            style_table={"overflowX": "auto", "marginBottom": "0"},
            style_header=TABLE_HEADER,
            style_cell={**TABLE_CELL, "textAlign": "right"},
            style_cell_conditional=[
                {"if": {"column_id": "Ticker"},
                 "textAlign": "left", "fontWeight": "bold", "color": ACCENT},
            ],
            style_data_conditional=[
                {"if": {"filter_query": '{_pnl_sign} = "pos"',
                        "column_id": "P&L No Realiz."},
                 "color": GREEN},
                {"if": {"filter_query": '{_pnl_sign} = "neg"',
                        "column_id": "P&L No Realiz."},
                 "color": RED},
            ],
            page_size=20,
            sort_action="native",
        )
    else:
        table = html.P(
            "Sin posiciones abiertas.",
            style={"color": MUTED, "fontSize": "13px", "padding": "8px 0"},
        )

    # ── Summary footer ────────────────────────────────────────────────
    def _summary_item(label, value_str, value_color=TEXT):
        return html.Div([
            html.Div(label, style={
                "color": MUTED, "fontSize": "10px",
                "textTransform": "uppercase", "marginBottom": "3px",
                "letterSpacing": "0.05em",
            }),
            html.Div(value_str, style={
                "color": value_color, "fontSize": "17px",
                "fontWeight": "bold", "fontVariantNumeric": "tabular-nums",
            }),
        ], style={
            "flex": "1", "textAlign": "center",
            "padding": "10px 16px",
            "borderLeft": f"1px solid {BORDER}",
        })

    # Colour the stocks value: green if unrealized profit, red if loss, neutral otherwise
    if total_pnl is not None:
        pnl_label   = f"{'+'if total_pnl >= 0 else ''}${total_pnl:,.2f}"
        stocks_color = GREEN if total_pnl >= 0 else RED
        stocks_str  = f"${total_stocks_value:,.2f}  ({pnl_label})"
    else:
        stocks_str  = f"${total_stocks_value:,.2f}"
        stocks_color = TEXT

    summary = html.Div([
        _summary_item("💼 Acciones", stocks_str,              stocks_color),
        _summary_item("💵 Efectivo",  f"${cash:,.2f}",        ACCENT),
        _summary_item("📊 Valor Total", f"${total_portfolio:,.2f}", GREEN),
    ], style={
        "display": "flex",
        "borderTop": f"1px solid {BORDER}",
        "marginTop": "0",
        "backgroundColor": "#0d1117",
        "borderRadius": "0 0 6px 6px",
    })

    return html.Div([
        html.Div([
            html.Span("COMPOSICIÓN DEL PORTAFOLIO", style={
                "color": MUTED, "fontSize": "11px",
                "textTransform": "uppercase", "letterSpacing": "0.05em",
            }),
        ], style={"marginBottom": "12px"}),
        table,
        summary,
    ], style={
        "background": SURFACE,
        "border": f"1px solid {BORDER}",
        "borderRadius": "6px",
        "padding": "16px",
        "marginBottom": "16px",
    })


# ─── Chart builders ───────────────────────────────────────────────────────────

def build_roi_chart() -> go.Figure:
    rows = get_portfolio_history(limit=5000)
    if not rows:
        return go.Figure(layout=go.Layout(
            paper_bgcolor=BG, plot_bgcolor=BG,
            annotations=[dict(
                text="No hay datos de portafolio todavía.<br>Usa el botón <b>Recalcular Histórico</b> en la pestaña Config.",
                showarrow=False, font=dict(color=MUTED, size=14),
                x=0.5, y=0.5, xref="paper", yref="paper",
            )]
        ))

    df = pd.DataFrame([dict(r) for r in rows]).sort_values("date")
    df["pct_portfolio"] = (df["roi_portfolio"] - 1) * 100
    df["pct_sp500"]     = (df["roi_sp500"]     - 1) * 100
    df["pct_ndx"]       = (df["roi_ndx"]       - 1) * 100

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=df["date"], y=df["pct_portfolio"],
        name="Mi Portafolio",
        line=dict(color=ACCENT, width=2.5),
        hovertemplate="<b>Portafolio</b>: %{y:.2f}%<br>%{x}<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=df["date"], y=df["pct_sp500"],
        name="S&P 500",
        line=dict(color=GREEN, width=1.5, dash="dash"),
        hovertemplate="<b>S&P 500</b>: %{y:.2f}%<br>%{x}<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=df["date"], y=df["pct_ndx"],
        name="NASDAQ-100",
        line=dict(color="#d2a8ff", width=1.5, dash="dot"),
        hovertemplate="<b>NASDAQ-100</b>: %{y:.2f}%<br>%{x}<extra></extra>",
    ))
    fig.add_hline(y=0, line_dash="solid", line_color=BORDER, line_width=1)
    fig.update_layout(
        paper_bgcolor=BG, plot_bgcolor=BG,
        font=dict(color=TEXT, family="Arial"),
        xaxis=dict(gridcolor="#21262d", showgrid=True, title=None),
        yaxis=dict(gridcolor="#21262d", showgrid=True, title="Ganancia / Pérdida (%)",
                   ticksuffix="%"),
        hovermode="x unified",
        legend=dict(bgcolor=SURFACE, bordercolor=BORDER, borderwidth=1,
                    orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        margin=dict(l=60, r=20, t=40, b=40),
        autosize=True,
    )
    return fig


def build_kpi_cards():
    rows = get_portfolio_history(limit=5000)
    if not rows:
        return html.Div()

    df = pd.DataFrame([dict(r) for r in rows]).sort_values("date")
    latest = df.iloc[-1]

    def pct(roi):
        v = (roi - 1) * 100
        color = GREEN if v >= 0 else RED
        sign  = "+" if v >= 0 else ""
        return html.Span(f"{sign}{v:.2f}%", style={"color": color, "fontWeight": "bold", "fontSize": "22px"})

    def card(title, value_elem, subtitle=""):
        return dbc.Col(
            html.Div([
                html.P(title, style={"color": MUTED, "fontSize": "12px", "textTransform": "uppercase",
                                     "marginBottom": "4px"}),
                value_elem,
                html.P(subtitle, style={"color": MUTED, "fontSize": "11px", "marginTop": "4px"}),
            ], style={"background": SURFACE, "border": f"1px solid {BORDER}", "borderRadius": "6px",
                      "padding": "16px", "textAlign": "center"}),
            md=3
        )

    last_date = str(latest["date"])
    return dbc.Row([
        card("ROI Portafolio", pct(latest["roi_portfolio"]), f"al {last_date}"),
        card("ROI S&P 500",    pct(latest["roi_sp500"]),     f"al {last_date}"),
        card("ROI NASDAQ-100", pct(latest["roi_ndx"]),       f"al {last_date}"),
        card("Días registrados", html.Span(str(len(df)), style={"color": ACCENT, "fontWeight": "bold",
                                                                  "fontSize": "22px"}),
             f"desde {df.iloc[0]['date']}"),
    ], className="g-3")


def build_prices_table():
    rows = get_latest_prices_all()
    if not rows:
        return html.P("No hay precios. El scheduler aún no ha hecho su primera fetch.",
                      style={"color": MUTED, "padding": "20px"})

    active_tickers = _get_active_tickers()

    data = []
    for r in rows:
        ticker    = r["ticker"]
        price     = r["price"]
        bottom    = r["bottom"]
        upper     = r["upper"]
        ref       = r["last_op_price"]
        threshold = r["threshold"]
        is_active = ticker in active_tickers

        if is_active and bottom and upper:
            if price <= bottom:
                signal = "🟢 BUY"
            elif price >= upper:
                signal = "🔴 SELL"
            else:
                signal = "⚪ Neutral"
        elif not is_active:
            signal = "— Cerrada"
        else:
            signal = "— Watch"

        pct_ref = f"{(price/ref - 1)*100:+.2f}%" if ref else "—"

        if threshold:
            threshold_pct = (threshold - 1) * 100
            umbral_str = f"{threshold_pct:.1f}%"
        else:
            umbral_str = "—"

        data.append({
            "Ticker":        ticker,
            "Precio":        f"${price:,.2f}",
            "Bottom (BUY)":  f"${bottom:,.2f}" if (is_active and bottom) else "—",
            "Upper (SELL)":  f"${upper:,.2f}"  if (is_active and upper)  else "—",
            "Señal":         signal,
            "vs Referencia": pct_ref,
            "Umbral":        umbral_str,
            "_precio_num":   price,
            "_bottom_num":   bottom or 0.0,
            "_upper_num":    upper or 0.0,
            "_active":       "1" if is_active else "0",
        })

    display_cols = ["Ticker", "Precio", "Bottom (BUY)", "Upper (SELL)",
                    "Señal", "vs Referencia", "Umbral"]
    hidden_cols  = ["_precio_num", "_bottom_num", "_upper_num", "_active"]

    return dash_table.DataTable(
        data=data,
        columns=[
            *[{"name": c, "id": c} for c in display_cols],
            *[{"name": c, "id": c, "hideable": False} for c in hidden_cols],
        ],
        hidden_columns=hidden_cols,
        style_table={"overflowX": "auto"},
        style_header=TABLE_HEADER,
        style_cell=TABLE_CELL,
        style_data_conditional=[
            {"if": {"filter_query": '{Señal} contains "BUY" && {_active} = "1"'},
             "backgroundColor": "#1a3a1a", "color": GREEN},
            {"if": {"filter_query": '{Señal} contains "SELL" && {_active} = "1"'},
             "backgroundColor": "#3a1a1a", "color": RED},
            {"if": {"filter_query": '{_active} = "0"'}, "color": MUTED},
        ],
        page_size=20,
        sort_action="native",
    )


def build_signals_table():
    logs = get_recent_logs(5)
    scraper_logs = [l for l in logs if l["function"] == "scraper_fetch"]

    if scraper_logs:
        last_fetch = scraper_logs[0]
        if last_fetch["success"]:
            health_alert = dbc.Alert(
                [html.B("✓ Scraper OK — "), f"Último fetch: {last_fetch['message']} ({last_fetch['executed_at'][:16].replace('T',' ')})"],
                color="success", className="mb-3 py-2", style={"fontSize": "12px"},
            )
        else:
            health_alert = dbc.Alert(
                [html.B("✗ Scraper falló — "), f"{last_fetch['message']} ({last_fetch['executed_at'][:16].replace('T',' ')})"],
                color="danger", className="mb-3 py-2", style={"fontSize": "12px"},
            )
    else:
        health_alert = dbc.Alert(
            "⚠ El scraper aún no ha corrido en esta sesión. ¿El mercado está abierto?",
            color="warning", className="mb-3 py-2", style={"fontSize": "12px"},
        )

    rows = get_recent_signals(50)
    if not rows:
        table = html.P("No hay señales registradas todavía.", style={"color": MUTED, "padding": "20px"})
    else:
        data = [{
            "Tipo":       r["signal_type"],
            "Ticker":     r["ticker"],
            "Precio":     f"${r['price']:,.2f}",
            "Umbral":     f"${r['threshold']:,.2f}",
            "Notificado": "✓" if r["notified"] else "✗",
            "Fecha/Hora": r["detected_at"][:16].replace("T", " "),
        } for r in rows]

        table = dash_table.DataTable(
            data=data,
            columns=[{"name": c, "id": c} for c in data[0].keys()],
            style_table={"overflowX": "auto"},
            style_header=TABLE_HEADER,
            style_cell=TABLE_CELL,
            style_data_conditional=[
                {"if": {"filter_query": '{Tipo} = "BUY"'},  "color": GREEN},
                {"if": {"filter_query": '{Tipo} = "SELL"'}, "color": RED},
            ],
            page_size=20,
            sort_action="native",
        )

    return html.Div([health_alert, table])


def build_log_table():
    rows = get_recent_logs(50)
    if not rows:
        return html.P("No hay registros de ejecución.", style={"color": MUTED, "padding": "20px"})

    data = [{
        "Función":   r["function"],
        "Duración":  f"{r['duration_ms']:.0f} ms",
        "Éxito":     "✓" if r["success"] else "✗",
        "Mensaje":   r["message"] or "",
        "Ejecutado": r["executed_at"][:16].replace("T", " "),
    } for r in rows]

    return dash_table.DataTable(
        data=data,
        columns=[{"name": c, "id": c} for c in data[0].keys()],
        style_table={"overflowX": "auto"},
        style_header=TABLE_HEADER,
        style_cell={**TABLE_CELL, "maxWidth": "340px", "overflow": "hidden",
                    "textOverflow": "ellipsis"},
        style_data_conditional=[
            {"if": {"filter_query": '{Éxito} = "✗"'}, "color": RED},
            {"if": {"filter_query": '{Mensaje} contains "skipped"'}, "color": MUTED},
        ],
        page_size=25,
        sort_action="native",
    )


def build_config_panel():
    stocks = get_all_stocks()

    rows = []
    for s in stocks:
        reference_price = s["last_op_price"]
        threshold       = s["threshold"]

        if reference_price and threshold:
            buy_band  = reference_price / threshold
            sell_band = reference_price * threshold
            bands_text = f"BUY ≤ ${buy_band:,.2f}  |  SELL ≥ ${sell_band:,.2f}"
        else:
            bands_text = "— Sin bandas (falta precio o umbral)"

        threshold_pct = round((threshold - 1) * 100, 2) if threshold else ""

        rows.append(
            dbc.Row([
                dbc.Col(
                    html.Span(s["ticker"],
                              style={"color": s["color"] or ACCENT,
                                     "fontWeight": "bold", "fontSize": "14px"}),
                    md=1,
                ),
                dbc.Col([
                    html.Label("Precio última op.",
                               style={"color": MUTED, "fontSize": "10px",
                                      "textTransform": "uppercase",
                                      "marginBottom": "2px", "display": "block"}),
                    html.Div(
                        f"${reference_price:,.2f}" if reference_price else "— Sin dato",
                        style={
                            "color": TEXT if reference_price else MUTED,
                            "fontSize": "13px",
                            "padding": "6px 12px",
                            "border": f"1px solid {BORDER}",
                            "borderRadius": "4px",
                            "background": "#0d1117",
                            "fontVariantNumeric": "tabular-nums",
                        },
                        title="Editar en la pestaña Operaciones",
                    ),
                ], md=3),
                dbc.Col([
                    html.Label("Umbral (%)",
                               style={"color": MUTED, "fontSize": "10px",
                                      "textTransform": "uppercase",
                                      "marginBottom": "2px", "display": "block"}),
                    dbc.Input(
                        id={"type": "threshold-input", "ticker": s["ticker"]},
                        type="number", step=0.1, min=0.1, max=50,
                        value=threshold_pct,
                        placeholder="ej: 5 → ±5%",
                        style={"background": "#21262d", "color": TEXT,
                               "border": f"1px solid {BORDER}", "fontSize": "13px"},
                        debounce=True,
                    ),
                ], md=2),
                dbc.Col(
                    html.Span(bands_text,
                              id={"type": "bands-display", "ticker": s["ticker"]},
                              style={"color": MUTED, "fontSize": "12px"}),
                    md=6,
                ),
            ], className="mb-3 align-items-end")
        )

    return html.Div([
        html.H6("Configuración de bandas BUY / SELL",
                style={"color": MUTED, "marginBottom": "4px",
                       "textTransform": "uppercase", "fontSize": "11px"}),
        html.P(
            "El precio de la última operación (compra o venta) y el umbral (%) determinan "
            "cuándo se dispara una señal. Ejemplo: precio $100, umbral 5% → BUY ≤ $95.24, SELL ≥ $105.00. "
            "Para actualizar el precio de referencia, registrá una operación en la pestaña ➡️ Operaciones.",
            style={"color": MUTED, "fontSize": "12px", "marginBottom": "20px"},
        ),
        *rows,
        dbc.Button("💾 Guardar umbrales", id="save-ref-prices", color="primary",
                   style={"marginTop": "12px", "marginRight": "12px"}),
        html.Div(id="save-feedback",
                 style={"color": GREEN, "marginTop": "8px", "fontSize": "13px"}),
    ])


def build_operations_table():
    """Build the operations history DataTable."""
    rows = get_recent_operations(100)
    if not rows:
        return html.P("No hay operaciones registradas todavía.",
                      style={"color": MUTED, "padding": "10px"})

    op_type_colors = {
        "COMPRA":    GREEN,
        "VENTA":     RED,
        "DIVIDENDO": AMBER,
        "DEPÓSITO":  ACCENT,
        "RETIRO":    MUTED,
    }

    data = [{
        "Fecha":    r["date"],
        "Tipo":     r["op_type"],
        "Ticker":   r["ticker"] or "—",
        "Acciones": f"{r['shares']:,.4f}" if r["shares"] else "—",
        "Precio":   f"${r['price']:,.2f}"  if r["price"]  else "—",
        "Monto":    f"${r['amount']:,.2f}" if r["amount"] else "—",
        "Notas":    r["notes"] or "",
    } for r in rows]

    return dash_table.DataTable(
        data=data,
        columns=[{"name": c, "id": c} for c in data[0].keys()],
        style_table={"overflowX": "auto"},
        style_header=TABLE_HEADER,
        style_cell={**TABLE_CELL, "maxWidth": "200px",
                    "overflow": "hidden", "textOverflow": "ellipsis"},
        style_data_conditional=[
            *[
                {"if": {"filter_query": f'{{Tipo}} = "{t}"'}, "color": c}
                for t, c in op_type_colors.items()
            ],
        ],
        page_size=20,
        sort_action="native",
    )


def _build_operations_form() -> html.Div:
    """Form layout for the Operaciones tab."""
    stocks = get_all_stocks()
    ticker_options = [
        {"label": s["ticker"], "value": s["ticker"]}
        for s in stocks
    ]

    op_type_options = [
        {"label": "📈 Compra",    "value": "COMPRA"},
        {"label": "📉 Venta",     "value": "VENTA"},
        {"label": "💵 Dividendo", "value": "DIVIDENDO"},
        {"label": "💰 Depósito",  "value": "DEPÓSITO"},
        {"label": "🏧 Retiro",    "value": "RETIRO"},
    ]

    input_style = {
        "background": "#21262d", "color": TEXT,
        "border": f"1px solid {BORDER}", "fontSize": "13px",
    }
    label_style = {
        "color": MUTED, "fontSize": "11px",
        "textTransform": "uppercase", "marginBottom": "4px",
    }

    return html.Div([
        html.H6("Registrar operación",
                style={"color": MUTED, "marginBottom": "8px",
                       "textTransform": "uppercase", "fontSize": "11px"}),
        html.P(
            "Ingresá acciones + precio (→ calcula monto) "
            "o monto + precio (→ calcula acciones). "
            "Los tres campos se pueden completar manualmente.",
            style={"color": MUTED, "fontSize": "11px", "marginBottom": "12px"},
        ),
        dbc.Row([
            dbc.Col([
                html.Label("Fecha *", style=label_style),
                dbc.Input(
                    id="op-date", type="date",
                    value=date.today().isoformat(),
                    style=input_style,
                ),
            ], md=2),
            dbc.Col([
                html.Label("Tipo *", style=label_style),
                dbc.Select(
                    id="op-type",
                    options=op_type_options,
                    value="COMPRA",
                    style={**input_style, "cursor": "pointer"},
                ),
            ], md=2),
            dbc.Col([
                html.Label("Ticker", style=label_style),
                dbc.Select(
                    id="op-ticker",
                    options=[{"label": "— Seleccionar —", "value": ""}]
                            + ticker_options,
                    value="",
                    style={**input_style, "cursor": "pointer"},
                ),
            ], md=2),
            dbc.Col([
                html.Label("Acciones (opcional)", style=label_style),
                dbc.Input(
                    id="op-shares", type="number", min=0, step=0.0001,
                    placeholder="0.0000",
                    style=input_style,
                ),
            ], md=2),
            dbc.Col([
                html.Label("Precio / acción", style=label_style),
                dbc.Input(
                    id="op-price", type="number", min=0, step=0.01,
                    placeholder="0.00",
                    style=input_style,
                ),
            ], md=2),
            dbc.Col([
                html.Label("Monto total USD (opcional)", style=label_style),
                dbc.Input(
                    id="op-amount", type="number", min=0, step=0.01,
                    placeholder="auto",
                    style=input_style,
                ),
            ], md=2),
        ], className="mb-3"),
        dbc.Row([
            dbc.Col([
                html.Label("Notas", style=label_style),
                dbc.Input(
                    id="op-notes", type="text",
                    placeholder="Opcional…",
                    style=input_style,
                ),
            ], md=8),
            dbc.Col([
                html.Label("\u00a0", style={**label_style, "display": "block"}),
                dbc.Button("💾 Guardar operación", id="btn-save-op",
                           color="primary", style={"width": "100%"}),
            ], md=4),
        ], className="mb-3"),
        html.Div(id="op-feedback",
                 style={"marginTop": "8px", "fontSize": "13px"}),
        html.Hr(style={"borderColor": BORDER, "marginTop": "20px", "marginBottom": "16px"}),
        html.H6("Historial de operaciones",
                style={"color": MUTED, "marginBottom": "12px",
                       "textTransform": "uppercase", "fontSize": "11px"}),
        html.Div(id="operations-table"),
    ], style={"background": SURFACE, "border": f"1px solid {BORDER}",
              "borderRadius": "6px", "padding": "24px"})


# ─── App layout ───────────────────────────────────────────────────────────────

def create_app() -> dash.Dash:
    app = dash.Dash(
        __name__,
        external_stylesheets=[dbc.themes.DARKLY],
        title="Portafolio de Acciones",
        suppress_callback_exceptions=True,
        update_title=None,
    )

    app.layout = html.Div(
        style={"backgroundColor": BG, "minHeight": "100vh",
               "fontFamily": "Arial, sans-serif"},
        children=[

        dcc.Interval(id="interval", interval=60_000, n_intervals=0),

        # ── Header ────────────────────────────────────────────────────
        html.Div([
            dbc.Container([
                dbc.Row([
                    dbc.Col(html.H1("📊 Portafolio de Acciones",
                                    style={"color": TEXT, "fontSize": "20px", "margin": 0,
                                           "fontWeight": "bold"}), md=6),
                    dbc.Col(html.Div([
                        html.Span("● ", style={"color": GREEN, "fontSize": "10px"}),
                        html.Span(id="last-update", style={"color": MUTED, "fontSize": "13px"}),
                    ], style={"textAlign": "right", "lineHeight": "40px"}), md=6),
                ], align="center"),
            ], fluid=True),
        ], style={"background": SURFACE, "borderBottom": f"1px solid {BORDER}",
                  "padding": "10px 0", "marginBottom": "20px"}),

        # ── Main content ──────────────────────────────────────────────
        dbc.Container([

            dbc.Tabs(id="tabs", active_tab="tab-portfolio", children=[

                # ── Portfolio tab ─────────────────────────────────────
                dbc.Tab(label="📈 Portfolio", tab_id="tab-portfolio",
                        tab_style={"color": MUTED},
                        active_label_style={"color": TEXT}, children=[
                    html.Div(style={"paddingTop": "20px"}, children=[
                        # KPI ROI cards
                        html.Div(id="kpi-cards", style={"marginBottom": "16px"}),
                        # Positions: shares, values, cash, total  ← NEW
                        html.Div(id="positions-panel"),
                        # ROI vs benchmarks chart
                        html.Div(
                            style={
                                "background": SURFACE,
                                "border": f"1px solid {BORDER}",
                                "borderRadius": "6px",
                                "padding": "16px",
                                "height": "calc(100vh - 420px)",
                                "minHeight": "350px",
                            },
                            children=[
                                html.P("ROI vs Benchmarks",
                                       style={"color": MUTED, "fontSize": "12px",
                                              "textTransform": "uppercase",
                                              "marginBottom": "8px"}),
                                dcc.Graph(
                                    id="roi-chart",
                                    config={"displayModeBar": False},
                                    style={"height": "calc(100% - 28px)"},
                                    responsive=True,
                                ),
                            ]
                        ),
                    ]),
                ]),

                # ── Prices tab ────────────────────────────────────────
                dbc.Tab(label="💰 Precios", tab_id="tab-prices",
                        tab_style={"color": MUTED},
                        active_label_style={"color": TEXT}, children=[
                    html.Div(style={"paddingTop": "20px"}, children=[
                        html.Div(id="prices-table"),
                    ]),
                ]),

                # ── Signals tab ───────────────────────────────────────
                dbc.Tab(label="🔔 Señales", tab_id="tab-signals",
                        tab_style={"color": MUTED},
                        active_label_style={"color": TEXT}, children=[
                    html.Div(style={"paddingTop": "20px"}, children=[
                        dbc.Row([
                            dbc.Col(html.Div(id="signals-table"), md=8),
                            dbc.Col(html.Div([
                                html.H6("Log de ejecución reciente",
                                        style={"color": MUTED, "textTransform": "uppercase",
                                               "fontSize": "11px"}),
                                html.Div(id="log-table"),
                            ]), md=4),
                        ], className="g-4"),
                    ]),
                ]),

                # ── Operaciones tab ───────────────────────────────────
                dbc.Tab(label="📋 Operaciones", tab_id="tab-operaciones",
                        tab_style={"color": MUTED},
                        active_label_style={"color": TEXT}, children=[
                    html.Div(style={"paddingTop": "20px"}, children=[
                        _build_operations_form(),
                    ]),
                ]),

                # ── Config tab ────────────────────────────────────────
                dbc.Tab(label="⚙️ Config", tab_id="tab-config",
                        tab_style={"color": MUTED},
                        active_label_style={"color": TEXT}, children=[
                    html.Div(style={"paddingTop": "20px"}, children=[
                        html.Div(
                            style={"background": SURFACE, "border": f"1px solid {BORDER}",
                                   "borderRadius": "6px", "padding": "24px"},
                            children=[build_config_panel()]
                        ),
                    ]),
                ]),

            ], style={"borderBottom": f"1px solid {BORDER}"}),

        ], fluid=True, style={"paddingBottom": "40px"}),
    ])

    # ─── Callbacks ────────────────────────────────────────────────────────────

    @app.callback(
        Output("last-update",      "children"),
        Output("kpi-cards",        "children"),
        Output("positions-panel",  "children"),    # NEW
        Output("roi-chart",        "figure"),
        Output("prices-table",     "children"),
        Output("signals-table",    "children"),
        Output("log-table",        "children"),
        Output("operations-table", "children"),
        Input("interval",          "n_intervals"),
    )
    def refresh(_):
        # FIX B-03: use an explicit timezone (ET) instead of naive datetime.now()
        # to avoid showing UTC time on servers not running in America/New_York.
        now = datetime.now(_DEFAULT_DISPLAY_TZ).strftime("%H:%M:%S %Z")
        return (
            f"Última actualización: {now}",
            build_kpi_cards(),
            build_positions_panel(),
            build_roi_chart(),
            build_prices_table(),
            build_signals_table(),
            build_log_table(),
            build_operations_table(),
        )

    @app.callback(
        Output("save-feedback", "children"),
        Input("save-ref-prices", "n_clicks"),
        State({"type": "threshold-input",  "ticker": dash.ALL}, "value"),
        State({"type": "threshold-input",  "ticker": dash.ALL}, "id"),
        prevent_initial_call=True,
    )
    def save_config(n_clicks, thr_values, thr_ids):
        if not n_clicks:
            return ""
        saved_thresholds = 0
        errors = []

        for val, id_dict in zip(thr_values, thr_ids):
            ticker = id_dict["ticker"]
            if val is None or str(val).strip() == "":
                continue
            try:
                pct = float(val)
            except (ValueError, TypeError):
                errors.append(f"{ticker}: valor inválido '{val}'")
                continue
            if pct <= 0:
                errors.append(f"{ticker}: el umbral debe ser > 0")
                continue
            multiplier = 1 + pct / 100
            update_threshold(ticker, multiplier)
            saved_thresholds += 1

        if errors:
            return f"⚠ Errores: {'; '.join(errors)}"
        return (f"✓ Guardado: {saved_thresholds} umbral(es)" if saved_thresholds
                else "Sin cambios.")

    # ─── Operations callbacks ──────────────────────────────────────────────────

    @app.callback(
        Output("op-amount", "value"),
        Input("op-shares", "value"),
        Input("op-price",  "value"),
        State("op-amount", "value"),
        prevent_initial_call=True,
    )
    def autocalc_amount(shares, price, current_amount):
        """Auto-fill amount from shares × price (only when amount is empty)."""
        if shares is not None and price is not None and current_amount is None:
            try:
                return round(float(shares) * float(price), 2)
            except (ValueError, TypeError):
                pass
        return dash.no_update

    @app.callback(
        Output("op-shares", "value"),
        Input("op-amount", "value"),
        Input("op-price",  "value"),
        State("op-shares", "value"),
        prevent_initial_call=True,
    )
    def autocalc_shares(amount, price, current_shares):
        """Auto-fill shares from amount ÷ price (only when shares is empty)."""
        if amount is not None and price is not None and current_shares is None:
            try:
                p = float(price)
                if p > 0:
                    return round(float(amount) / p, 6)
            except (ValueError, TypeError):
                pass
        return dash.no_update

    @app.callback(
        Output("op-feedback",      "children"),
        Output("op-feedback",      "style"),
        Output("operations-table", "children", allow_duplicate=True),
        Output("positions-panel",  "children", allow_duplicate=True),  # NEW: live update
        Input("btn-save-op",  "n_clicks"),
        State("op-date",      "value"),
        State("op-type",      "value"),
        State("op-ticker",    "value"),
        State("op-shares",    "value"),
        State("op-price",     "value"),
        State("op-amount",    "value"),
        State("op-notes",     "value"),
        prevent_initial_call=True,
    )
    def register_operation(n_clicks, op_date, op_type, ticker,
                           shares, price, amount, notes):
        """
        Save a new operation and immediately refresh the operations table and
        portfolio composition panel.

        Uses save_operation_and_update_price() so that saving the operation
        and updating last_op_price for COMPRA/VENTA happen in a single
        atomic SQLite transaction (fixes the non-atomic two-step pattern).
        """
        error_style = {"marginTop": "10px", "fontSize": "13px", "color": RED}
        ok_style    = {"marginTop": "10px", "fontSize": "13px", "color": GREEN}
        no_pos_upd  = dash.no_update

        if not n_clicks:
            return "", {}, dash.no_update, no_pos_upd

        # dbc.Select returns "" for the placeholder; treat as None
        ticker = ticker or None

        # ── Validation ───────────────────────────────────────────────
        if not op_date:
            return "Fecha requerida.", error_style, dash.no_update, no_pos_upd

        if op_type in ("COMPRA", "VENTA") and not ticker:
            return "Seleccioná un ticker para Compra/Venta.", error_style, dash.no_update, no_pos_upd

        if op_type in ("COMPRA", "VENTA") and price is None:
            return "Ingresá el precio por acción.", error_style, dash.no_update, no_pos_upd

        if op_type in ("COMPRA", "VENTA") and shares is None and amount is None:
            return "Ingresá acciones o monto total.", error_style, dash.no_update, no_pos_upd

        if op_type in ("DEPÓSITO", "RETIRO", "DIVIDENDO") and amount is None:
            return f"Ingresá el monto para {op_type}.", error_style, dash.no_update, no_pos_upd

        # ── Type coercion ─────────────────────────────────────────────
        try:
            shares_val = float(shares) if shares is not None else None
            price_val  = float(price)  if price  is not None else None
            amount_val = float(amount) if amount is not None else None
        except (ValueError, TypeError) as exc:
            return f"Valor numérico inválido: {exc}", error_style, dash.no_update, no_pos_upd

        # ── Bidirectional computation ─────────────────────────────────
        if shares_val is not None and price_val is not None and amount_val is None:
            amount_val = round(shares_val * price_val, 2)
        elif amount_val is not None and price_val is not None and shares_val is None:
            if price_val > 0:
                shares_val = round(amount_val / price_val, 6)

        try:
            op_date_obj = datetime.strptime(op_date, "%Y-%m-%d").date()
        except ValueError:
            return "Fecha inválida.", error_style, dash.no_update, no_pos_upd

        # ── FIX F-04: Atomic save (operation row + last_op_price) ────
        # save_operation_and_update_price() writes both records in a single
        # SQLite transaction so a crash between them cannot leave
        # last_op_price stale while the operation row already exists.
        try:
            save_operation_and_update_price(
                op_date=op_date_obj,
                op_type=op_type,
                ticker=ticker,
                shares=shares_val,
                price=price_val,
                amount=amount_val,
                notes=notes or None,
            )
        except ValueError as exc:
            return str(exc), error_style, dash.no_update, no_pos_upd

        amount_display = f"${amount_val:,.2f}" if amount_val is not None else "—"
        msg = f"✓ {op_type} registrada: {ticker or '—'} — {amount_display}"
        return (
            msg,
            ok_style,
            build_operations_table(),
            build_positions_panel(),   # immediately reflect the new operation
        )

    return app
