# Auditoría Técnica — Portafolio de Acciones App
**Fecha:** 2026-03-17 | **Revisado por:** Claude Sonnet 4.6 | **Nivel:** Deep Technical Audit

---

## 1. Executive Summary

El proyecto es un rastreador de portafolio de acciones personales bien estructurado que migra con éxito un workbook de Google Sheets a una stack Python (SQLite + APScheduler + Dash/Plotly). La separación de módulos es clara, la lógica de señales está razonablemente documentada, y el dashboard es funcional. Para uso personal de un solo usuario, el proyecto cumple su propósito.

Sin embargo, hay **cuatro problemas de corrección que importan seriamente** antes de confiar en las señales para decisiones reales:

1. El precio de referencia (`last_op_price`) puede corromperse de forma permanente si yfinance devuelve un precio erróneo en el momento exacto en que dispara una señal.
2. Los precios históricos se obtienen **sin ajuste por splits** (`auto_adjust=False`), lo que produce proyecciones de portafolio incorrectas para cualquier acción que haya tenido un split desde la fecha baseline.
3. Las rutas absolutas de archivos (`/home/carlos/...`) están hardcodeadas en `config.yaml`, causando fallos silenciosos en cualquier entorno diferente.
4. El marcado masivo de señales como notificadas puede marcar señales que nunca fueron enviadas por email.

El resto de los problemas son de calidad media o baja: redundancias DRY, pequeñas fragilidades de parseo, eficiencia, y ausencia total de tests. El código es **funcional pero frágil**, no está listo para ser la única fuente de verdad para decisiones de trading.

---

## 2. Highest-Risk Findings

---

### F-01 — Corrupción permanente de `last_op_price` por precio inválido de yfinance
**Severidad: High**

**Por qué importa:** `last_op_price` es el único ancla de todas las bandas BUY/SELL. Si se corrompe, todas las señales futuras de ese ticker serán incorrectas de forma permanente hasta intervención manual.

**Evidencia:** En `signals.py::detect_and_save()`:
```python
if live_price <= bottom:
    signal = "BUY"
    ...
if signal:
    ...
    update_last_op_price(ticker, live_price)
```
Si yfinance devuelve un precio anómalo (e.g., `$0.01` por un fallo de parseo, o un precio stale de pre-mercado), la comparación `live_price <= bottom` puede ser `True`, la señal BUY dispara, y `last_op_price` se actualiza a `$0.01`. La nueva banda SELL (`$0.01 * 1.01 = $0.0101`) hará que el precio real ($180+) dispare SELL en el siguiente ciclo. El log de hoy confirma que yfinance ya produce errores de parseo (`Failed to get ticker 'AAPL' reason: Expecting value: line 1 column 1`).

**Impacto:** Señales BUY/SELL espurias, `last_op_price` corrompido indefinidamente, emails de notificación falsos.

**Fix recomendado:** Antes de actualizar `last_op_price`, validar que el nuevo precio está dentro de un rango razonable del valor anterior (e.g., ±50%). También: no actualizar `last_op_price` automáticamente cuando el precio es None/0/negativo. Fix moderado.

```python
# En signals.py
if signal:
    # Sanity check antes de actualizar la referencia
    if last_op_price and not (0.1 * last_op_price <= live_price <= 10 * last_op_price):
        logger.error("IGNORED signal: %s price $%.2f is >10x deviation from last_op $%.2f",
                     ticker, live_price, last_op_price)
        continue
    update_last_op_price(ticker, live_price)
```

---

### F-02 — Precios históricos sin ajuste por stock splits
**Severidad: High**

**Por qué importa:** `project_portfolio_totals` en `portfolio_engine.py` calcula el valor del portafolio usando el ratio `target_price / anchor_price`. Si una acción tuvo un split 2:1 entre el día ancla y el día objetivo, el ratio es ~0.5 en lugar de ~1.0, lo que hace que el valor del portafolio se vea reducido a la mitad para esa posición.

