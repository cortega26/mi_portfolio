"""
notifier.py — Gmail email notifications for BUY/SELL signals.

Uses Gmail SMTP with an App Password (stored in .env).
How to create an App Password:
  Google Account → Security → 2-Step Verification → App Passwords
"""

import os
import smtplib
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
import pytz
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

GMAIL_USER       = os.getenv("GMAIL_USER", "")
GMAIL_PASSWORD   = os.getenv("GMAIL_APP_PASSWORD", "")
NOTIFY_RECIPIENT = os.getenv("NOTIFY_RECIPIENT", GMAIL_USER)

# FIX C-05: timezone for email timestamps.
# Reads from config if possible; falls back to America/New_York (NYSE timezone).
_DEFAULT_TZ = "America/New_York"

SIGNAL_COLORS = {
    "BUY":  {"bg": "#1a3a1a", "accent": "#3fb950", "emoji": "📈"},
    "SELL": {"bg": "#3a1a1a", "accent": "#f85149", "emoji": "📉"},
}


def _local_now_str(tz_name: str = _DEFAULT_TZ) -> str:
    """Return current time formatted in the given timezone."""
    try:
        tz = pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        tz = pytz.timezone(_DEFAULT_TZ)
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")


def _build_html(signals: list[dict], tz_name: str = _DEFAULT_TZ) -> str:
    rows = ""
    for s in signals:
        c = SIGNAL_COLORS.get(s["signal_type"], SIGNAL_COLORS["BUY"])
        pct = s.get("pct_from_ref", 0)
        pct_str = f"{'+' if pct >= 0 else ''}{pct:.2f}%"
        rows += f"""
        <tr style="border-bottom:1px solid #30363d;">
          <td style="padding:10px 14px;font-weight:bold;color:{c['accent']};font-size:15px;">
            {c['emoji']} {s['signal_type']}
          </td>
          <td style="padding:10px 14px;color:#e6edf3;font-size:15px;font-weight:bold;">{s['ticker']}</td>
          <td style="padding:10px 14px;color:#e6edf3;">${s['price']:.2f}</td>
          <td style="padding:10px 14px;color:{c['accent']};">${s['threshold']:.2f}</td>
          <td style="padding:10px 14px;color:{'#3fb950' if pct >= 0 else '#f85149'};">{pct_str}</td>
        </tr>"""

    # FIX C-05: use timezone-aware timestamp instead of naive datetime.now()
    now = _local_now_str(tz_name)
    return f"""
    <html><body style="background:#0d1117;font-family:Arial,sans-serif;margin:0;padding:20px;">
      <div style="max-width:600px;margin:0 auto;background:#161b22;border:1px solid #30363d;
                  border-radius:8px;overflow:hidden;">

        <div style="background:#1F4E79;padding:20px 24px;">
          <h2 style="color:#fff;margin:0;font-size:18px;">
            🔔 Portafolio de Acciones — {len(signals)} señal{'es' if len(signals) != 1 else ''}
          </h2>
          <p style="color:#a8c4d8;margin:4px 0 0;font-size:13px;">{now}</p>
        </div>

        <table style="width:100%;border-collapse:collapse;">
          <thead>
            <tr style="background:#21262d;">
              <th style="padding:8px 14px;text-align:left;color:#8b949e;font-size:12px;text-transform:uppercase;">Señal</th>
              <th style="padding:8px 14px;text-align:left;color:#8b949e;font-size:12px;text-transform:uppercase;">Ticker</th>
              <th style="padding:8px 14px;text-align:left;color:#8b949e;font-size:12px;text-transform:uppercase;">Precio</th>
              <th style="padding:8px 14px;text-align:left;color:#8b949e;font-size:12px;text-transform:uppercase;">Umbral</th>
              <th style="padding:8px 14px;text-align:left;color:#8b949e;font-size:12px;text-transform:uppercase;">vs Referencia</th>
            </tr>
          </thead>
          <tbody>{rows}</tbody>
        </table>

        <div style="padding:16px 24px;border-top:1px solid #30363d;">
          <p style="color:#6e7681;font-size:12px;margin:0;">
            Portafolio de Acciones App &mdash; señales automáticas.<br>
            Para ajustar umbrales, modifica config.yaml o usa el dashboard.
          </p>
        </div>
      </div>
    </body></html>"""


def send_signals(signals: list[dict], notify_buy: bool = True, notify_sell: bool = True,
                 tz_name: str = _DEFAULT_TZ) -> bool:
    """
    Send an email for the given list of signal dicts.
    Filters by type based on notification settings.
    Returns True if email was sent successfully.
    """
    if not GMAIL_USER or not GMAIL_PASSWORD:
        logger.error("Gmail credentials not configured. Check your .env file.")
        return False

    filtered = [
        s for s in signals
        if (notify_buy and s["signal_type"] == "BUY") or
           (notify_sell and s["signal_type"] == "SELL")
    ]
    if not filtered:
        return False

    buy_count  = sum(1 for s in filtered if s["signal_type"] == "BUY")
    sell_count = sum(1 for s in filtered if s["signal_type"] == "SELL")
    subject_parts = []
    if buy_count:
        subject_parts.append(f"📈 {buy_count} BUY")
    if sell_count:
        subject_parts.append(f"📉 {sell_count} SELL")
    subject = "Portafolio: " + " · ".join(subject_parts)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = GMAIL_USER
    msg["To"]      = NOTIFY_RECIPIENT

    plain_lines = [f"{s['signal_type']}: {s['ticker']} @ ${s['price']:.2f}" for s in filtered]
    msg.attach(MIMEText("\n".join(plain_lines), "plain"))
    msg.attach(MIMEText(_build_html(filtered, tz_name), "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(GMAIL_USER, GMAIL_PASSWORD)
            smtp.sendmail(GMAIL_USER, NOTIFY_RECIPIENT, msg.as_string())
        logger.info("Email sent: %s", subject)
        return True
    except smtplib.SMTPAuthenticationError:
        logger.error("Gmail authentication failed. Verify GMAIL_USER and GMAIL_APP_PASSWORD in .env")
        return False
    except Exception as e:
        logger.error("Failed to send email: %s", e)
        return False
