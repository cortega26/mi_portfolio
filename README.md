# Portafolio de Acciones — Python App

Reemplazo completo del Google Sheet en Python. Scraping vía Yahoo Finance,
señales BUY/SELL, notificaciones por Gmail, y dashboard web estilo Bloomberg.

## Arquitectura

```
portfolio_app/
├── main.py          # Punto de entrada (scheduler + dashboard)
├── database.py      # SQLite — reemplaza todas las hojas del Sheet
├── scraper.py       # yfinance — reemplaza GOOGLEFINANCE() y scraping
├── signals.py       # Lógica BUY/SELL
├── notifier.py      # Gmail SMTP
├── scheduler.py     # APScheduler — reemplaza Google Apps Script triggers
├── migrate.py       # Migración del xlsx histórico
├── dashboard.py     # Dash web dashboard
├── config.yaml      # Configuración de stocks, umbrales, scheduler
├── .env             # Credenciales (NO commitear)
└── portfolio.db     # Base de datos SQLite (se crea automáticamente)
```

## Instalación

```bash
# 1. Crear entorno virtual
python3 -m venv venv
source venv/bin/activate

# 2. Instalar dependencias
pip install -r requirements.txt

# 3. Configurar credenciales
cp .env.example .env
nano .env   # Llenar GMAIL_USER, GMAIL_APP_PASSWORD, NOTIFY_RECIPIENT
```

### Crear un App Password de Gmail

1. Ir a [Google Account → Security](https://myaccount.google.com/security)
2. Activar verificación en 2 pasos (si no está activa)
3. Ir a **App Passwords**
4. Crear contraseña para "Mail" → copiar las 16 letras al `.env`

## Migración del historial

```bash
# Vista previa (no escribe nada)
python migrate.py --xlsx /ruta/a/Portafolio_de_Acciones.xlsx --dry-run

# Migración completa
python migrate.py --xlsx /ruta/a/Portafolio_de_Acciones.xlsx
```

Importa:
- Configuración de stocks y umbrales (hoja Datos)
- Festivos de mercado (hoja Holidays)  
- Historial de ROI (hoja Portafolio)
- Configuración de notificaciones (hoja Config)

## Configuración de precios de referencia

El precio de referencia es el precio de la **última operación ejecutada** (BUY o SELL). Las bandas de señal se calculan desde ese valor:

```
BUY  cuando precio_live ≤ last_op_price / umbral
SELL cuando precio_live ≥ last_op_price × umbral
```

`last_op_price` se almacena en la tabla `stocks` y se actualiza **automáticamente** cada vez que una señal dispara, de modo que el siguiente ciclo calcula las bandas desde el nuevo precio de operación.

**Cómo establecer el valor inicial:**

**Opción A** — Registrar una operación en la pestaña Operaciones del dashboard:
el sistema actualiza `last_op_price` automáticamente al guardar.

**Opción B** — Directamente en SQLite:
```sql
UPDATE stocks SET last_op_price = 185.50 WHERE ticker = 'AAPL';
```

Hasta que `last_op_price` tenga un valor, no se generarán señales BUY/SELL para ese ticker.

## Lanzar la app

```bash
# Modo normal (scheduler + dashboard)
python main.py

# Solo dashboard (sin scraping en background)
python main.py --no-scheduler

# Modo debug con recarga automática
python main.py --debug

# Puerto personalizado
python main.py --port 8080
```

Abre el browser en: **http://127.0.0.1:8050**

## Lógica de señales

| Condición | Señal |
|-----------|-------|
| `precio ≤ last_op_price / umbral` | **BUY** — el precio cayó por debajo del umbral inferior |
| `precio ≥ last_op_price × umbral` | **SELL** — el precio subió por encima del umbral superior |

Ejemplo con AAPL (umbral=1.02, last_op_price=$200):
- BUY si precio ≤ $196.08 (cayó ~2% bajo referencia)
- SELL si precio ≥ $204.00 (subió ~2% sobre referencia)

Cuando una señal dispara, `last_op_price` se actualiza al precio actual de forma **atómica** (señal + actualización en la misma transacción SQLite), de modo que el siguiente ciclo recalcula las bandas desde el nuevo valor.

## Stocks watchlist vs signal

- **signal**: genera alertas BUY/SELL (AAPL, AMD, AMZN, etc.)
- **watch**: solo se monitorea el precio, sin alertas (SPY, LRCX, TSLA)

Cambiar en `config.yaml` → campo `type`.

## Mantenimiento automático de la base de datos

El scheduler incluye un job de limpieza que corre cada **domingo a las 02:00 ET**:
- Elimina snapshots de precios con más de 90 días (~91k filas máximo para 13 tickers)
- Elimina entradas del log de ejecución con más de 30 días

Sin esta poda, ambas tablas crecen indefinidamente (~255k filas/año en `prices`).
Para ejecutar la limpieza manualmente:

```python
from database import prune_old_prices, prune_execution_log
prune_old_prices(days_to_keep=90)
prune_execution_log(days_to_keep=30)
```

## Cron alternativo (sin dejar la app corriendo)

Si prefieres correr el scraping con cron del sistema en vez del scheduler interno:

```bash
# Agregar a crontab (crontab -e)
# Cada 5 minutos de lunes a viernes, 9:30–16:05 ET
*/5 9-16 * * 1-5 /ruta/venv/bin/python /ruta/portfolio_app/scheduler.py --once
```

Para esto, añade el flag `--once` a `scheduler.py` (ejecuta una sola vez y sale).

## Dependencias principales

| Paquete | Versión | Uso |
|---------|---------|-----|
| dash | 2.17 | Dashboard web |
| dash-bootstrap-components | 1.6 | Tema oscuro |
| plotly | 5.22 | Gráficos |
| yfinance | 0.2.40 | Precios Yahoo Finance |
| apscheduler | 3.10 | Scheduler en background |
| openpyxl | 3.1 | Leer el xlsx para migración |

## Diferencias vs Google Sheets

| Google Sheets | Python App |
|---------------|------------|
| GOOGLEFINANCE() | yfinance (Yahoo Finance) |
| Scraping column | yfinance (misma fuente) |
| Google Apps Script triggers | APScheduler |
| Hojas xlsx | SQLite (portfolio.db) |
| GF_CACHE sheet | No necesario (yfinance es directo) |
| Gráficos (Gráficos sheet) | Dash + Plotly (interactivos) |
| Input sheet (nunca usado) | Panel Config del dashboard |