**Evidencia:** En `scraper.py::fetch_historical_prices`:
```python
hist = yf.Ticker(yticker).history(
    start=start_date.isoformat(),
    end=range_end.isoformat(),
    interval="1d",
    auto_adjust=False,   # ← splits NO ajustados
)
```
NVDA, por ejemplo, tuvo un split 10:1 en junio 2024. Cualquier portafolio que incluya NVDA con historial desde antes de esa fecha tendrá proyecciones incorrectas para el período anterior al split.

**Impacto:** ROI de portafolio incorrecto en el dashboard para períodos que cruzan splits. Silencioso: no hay warning, el número simplemente es erróneo.

**Fix recomendado:** Cambiar a `auto_adjust=True` en `fetch_historical_prices`. Verificar si el parquet cache también fue generado sin ajuste (si es así, necesita regeneración). Fix quick.

---

### F-03 — Rutas absolutas hardcodeadas en `config.yaml`
**Severidad: High**

**Por qué importa:** El sistema falla silenciosamente en cualquier entorno distinto a `/home/carlos/`.

**Evidencia:**
```yaml
data_sources:
  historical_prices_parquet: "/home/carlos/VS_Code_Projects/quant_invest/cache/prices_2y_..."
  portfolio_workbook: "/home/carlos/VS_Code_Projects/mi_portfolio/portafolio_de_acciones.xlsx"
```
En `portfolio_engine.py::load_portfolio_states`:
```python
if not path.exists():
    return {}   # Fallo silencioso
```
Y en `scheduler.py`, si el parquet no existe, pasa a yfinance como fallback (bien), pero si el workbook no existe, `portfolio_states = {}` y `portfolio_totals` devuelve `{}` sin ninguna advertencia en el log que indique que los datos de portafolio son vacíos.

**Impacto:** En un sistema nuevo o tras mover archivos, el ROI del portafolio muestra datos incorrectos o vacíos sin ningún error visible.

**Fix recomendado:** Usar rutas relativas o variables de entorno para paths externos. Lanzar una advertencia explícita si el workbook no se encuentra. Fix quick.

---

### F-04 — Marcado masivo de señales como notificadas incluye señales no enviadas
**Severidad: Medium-High**

**Por qué importa:** Señales que fallaron en ser enviadas por email quedan marcadas como `notified=1`, por lo que el usuario nunca las recibe.

**Evidencia:** En `scheduler.py::job_fetch_and_detect`:
```python
if email_sent:
    ids = []  # ← dead code, sobreescrito inmediatamente
    from database import get_pending_signals, mark_signals_notified
    pending = get_pending_signals()
    mark_signals_notified([p["id"] for p in pending])
```
`get_pending_signals()` devuelve TODAS las señales con `notified=0`, incluyendo las de ciclos anteriores que fallaron. Si en el ciclo N el email falla, esas señales quedan pendientes. En el ciclo N+1 se genera una nueva señal, el email se envía exitosamente con solo la nueva señal, y luego `mark_signals_notified` marca también las señales del ciclo N como notificadas, aunque nunca se incluyeron en el email.

**Fix recomendado:** Guardar los IDs de `new_signals` al guardarlos en DB y marcar solo esos como notificados. La tabla `signals` debería tener una referencia directa desde `detect_and_save` que retorne los IDs insertados. Fix moderado.

---

### F-05 — Inconsistencia de fuente de datos para benchmarks (SPY vs ^GSPC)
**Severidad: Medium**

**Por qué importa:** El ROI de "S&P 500" en el dashboard puede usar datos de fuentes distintas según el momento, creando una línea de benchmark inconsistente.

**Evidencia:** En `config.yaml`:
```yaml
benchmarks:
  sp500: "^GSPC"          # usado en scheduler para precios live
  history_download:
    sp500_symbol: "spy.us"  # usado en sync_benchmark_history.py para historial
```
El `job_update_portfolio` usa `^GSPC` vía yfinance para los precios del día. El script `sync_benchmark_history.py` usa SPY (el ETF) vía stooq para el historial. SPY no es `^GSPC`: tiene tracking error, distribuye dividendos (que afectan el precio), y tiene un precio nominal diferente. El baseline fue establecido por `migrate.py` desde el xlsx, que podría haber usado cualquiera de los dos.

**Impacto:** La línea de S&P 500 en el gráfico ROI mezcla datos de dos activos distintos, produciendo un benchmark ligeramente incorrecto.

**Fix recomendado:** Usar la misma fuente para historial y live. Si se quiere comparar contra ^GSPC, usar ^GSPC en ambos lugares. Si se prefiere SPY, consistencia requiere usar `spy.us` o `SPY` en todos lados. Fix quick.

---

## 3. Detailed Findings by Category

---

### Arquitectura y Diseño

**A-01 — `TICKER_MAP` definido en 3 módulos distintos (DRY)**
`scraper.py`, `portfolio_engine.py`, y `migrate.py` cada uno define su propio `TICKER_MAP = {"BRK.B": "BRK-B"}`. Un ticker nuevo que requiera remapping necesita 3 ediciones sincronizadas. Fix: mover a una constante compartida en `database.py` o un módulo `constants.py`.

**A-02 — `load_config()` duplicado en `scheduler.py` y `sync_benchmark_history.py`**
Ambos módulos tienen su propia función `load_config()` con la misma implementación. Si la ruta de config cambia, hay que actualizarla en dos lugares.

**A-03 — `job_update_portfolio` llama a `fetch_prices` cuando los datos ya están en BD**
En `scheduler.py`, el EOD job llama `fetch_prices(stock_tickers)` para obtener los precios de hoy (línea 287). Pero `job_fetch_and_detect` ya corrió 5 minutos antes y guardó esos mismos precios en la tabla `prices`. En lugar de otra llamada a Yahoo Finance, podría consultar `get_latest_prices_all()` de la BD. La doble llamada no es incorrecta, pero es redundante y aumenta el riesgo de rate-limiting.

**A-04 — `dashboard.py` reconstruye todo el layout en cada tick de 60s**
El callback `refresh()` recalcula KPIs, chart, prices, signals y logs cada minuto, sin cache ni verificación de si los datos cambiaron. Para el uso actual (pocos cientos de filas) es aceptable, pero no escala.

**A-05 — `suppress_callback_exceptions=True` enmascara errores en Dash**
En `create_app()`, este flag está activado. Significa que errores de callback que referencian IDs inexistentes fallan silenciosamente en lugar de levantar excepciones durante el desarrollo.

---

### Corrección y Bugs

**B-01 — `_infer_last_signal` usa bandas del ciclo actual, no del ciclo anterior**
En `signals.py`, la deduplicación compara el precio del snapshot anterior contra las bandas CALCULADAS CON `last_op_price` ACTUAL. Si una señal disparó y actualizó `last_op_price` (desplazando las bandas), el check de deduplicación del siguiente ciclo puede ser incorrecto. Impacto bajo en práctica, ya que las bandas se desplazan lo suficiente como para que el duplicado no dispare, pero es conceptualmente incorrecto.

**B-02 — `ids = []` es dead code en `job_fetch_and_detect`**
```python
if email_sent:
    ids = []           # ← sobreescrito en la siguiente línea
    ...
    pending = get_pending_signals()
    mark_signals_notified([p["id"] for p in pending])
```
El `ids = []` nunca se usa. Probable vestigio de una refactorización anterior.

**B-03 — `get_portfolio_timeline` ordena una lista que luego convierte a dict**
```python
rows = sorted(get_portfolio_history(limit=10_000), key=lambda row: row["date"])
...
existing = {}
for row in rows:
    ...
    existing[row_day] = row
first_day = min(existing) ...
```
El `sorted()` inicial es innecesario: el dict no preserva el orden de inserción para la operación `min()`. El sort desperdicia tiempo de CPU sin beneficio.

**B-04 — `get_close_snapshot_at` produce datetimes naive (sin timezone)**
```python
return (market_close + timedelta(minutes=5)).replace(tzinfo=None)
```
El uso de `.replace(tzinfo=None)` elimina la información de zona horaria. Los datetimes se guardan en SQLite como strings sin tz, lo cual es consistente internamente, pero si alguna vez se comparan con `datetime.now()` (que es local del sistema), podría producir comparaciones incorrectas si el sistema no está en ET.

**B-05 — División por cero no guardada en `upsert_portfolio_snapshot`**
```python
roi_sp500 = round(sp500_price / sp500_base, 9) if sp500_base else 1.0
```
Si `sp500_base` es `0.0` (no configurado), el ROI se guarda como `1.0` sin ningún warning o log. Las métricas del dashboard mostrarán un benchmark plano, sin indicación de que el baseline no está configurado.

**B-06 — `build_prices_table` en dashboard formatea precios para mostrar, no para calcular**
```python
"Precio": f"${price:,.2f}",
```
Los valores en `data` son strings formateados (`"$1,234.56"`). El `sort_action="native"` de DataTable ordenará estos strings lexicográficamente, no numéricamente. `$9.00` aparecerá después de `$199.00`. Fix: guardar valores numéricos en columnas separadas y mostrar los formateados solo visualmente, o desactivar `sort_action`.

---

### Edge Cases y Modos de Falla

**E-01 — yfinance rate limiting ya está ocurriendo**
El log de hoy (15:28) muestra `Failed to get ticker 'AAPL' reason: Expecting value: line 1 column 1 (char 0)` para TODOS los tickers simultáneamente. Esto es un síntoma claro de rate limiting o bloqueo temporal de Yahoo Finance. Cuando esto ocurre: 0 precios fetched, 0 señales detectadas, log de ejecución marca éxito (`True`) con `"0/13 quotes"`. El usuario no recibe ninguna alerta de degradación. El sistema simplemente deja de funcionar silenciosamente.

**E-02 — `config.yaml` con error de sintaxis YAML crashea el job del scheduler**
`load_config()` en `scheduler.py` no tiene try/except. Un error de sintaxis en YAML durante una edición manual crashea el job con excepción no capturada. APScheduler loguea el error y el job queda marcado como fallido hasta el próximo tick, pero no hay notificación al usuario.

**E-03 — Parquet cache con fecha embebida en el filename se vuelve stale**
```yaml
historical_prices_parquet: ".../prices_2y_219t_eaae026207_2026-03-17.parquet"
```
El filename incluye la fecha. Cuando se regenere el parquet con una fecha nueva, `config.yaml` debe actualizarse manualmente. Si se olvida, el sistema usa un archivo de precios de hace meses para la proyección de portafolio sin advertencia.

**E-04 — `fetch_price` puede retornar precio stale de pre-mercado**
`t.fast_info.last_price` de yfinance puede ser el cierre del día anterior durante las horas antes de apertura de mercado. Como `is_market_open()` ya filtra el `job_fetch_and_detect`, en condiciones normales esto no es un problema. Pero en el `job_update_portfolio` (EOD), `fetch_prices` se llama directamente sin verificar si el mercado está abierto.

**E-05 — `extract_last_op_prices` en migrate.py identifica tickers con heurística frágil**
```python
if v and isinstance(v, str) and len(v) <= 6 and v not in IGNORE:
```
Cualquier string de 6 caracteres o menos en la fila 1 del workbook que no esté en `IGNORE` se interpreta como ticker. Si el workbook tiene columnas de notas, fechas convertidas a string, o headers parciales, se producirán falsos positivos silenciosos.

**E-06 — `project_portfolio_totals` no advierte cuando `close_history` tiene huecos grandes**
Si hay tickers sin historial de precios para un rango (e.g., no se encontró en parquet y yfinance también falló), el valor del Saldo se "carry-forward" sin cambios:
```python
if not anchor_price or not target_price:
    total_value += saldo   # carry-forward silencioso
    continue
```
Esto subestima la volatilidad real del portafolio para esas posiciones. No hay log ni indicador de cuántos tickers o días se procesaron con carry-forward.

---

### Finance/Domain Modeling

**D-01 — `float` para todos los valores monetarios y de ratio**
El proyecto usa `float` exclusivamente. Para los umbrales y precios que se comparan con `<=` y `>=`, la imprecisión de punto flotante puede causar que una banda se calcule como `$198.01999999` en lugar de `$198.02`, produciendo que una señal dispare un tick antes o tarde de lo esperado. Para un umbral del 1%, esta diferencia es de ~1 centavo, que es raramente significativa. Sin embargo, `round(roi_portfolio, 9)` con float tiene una precisión efectiva de ~15 dígitos significativos total, así que los 9 decimales son mayormente ruido.

Recomendación: no es necesario migrar a `Decimal` para este uso, pero sí eliminar el redondeo a 9 decimales que da una falsa sensación de precisión.

**D-02 — `avg_price` en la tabla `portfolio` es en realidad el valor total del portafolio**
En `scheduler.py::job_update_portfolio`:
```python
avg_price = day_total    # day_total es el valor total del portafolio en $
```
Pero la columna se llama `avg_price` y el schema dice `avg_price REAL`. El nombre implica "precio promedio", pero el valor que se guarda es el valor total del portafolio. El README llama a la columna "Avg.Día" que también es ambiguo. Esta inconsistencia confunde el modelo de dominio.

**D-03 — ROI calculado como ratio simple, no como retorno ponderado por tiempo**
El ROI se calcula como `portfolio_value / baseline_value`, que es correcto para comparaciones relativas al punto de inicio. Pero si hay aportes o retiros durante el período, este ratio no es el retorno real del inversor (que requería un cálculo TWR o MWRR). Este es un problema de diseño conceptual, no técnico, pero vale la pena documentarlo explícitamente.

**D-04 — Señal BUY dispara cuando precio ≤ banda inferior, pero no modela costos de transacción**
Las bandas de señal asumen que tiene sentido comprar/vender a cualquier precio dentro del threshold, sin considerar spreads, comisiones, o impacto de mercado. Para un portafolio personal pequeño esto es aceptable, pero no está documentado como limitación.

---

### Mantenibilidad

**M-01 — `dashboard.py` mezcla layout, lógica de presentación y consultas a BD**
Las funciones `build_*` realizan consultas SQL, transformaciones de datos, y construcción de componentes Dash en un solo nivel. No hay separación entre capa de datos y capa de presentación. Para el tamaño actual es manejable, pero hace difícil testear la lógica de transformación de datos de forma aislada.

**M-02 — Nombres de función inconsistentes entre módulos**
`detect_and_save` (signals.py), `save_daily_close_prices` (scheduler.py), `upsert_portfolio_row` (database.py), `upsert_portfolio_snapshot` (scheduler.py) — el mismo concepto de "guardar un dato" tiene 4 nombres distintos con semánticas levemente diferentes. No hay convención clara de nomenclatura.

**M-03 — Magic values esparcidos en el código**
- `limit=10_000` en `get_portfolio_timeline` (hardcoded como "enough")
- `> 1` en `extract_last_op_prices` para filtrar valores fraccionales (no documentado)
- `misfire_grace_time=60` en el scheduler (60 segundos de gracia, sin documentación)
- `delay=0.15` en `fetch_prices` (sin documentación de por qué 150ms)

**M-04 — Import dentro de función en `job_fetch_and_detect`**
```python
from database import get_pending_signals, mark_signals_notified
```
Este import está dentro del cuerpo de la función `if email_sent:`, pero estos mismos símbolos ya están importados al nivel del módulo al inicio de `scheduler.py`. El import duplicado es redundante y confuso.

---

### Eficiencia y Escalabilidad

**EF-01 — `is_market_open()` hace una llamada a `get_market_schedule` cada 5 minutos**
`get_market_schedule` llama a `get_market_calendar().schedule(today, today)` que construye un DataFrame de schedule. La llamada es barata, pero es completamente innecesaria después de la primera llamada del día. Se podría cachear el resultado por trading_day.

**EF-02 — `get_portfolio_history(limit=1000)` en dos funciones de dashboard**
`build_roi_chart` y `build_kpi_cards` llaman `get_portfolio_history(limit=1000)` independientemente en cada refresh de 60s. Para 1000 filas son 2 queries SQL por tick. Podrían compartir el resultado dentro del mismo callback.

**EF-03 — `job_update_portfolio` itera todos los business days desde `first_day`**
Si el portafolio tiene historial desde 2024-04-09 hasta hoy (~240 días hábiles), el loop itera todos los 240 días en cada ejecución EOD. Para cada día, puede llamar a `save_daily_close_prices`. Esto escala linealmente con la antigüedad del portafolio. No es un problema hoy, pero en 5 años podría ser lento.

---

### Config / Environment / Twelve-Factor

**CF-01 — Credenciales de Gmail leídas en tiempo de import, no en tiempo de ejecución**
En `notifier.py`:
```python
GMAIL_USER = os.getenv("GMAIL_USER", "")
GMAIL_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
```
Esto se ejecuta cuando el módulo se importa. Si `.env` no existe aún, estas variables quedan vacías para toda la vida del proceso. El mensaje de warning de `check_env()` en `main.py` es correcto, pero no evita que el módulo sea importado antes del warning.

**CF-02 — `portfolio.db` path hardcoded como relativo al módulo `database.py`**
```python
DB_PATH = Path(__file__).parent / "portfolio.db"
```
Esto funciona bien para uso local. Pero no hay forma de especificar un path alternativo sin modificar el código, lo que dificulta el testing o tener múltiples instancias.

**CF-03 — Werkzeug development server en producción**
El log muestra: `WARNING: This is a development server. Do not use it in a production deployment.` El README no documenta cómo usar un WSGI server (gunicorn, waitress) para despliegue. Para uso local en `127.0.0.1`, esto es técnicamente aceptable, pero debe documentarse explícitamente como limitación.

---

### Testing y Quality Assurance

**T-01 — Cero tests en el proyecto**
No hay ningún archivo de test en el repositorio entregado. No hay `tests/`, no hay `conftest.py`, no hay imports de `pytest` o `unittest`. Para un sistema que toma decisiones sobre compra/venta de activos, la ausencia de tests es un riesgo material.

Las funciones más críticas sin tests:
- `compute_bands` (la fórmula central de todo el sistema)
- `detect_and_save` (lógica de deduplicación de señales)
- `project_portfolio_totals` (lógica de proyección de portafolio)
- `migrate_portafolio` (importación de datos históricos)
- `extract_last_op_prices` (parsing del workbook)

---

## 4. Contradictions & Inconsistencies

| # | Descripción |
|---|-------------|
| C-01 | `config.yaml` usa `"^GSPC"` para benchmark live pero `"spy.us"` para historial. Distintos activos. |
| C-02 | `portfolio_engine.py` identifica columnas ticker con `(idx - 2) % 4 == 0`, pero `migrate.py` las identifica con `len(v) <= 6 and v not in IGNORE`. Dos heurísticas distintas para el mismo workbook. |
| C-03 | La columna `avg_price` en la tabla `portfolio` almacena el valor total del portafolio, no un precio promedio. |
| C-04 | `signals.py::detect_and_save` retorna `new_signals` (lista de dicts), pero `job_fetch_and_detect` luego llama `get_pending_signals()` desde BD en lugar de usar esos IDs retornados. Los IDs de `new_signals` nunca se usan para marcar notificaciones. |
| C-05 | El README documenta un flag `--once` para `scheduler.py` que no existe en el código. |
| C-06 | `fetch_historical_prices` usa `auto_adjust=False` pero no hay ningún comentario explicando esta decisión. `fetch_price` (live) recibe precios ajustados por defecto de yfinance. Historial y live usan convenciones distintas. |
| C-07 | `job_fetch_and_detect` loguea `success=True` siempre, incluso cuando `fetched_n == 0` (zero precios obtenidos). El campo `success` en `execution_log` es semánticamente incorrecto para ese caso. |
| C-08 | `notifier.py` tiene `NOTIFY_RECIPIENT = os.getenv("NOTIFY_RECIPIENT", GMAIL_USER)` — el default es el mismo que el remitente, lo que puede ser útil pero no está documentado como comportamiento intencionado. |

---

## 5. Refactoring Priorities

### Quick Wins
*(bajo riesgo, alto valor, menos de 1 hora cada uno)*

1. **Cambiar `auto_adjust=False` a `auto_adjust=True`** en `scraper.py::fetch_historical_prices`. Regenerar el parquet cache. Esto corrige un bug de corrección real con splits. *(~15 min)*

2. **Extraer `TICKER_MAP` a un módulo compartido** (`constants.py` o `database.py`). Eliminar las 3 definiciones duplicadas. *(~20 min)*

3. **Usar rutas relativas o variables de entorno** para `historical_prices_parquet` y `portfolio_workbook` en `config.yaml`. Añadir warnings explícitos si el workbook no existe. *(~30 min)*

4. **Agregar sanity check de precio en `detect_and_save`** antes de llamar `update_last_op_price`. Verificar que `live_price` está dentro de ±50% del `last_op_price` anterior. *(~20 min)*

5. **Corregir el marcado de notificaciones** para usar solo los IDs de las señales recién enviadas, no todas las pendientes. *(~30 min)*

6. **Renombrar `avg_price` a `portfolio_value`** en el schema, código, y dashboard. *(~45 min)*

7. **Añadir `try/except` a `load_config()`** en scheduler para capturar errores de YAML y loguearlo en `execution_log` con `success=False` en lugar de crashear el job. *(~15 min)*

### Important Near-Term Refactors
*(moderados, mejoran calidad sin rediseño)*

8. **Extraer `load_config()` a un módulo compartido**, con cacheo opcional por segundo. Eliminar la copia duplicada en `sync_benchmark_history.py`.

9. **Centralizar la gestión de baselines** — hoy `sp500_baseline` y `ndx_baseline` se leen de `settings` tabla, pero si no están seteados, el sistema falla silenciosamente. Añadir validación al startup y un mensaje claro si faltan.

10. **Corregir el sort de precios en la tabla del dashboard** — guardar los valores numéricos además de los strings formateados para que `sort_action="native"` funcione correctamente.

11. **Unificar la fuente de datos para benchmarks** — decidir entre SPY o ^GSPC y usarlo consistentemente en todos los módulos.

12. **Agregar log de degradación cuando yfinance retorna 0 precios** — `success=False` en `execution_log` cuando `fetched_n == 0`, no `True`.

### Strategic Refactors
*(requieren más tiempo, mejoran arquitectura)*

13. **Añadir una capa de validación de precios** — un `PriceValidator` que rechace precios con desviaciones extremas respecto al último snapshot conocido antes de persistirlos.

14. **Separar data access de presentación en `dashboard.py`** — funciones `get_*_data()` que retornan dicts/DataFrames y funciones `build_*_layout()` que solo construyen componentes Dash. Esto hace testeable la lógica de transformación.

15. **Implementar `DB_PATH` como parámetro configurable** para facilitar testing con BD en memoria.

---

## 6. Testing Priorities

Prioridad para el riesgo financiero más alto primero:

1. **`test_compute_bands`** — verificar que BUY=`last_op/threshold` y SELL=`last_op*threshold` con valores de frontera (threshold=1.0, precios negativos, zero).

2. **`test_detect_and_save_dedup`** — verificar que una señal no se guarda dos veces si el precio no ha cambiado entre ciclos.

3. **`test_last_op_price_sanity_check`** — verificar que un precio anómalo (e.g., $0.01 cuando last_op es $180) NO actualiza `last_op_price`.

4. **`test_project_portfolio_totals`** — casos: día de operación exacto (debe retornar workbook total), día intermedio (debe interpolar), ticker sin historial (debe hacer carry-forward), lista vacía de trading days.

5. **`test_project_portfolio_totals_split`** — caso específico con un split: verificar que con `auto_adjust=True` el ratio no se distorsiona.

6. **`test_migrate_portafolio`** — verificar que los baselines sp500/ndx se extraen correctamente y que filas con valores None se saltan.

7. **`test_is_market_open`** — mockear `datetime.now()` para verificar comportamiento en holiday, 9:29 ET, 9:30 ET, 16:00 ET, 16:01 ET.

8. **`test_notification_only_marks_sent_signals`** — verificar que `mark_signals_notified` solo marca los IDs del ciclo actual, no todos los pendientes.

---

## 7. Final Verdict

**Lo sólido:**
- La separación de módulos es clara y bien documentada. Cada archivo tiene un propósito definido.
- El schema SQLite es limpio, con índices apropiados y constraints correctos.
- La lógica de mercado (NYSE calendar, market hours, business days) está bien implementada usando librerías apropiadas.
- El manejo de `get_conn()` como context manager con rollback es correcto.
- El dashboard es visualmente coherente y funcional para uso personal.
- El script de migración es cuidadoso con el dry-run mode.

**Lo frágil:**
- La cadena de datos históricos (parquet → yfinance fallback → portfolio projection) tiene varios puntos de fallo silencioso que no se propagan al usuario.
- `last_op_price` no tiene ninguna protección contra corrupción por datos malos.
- Los precios sin ajuste de splits producen proyecciones incorrectas silenciosamente.
- La inconsistencia de fuente de datos SPY vs ^GSPC hace que el benchmark del dashboard sea semánticamente ambiguo.
- Cero cobertura de tests para las funciones más críticas.

**Qué arreglar antes de confiar más en el sistema:**
Los problemas F-01 (sanity check en `last_op_price`), F-02 (`auto_adjust=True`), y la validación de baselines son las correcciones más urgentes. Son rápidas, de bajo riesgo, y eliminan modos de falla financieramente significativos.

**Veredicto:** El proyecto es *messy en algunos bordes pero no fundamentalmente roto*. Cumple su función para monitoreo casual. Para usarlo como insumo real de decisiones de trading necesita los fixes de F-01 y F-02 mínimamente, y cobertura de tests básica en la lógica central.

---

## Qué haría primero si este fuera mi proyecto

1. **`auto_adjust=True` en `fetch_historical_prices`** — corrige el bug más silencioso y de mayor impacto (splits). Regenerar el parquet. 15 minutos.

2. **Sanity check de precio antes de `update_last_op_price`** — protege el dato más crítico del sistema de corrupción por datos malos de yfinance. 20 minutos.

3. **Centralizar `TICKER_MAP` y `load_config()`** — DRY violation que ya causó que la configuración de stooq vs yfinance divergiera. 30 minutos.

4. **Añadir `success=False` cuando `fetched_n == 0`** y un alert visual en el dashboard cuando el último ciclo de fetch falló — convierte el fallo silencioso actual en un fallo observable. 30 minutos.

5. **Tests unitarios para `compute_bands` y `project_portfolio_totals`** — los dos núcleos computacionales del sistema. Con pytest y fixtures simples, esto da confianza para los refactors futuros. 2-3 horas.

---

*Fin de la auditoría.*
